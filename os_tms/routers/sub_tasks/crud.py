from datetime import datetime, timedelta, timezone
from math import floor
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from os_tms.core.audit import log_audit_event
from os_tms.core.errors import api_error
from os_tms.core.identity import (
    get_auth_identity,
    get_auth_identity_by_username,
    get_user_ids_with_permission,
    serialize_user_reference,
)
from os_tms.core.notifications import notify_subtask_assigned, notify_subtask_completed
from os_tms.core.security import (
    CurrentUser,
    check_permission,
    get_acm_db,
    get_current_user,
    get_db,
    require_permission,
)
from os_tms.core.timeline import (
    build_sub_task_timing_fields,
    compute_sub_task_tag,
    ensure_task_not_blocked,
    is_sub_task_overdue,
)
from os_tms.models.activity import Activity
from os_tms.models.sub_task import SubTask, SubTaskPriority, SubTaskStatus
from os_tms.models.sub_task_update_request import (
    SubTaskUpdateRequest,
    SubTaskUpdateRequestStatus,
    SubTaskUpdateRequestType,
)
from os_tms.models.task import Task, TaskStatus
from os_tms.schemas.sub_task import (
    SubTaskCreate,
    SubTaskListResponse,
    SubTaskResponse,
    SubTaskUpdate,
    SubTaskUpdateRequestDecision,
    SubTaskUpdateRequestListResponse,
    SubTaskUpdateRequestResponse,
)

router = APIRouter(tags=["sub-tasks"])
PRIORITY_TOTAL_TARGET = 100

from .helpers import (
    PRIORITY_TOTAL_TARGET,
    _apply_sub_task_update,
    _auto_fill_actual_time_on_completion,
    _create_sub_task_record,
    _enforce_admin_only_priority_fields,
    _get_active_sub_tasks_query,
    _has_pending_create_request,
    _normalize_update_data,
    _normalize_weightage_priority_values,
    _rebalance_task_weightage_priorities,
    _serialize_sub_task,
    _serialize_sub_task_update_request,
    _validate_raw_weightage_priority,
    _validate_sub_task_update_constraints,
    ensure_user_can_manage_sub_task,
    ensure_user_can_manage_task,
    recalculate_task_estimated_time,
    resolve_assigned_user_id,
    sync_task_completion_status,
    validate_task,
)

router = APIRouter(tags=["sub-tasks"])

@router.post("/subtasks", response_model=SubTaskResponse | list[SubTaskResponse])
async def create_sub_task(
    payload: SubTaskCreate | list[SubTaskCreate],
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.subtask.create", current_user=get_current_user)
    ),
):
    is_admin = await check_permission(acm_db, current_user.id, "tms.task.manage.all")
    if isinstance(payload, list):
        created_sub_tasks = [
            await _create_sub_task_record(db, acm_db, current_user, sub_task, is_admin=is_admin)
            for sub_task in payload
        ]
        affected_task_ids = sorted({sub_task.task_id for sub_task in created_sub_tasks})
        for task_id in affected_task_ids:
            task = db.query(Task).filter(Task.id == task_id).first()
            if task and not task.non_priority_flag:
                _rebalance_task_weightage_priorities(db, task_id)
        db.commit()
        for sub_task in created_sub_tasks:
            db.refresh(sub_task)
        return [_serialize_sub_task(sub_task) for sub_task in created_sub_tasks]

    new_sub_task = await _create_sub_task_record(
        db, acm_db, current_user, payload, is_admin=is_admin
    )
    fresh_sub_task = db.query(SubTask).filter(SubTask.id == new_sub_task.id).first() or new_sub_task
    return _serialize_sub_task(fresh_sub_task)


@router.get("/subtasks", response_model=SubTaskListResponse)
async def get_sub_tasks(
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission(
            ["tms.subtask.list", "tms.subtask.list.all"],
            condition="ANY",
            current_user=get_current_user,
        )
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    search: str | None = Query(default=None),
    status: str | None = Query(default=None),
    overdue: bool | None = Query(default=None),
    task_id: int | None = Query(default=None),
):
    can_list_all = await check_permission(acm_db, current_user.id, "tms.subtask.list.all")
    query = db.query(SubTask)

    if can_list_all:
        pass
    else:
        # Exclude subtasks with pending CREATE requests for non-admins
        pending_create_sub_task_ids = (
            db.query(SubTaskUpdateRequest.sub_task_id)
            .filter(SubTaskUpdateRequest.request_type == SubTaskUpdateRequestType.create.value)
            .filter(SubTaskUpdateRequest.status == SubTaskUpdateRequestStatus.pending.value)
        )

        rejected_create_sub_task_ids = (
            db.query(SubTaskUpdateRequest.sub_task_id)
            .filter(SubTaskUpdateRequest.request_type == SubTaskUpdateRequestType.create.value)
            .filter(SubTaskUpdateRequest.status == SubTaskUpdateRequestStatus.rejected.value)
        )
        
        query = query.filter(~SubTask.id.in_(pending_create_sub_task_ids)).filter(~SubTask.id.in_(rejected_create_sub_task_ids)).join(
            Task, Task.id == SubTask.task_id
        ).filter(
            or_(Task.created_by == current_user.id, SubTask.assigned_to == current_user.id)
        )

    if task_id is not None:
        query = query.filter(SubTask.task_id == task_id)

    if status:
        query = query.filter(SubTask.status == status)

    if search:
        search_pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(
                SubTask.title.ilike(search_pattern),
                SubTask.description.ilike(search_pattern),
            )
        )

    if overdue is not None:
        all_items = query.order_by(SubTask.id.desc()).all()
        filtered = [st for st in all_items if is_sub_task_overdue(st, getattr(st, "task", None)) is overdue]
        total = len(filtered)
        items = filtered[(page - 1) * page_size : page * page_size]
    else:
        total = query.count()
        items = (
            query.order_by(SubTask.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

    return {
        "items": [_serialize_sub_task(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.get("/subtasks/{sub_task_id}", response_model=SubTaskResponse)
async def get_sub_task_by_id(
    sub_task_id: int,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission(
            ["tms.subtask.read", "tms.subtask.list.all"],
            condition="ANY",
            current_user=get_current_user,
        )
    ),
):
    is_admin = await check_permission(acm_db, current_user.id, "tms.subtask.list.all")
    sub_task = db.query(SubTask).filter(SubTask.id == sub_task_id).first()
    if not sub_task:
        raise api_error(
            status_code=404,
            code="SUBTASK_NOT_FOUND",
            message="Sub task not found",
        )

    # Check if this SubTask has a pending CREATE request
    if not is_admin and _has_pending_create_request(db, sub_task_id):
        raise api_error(
            status_code=404,
            code="SUBTASK_NOT_FOUND",
            message="Sub task not found",
        )

    task = db.query(Task).filter(Task.id == sub_task.task_id).first()
    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    ensure_user_can_manage_task(task, current_user, is_admin=is_admin)
    return _serialize_sub_task(sub_task)


@router.put("/subtasks/{sub_task_id}", response_model=SubTaskResponse)
async def update_sub_task(
    sub_task_id: int,
    sub_task_update: SubTaskUpdate,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.subtask.update", current_user=get_current_user)
    ),
):
    is_admin = await check_permission(acm_db, current_user.id, "tms.task.manage.all")
    sub_task = db.query(SubTask).filter(SubTask.id == sub_task_id).first()
    if not sub_task:
        raise api_error(
            status_code=404,
            code="SUBTASK_NOT_FOUND",
            message="Sub task not found",
        )

    existing_task = db.query(Task).filter(Task.id == sub_task.task_id).first()
    if not existing_task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")
    ensure_user_can_manage_sub_task(sub_task, current_user, existing_task, is_admin=is_admin)
    ensure_task_not_blocked(existing_task)

    # Prevent updates on subtasks with pending CREATE requests
    if _has_pending_create_request(db, sub_task_id):
        raise api_error(
            status_code=409,
            code="SUBTASK_PENDING_CREATE_APPROVAL",
            message="Cannot update subtask while pending creation approval",
        )

    old_assigned_to = sub_task.assigned_to

    update_data = sub_task_update.dict(exclude_unset=True)
    if not update_data:
        raise api_error(
            status_code=400,
            code="EMPTY_UPDATE_PAYLOAD",
            message="Provide at least one field to update",
        )

    _enforce_admin_only_priority_fields(set(update_data.keys()), is_admin=is_admin)

    _normalize_update_data(db, sub_task, update_data)
    target_task_id = update_data.get("task_id", sub_task.task_id)
    target_task = validate_task(db, target_task_id)
    old_task_id = sub_task.task_id
    if sub_task.non_priority_flag:
        update_data["weightage_priority"] = 0
        update_data["subtask_priority"] = SubTaskPriority.medium.value
    elif "weightage_priority" in update_data:
        _validate_raw_weightage_priority(update_data["weightage_priority"], False)

    _validate_sub_task_update_constraints(db, sub_task, update_data)

    if not is_admin and not target_task.non_priority_flag:
        pending_request = (
            db.query(SubTaskUpdateRequest)
            .filter(SubTaskUpdateRequest.sub_task_id == sub_task.id)
            .filter(SubTaskUpdateRequest.requested_by == current_user.id)
            .filter(SubTaskUpdateRequest.status == SubTaskUpdateRequestStatus.pending.value)
            .first()
        )

        if pending_request:
            raise api_error(
                status_code=409,
                code="SUBTASK_UPDATE_REQUEST_ALREADY_PENDING",
                message="You already have a pending update request for this sub-task",
            )

        request = SubTaskUpdateRequest(
            sub_task_id=sub_task.id,
            requested_by=current_user.id,
            status=SubTaskUpdateRequestStatus.pending.value,
            requested_changes=update_data,
        )
        db.add(request)

        log_audit_event(
            db=db,
            action="CREATE",
            entity_type="sub_task_update_request",
            entity_id=sub_task.id,
            user_id=current_user.id,
            message="Sub-task update approval requested",
            details={"requested_fields": list(update_data.keys())},
        )
        db.commit()
        db.refresh(request)
        return _serialize_sub_task(sub_task)

    _apply_sub_task_update(db, sub_task, update_data)

    if target_task_id != old_task_id:
        old_task = validate_task(db, old_task_id)
        _rebalance_task_weightage_priorities(db, old_task_id)
        _rebalance_task_weightage_priorities(db, target_task_id)
    elif "weightage_priority" in update_data:
        _rebalance_task_weightage_priorities(db, target_task_id)

    log_audit_event(
        db=db,
        action="UPDATE",
        entity_type="sub_task",
        entity_id=sub_task.id,
        user_id=current_user.id,
        message="Sub task updated",
        details={"updated_fields": list(update_data.keys())},
    )

    if (
        sub_task.assigned_to is not None
        and sub_task.assigned_to != old_assigned_to
        and is_admin
    ):
        notify_subtask_assigned(db, sub_task, current_user.id)

    db.commit()
    db.refresh(sub_task)
    return _serialize_sub_task(sub_task)

@router.put("/subtasks/{sub_task_id}/complete", response_model=SubTaskResponse)
async def complete_sub_task(
    sub_task_id: int,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.subtask.update", current_user=get_current_user)
    ),
):
    is_admin = await check_permission(acm_db, current_user.id, "tms.task.manage.all")
    sub_task = db.query(SubTask).filter(SubTask.id == sub_task_id).first()

    if not sub_task:
        raise api_error(
            status_code=404,
            code="SUBTASK_NOT_FOUND",
            message="Sub task not found",
        )

    task = db.query(Task).filter(Task.id == sub_task.task_id).first()
    if not task:
        raise api_error(
            status_code=404,
            code="TASK_NOT_FOUND",
            message="Task not found",
        )

    ensure_user_can_manage_sub_task(sub_task, current_user, task, is_admin=is_admin)
    ensure_task_not_blocked(task)

    # Prevent completion on subtasks with pending CREATE requests
    if _has_pending_create_request(db, sub_task_id):
        raise api_error(
            status_code=409,
            code="SUBTASK_PENDING_CREATE_APPROVAL",
            message="Cannot complete subtask while pending creation approval",
        )

    if sub_task.status == SubTaskStatus.complete.value:
        raise api_error(
            status_code=400,
            code="SUBTASK_ALREADY_COMPLETE",
            message="Sub task is already completed",
        )

    activities = db.query(Activity).filter(Activity.sub_task_id==sub_task_id).first()
    if not activities:
        raise api_error(
            status_code=422,
            code="NO_ACTIVITY_FOUND",
            message="there should be atleast one activity",
        )

    sub_task.status = SubTaskStatus.complete.value
    sub_task.completed_at = datetime.utcnow()

    _auto_fill_actual_time_on_completion(sub_task)

    # Calculate tag based on completion time vs estimated time
    if sub_task.start_date:
        estimated_end_date = sub_task.start_date + timedelta(
            days=sub_task.estimated_days, 
            hours=sub_task.estimated_hours
        )
        if sub_task.completed_at < estimated_end_date:
            sub_task.tag = "early"
        else:
            sub_task.tag = "late"
    else:
        # If no start_date, can't determine early/late, keep as in progress
        sub_task.tag = "in progress"

    db.flush()

    sync_task_completion_status(db, sub_task.task_id)

    admin_ids = await get_user_ids_with_permission(acm_db, "tms.task.manage.all")
    notify_subtask_completed(
        db,
        task=task,
        subtask=sub_task,
        completed_by_id=current_user.id,
        admin_ids=admin_ids,
    )

    log_audit_event(
        db=db,
        action="COMPLETE",
        entity_type="sub_task",
        entity_id=sub_task.id,
        user_id=current_user.id,
        message="Sub task completed",
        details={"task_id": sub_task.task_id},
    )

    db.commit()
    db.refresh(sub_task)

    return _serialize_sub_task(sub_task)



@router.delete("/subtasks/{sub_task_id}")
async def delete_sub_task(
    sub_task_id: int,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.subtask.delete", current_user=get_current_user)
    ),
):
    is_admin = await check_permission(acm_db, current_user.id, "tms.task.manage.all")
    sub_task = db.query(SubTask).filter(SubTask.id == sub_task_id).first()
    if not sub_task:
        raise api_error(
            status_code=404,
            code="SUBTASK_NOT_FOUND",
            message="Sub task not found",
        )

    task = db.query(Task).filter(Task.id == sub_task.task_id).first()
    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")
    ensure_user_can_manage_sub_task(sub_task, current_user, task, is_admin=is_admin)
    ensure_task_not_blocked(task)

    remaining_priority_sub_tasks = (
        db.query(SubTask)
        .filter(SubTask.task_id == sub_task.task_id)
        .filter(SubTask.id != sub_task.id)
        .all()
    )

    task_id = sub_task.task_id
    log_audit_event(
        db=db,
        action="DELETE",
        entity_type="sub_task",
        entity_id=sub_task.id,
        user_id=current_user.id,
        message="Sub task deleted",
        details={"task_id": sub_task.task_id, "title": sub_task.title},
    )

    db.query(SubTaskUpdateRequest).filter(
        SubTaskUpdateRequest.sub_task_id == sub_task.id
    ).delete(synchronize_session=False)
    db.query(SubTask).filter(SubTask.id == sub_task.id).delete(synchronize_session=False)
    if remaining_priority_sub_tasks and not task.non_priority_flag:
        _rebalance_task_weightage_priorities(db, task_id)
    recalculate_task_estimated_time(db, task_id)
    sync_task_completion_status(db, task_id)
    db.commit()

    return {"message": "Sub task deleted successfully"}
