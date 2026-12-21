import logging
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, selectinload

from os_tms.core.audit import log_audit_event
from os_tms.core.database import SessionLocal
from os_tms.core.errors import api_error
from os_tms.core.identity import (
    get_auth_identity,
    get_user_ids_with_permission,
    serialize_category_reference,
    serialize_department_reference,
    serialize_user_reference,
)
from os_tms.core.notifications import (
    notify_task_assigned,
    notify_task_completed,
    notify_task_decision,
    notify_task_requested,
)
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
    calculate_task_behind_hours_from_sub_tasks,
    compute_sub_task_tag,
    compute_task_tag,
    ensure_task_not_blocked,
    is_sub_task_overdue,
    is_task_overdue,
)
from os_tms.models.sub_task import SubTask, SubTaskPriority, SubTaskStatus
from os_tms.models.sub_task_update_request import (
    SubTaskUpdateRequest,
    SubTaskUpdateRequestStatus,
    SubTaskUpdateRequestType,
)
from os_tms.models.task import Task, TaskStatus
from os_tms.models.task_block_request import (
    TaskBlockRequest,
    TaskBlockRequestStatus,
    TaskBlockRequestType,
)
from os_tms.models.task_creation_request import TaskCreationRequest, TaskCreationRequestStatus
from os_tms.models.task_update_request import TaskUpdateRequest, TaskUpdateRequestStatus
from os_tms.routers.sub_tasks import (
    _normalize_weightage_priority_values,
    _validate_raw_weightage_priority,
    ensure_user_can_manage_task,
    recalculate_task_estimated_time,
    resolve_assigned_user_id,
    sync_task_completion_status,
)
from os_tms.schemas.task import (
    TaskPriorityBulkUpdateRequest,
    TaskPriorityBulkUpdateResponse,
    TaskAdminListResponse,
    TaskAdminResponse,
    TaskBlockDirectRequest,
    TaskBlockRequestCreate,
    TaskBlockRequestDecision,
    TaskBlockRequestListResponse,
    TaskBlockRequestResponse,
    TaskCreationRequestDecision,
    TaskCreationRequestListResponse,
    TaskCreationRequestResponse,
    TaskCreate,
    TaskCreateResponse,
    TaskListResponse,
    TaskProgressResponse,
    TaskResponse,
    TaskTimelineResponse,
    TaskSubTaskCreate,
    TaskVersionBumpRequest,
    TaskUpdateRequestDecision,
    TaskUpdateRequestListResponse,
    TaskUpdateRequestResponse,
    TaskWithSubTasksResponse,
    TaskUpdate,
)

router = APIRouter(tags=["tasks"])


from .helpers import (
    _apply_task_block,
    _apply_task_unblock,
    _apply_task_update,
    _create_block_or_unblock_request,
    _create_task_from_payload,
    _filter_active_sub_tasks,
    _get_non_admin_task_creation_mode,
    _has_pending_create_request,
    _serialize_block_request,
    _serialize_sub_task,
    _serialize_task,
    _serialize_task_category_reference,
    _serialize_task_creation_request,
    _serialize_task_department_reference,
    _serialize_task_update_request,
    _serialize_user_reference,
    _validate_approved_payload_safe_override,
    _validate_non_admin_task_priority_payload,
)

router = APIRouter(tags=["tasks"])

@router.post("/tasks", response_model=TaskCreateResponse | TaskCreationRequestResponse)
async def create_task(
    task: TaskCreate,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.create", current_user=get_current_user)
    ),
):
    if task.category_id is None:
        raise api_error(
            status_code=422,
            code="THERE_SHOULD_BE_CATEGORY_ID",
            message="there should be category_id in payload while creating task",
        )

    is_admin = await check_permission(acm_db, current_user.id, "tms.task.manage.all")
    if not is_admin:
        # Non-admin can create directly when the whole task is non-priority.
        if task.non_priority_flag:
            _validate_non_admin_task_priority_payload(task)
            try:
                new_task, created_sub_tasks = await _create_task_from_payload(
                    db,
                    acm_db,
                    task,
                    creator_id=current_user.id,
                    current_user=current_user,
                    is_admin=is_admin,
                )
                db.commit()
            except HTTPException:
                db.rollback()
                raise
            except Exception as exc:
                db.rollback()
                raise api_error(
                    status_code=500,
                    code="TRANSACTION_FAILED",
                    message="Failed to create task with subtasks",
                    dev_message=str(exc),
                )

            db.refresh(new_task)
            for sub_task in created_sub_tasks:
                db.refresh(sub_task)

            log_audit_event(
                db=db,
                action="CREATE",
                entity_type="task",
                entity_id=new_task.id,
                user_id=current_user.id,
                message="Task created",
                details={
                    "title": new_task.title,
                    "sub_tasks_count": len(created_sub_tasks),
                    "non_priority_flag": True,
                },
            )
            db.commit()
            return {
                **_serialize_task(new_task, include_sub_tasks=True, db=db, current_user=current_user),
                "sub_tasks": [_serialize_sub_task(sub_task) for sub_task in created_sub_tasks],
                "sub_tasks_created_count": len(created_sub_tasks),
            }

        _validate_non_admin_task_priority_payload(task)

        if task.sub_tasks:
            for subtask in task.sub_tasks:
                if not subtask.assigned_to and not subtask.assigned_to_username:
                    subtask.assigned_to = current_user.id

        # Store payload with explicit version wrapper and fingerprints
        payload_wrapper = jsonable_encoder(task)
        if isinstance(payload_wrapper, dict):
            payload_wrapper["department_id"] = task.department_id
            payload_wrapper["category_id"] = task.category_id

        def _fingerprint_obj(st):
            if isinstance(st, dict):
                title = st.get("title") or ""
                desc = st.get("description") or ""
                days = st.get("estimated_days") if st.get("estimated_days") is not None else ""
                hours = st.get("estimated_hours") if st.get("estimated_hours") is not None else ""
                assignee = st.get("assigned_to_username") or ""
            else:
                title = st.title or ""
                desc = st.description or ""
                days = st.estimated_days if st.estimated_days is not None else ""
                hours = st.estimated_hours if st.estimated_hours is not None else ""
                assignee = getattr(st, "assigned_to_username", "") or ""
            return f"{str(title).strip().lower()}|{str(desc).strip().lower()}|{str(days)}|{str(hours)}|{str(assignee).strip().lower()}"

        subtask_fps = []
        if getattr(task, "sub_tasks", None):
            # inject server-generated temporary_subtask_id into each sub_task in the stored payload
            if isinstance(payload_wrapper, dict) and "sub_tasks" in payload_wrapper and isinstance(payload_wrapper["sub_tasks"], list):
                for st_dict in payload_wrapper["sub_tasks"]:
                    subtask_id = uuid.uuid4().hex
                    st_dict["temporary_subtask_id"] = subtask_id
                    subtask_fps.append(_fingerprint_obj(st_dict))
            else:
                for st in task.sub_tasks:
                    subtask_fps.append(_fingerprint_obj(st))

        if isinstance(payload_wrapper, dict):
            payload_wrapper = {
                "payload": payload_wrapper,
                "version": getattr(TaskCreate, "__payload_version__", 1),
                "subtask_fingerprints": subtask_fps,
            }

        creation_request = TaskCreationRequest(
            requested_by=current_user.id,
            status=TaskCreationRequestStatus.pending.value,
            requested_payload=payload_wrapper,
        )
        db.add(creation_request)
        db.flush()

        approver_ids = await get_user_ids_with_permission(acm_db, "tms.task.approve")
        notify_task_requested(
            db,
            request_id=creation_request.id,
            task_title=task.title,
            requested_by_id=current_user.id,
            approver_ids=approver_ids,
        )

        log_audit_event(
            db=db,
            action="CREATE",
            entity_type="task_creation_request",
            entity_id=creation_request.id,
            user_id=current_user.id,
            message="Task creation approval requested",
            details={"title": task.title, "sub_tasks_count": len(task.sub_tasks or [])},
        )
        db.commit()
        db.refresh(creation_request)
        return _serialize_task_creation_request(creation_request)

    try:
        if task.department_id is None:
            raise api_error(
                status_code=422,
                code="THERE_SHOULD_BE_DEPARTMENT_ID",
                message="there should be department_id in payload while creating task",
            )
        new_task, created_sub_tasks = await _create_task_from_payload(
            db,
            acm_db,
            task,
            creator_id=current_user.id,
            current_user=current_user,
            is_admin=True,
        )
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise api_error(
            status_code=500,
            code="TRANSACTION_FAILED",
            message="Failed to create task with subtasks",
            dev_message=str(exc),
        )

    db.refresh(new_task)
    for sub_task in created_sub_tasks:
        db.refresh(sub_task)

    log_audit_event(
        db=db,
        action="CREATE",
        entity_type="task",
        entity_id=new_task.id,
        user_id=current_user.id,
        message="Task created",
        details={
            "title": new_task.title,
            "sub_tasks_count": len(created_sub_tasks),
        },
    )
    db.commit()

    # Send task assignment email to each assigned user.
    assigned_user_ids = {
        sub_task.assigned_to
        for sub_task in created_sub_tasks
        if sub_task.assigned_to is not None
    }

    for user_id in assigned_user_ids:
        user_subtasks = [
            sub_task
            for sub_task in created_sub_tasks
            if sub_task.assigned_to == user_id
        ]
        try:
            notify_task_assigned(
                db,
                task=new_task,
                assigned_to_id=user_id,
                assigned_by_id=current_user.id,
                subtasks=user_subtasks,
            )
            db.commit()
        except Exception:
            db.rollback()
            logging.getLogger(__name__).exception(
                "Failed to queue task assignment email "
                "for task %s and user %s",
                new_task.id,
                user_id,
            )

    return {
        **_serialize_task(
            new_task,
            include_sub_tasks=True,
            db=db,
            current_user=current_user,
            is_admin=True,
        ),
        "sub_tasks": [
            _serialize_sub_task(sub_task)
            for sub_task in created_sub_tasks
        ],
        "sub_tasks_created_count": len(created_sub_tasks),
    }


@router.get("/my-tasks", response_model=TaskListResponse)
def get_my_tasks(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.list", current_user=get_current_user)
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    search: str | None = Query(default=None),
    status: str | None = Query(default=None),
):
    query = db.query(Task).options(
        selectinload(Task.sub_tasks),
        selectinload(Task.sub_tasks),
    ).filter(
        or_(
            Task.created_by == current_user.id,
            Task.id.in_(db.query(SubTask.task_id).filter(SubTask.assigned_to == current_user.id)),
        )
    )

    if status:
        query = query.filter(Task.status == status)

    if search:
        search_pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(Task.title.ilike(search_pattern), Task.description.ilike(search_pattern))
        )

    total = query.count()
    items = (
        query.order_by(Task.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    serialized_items = [_serialize_task(task, include_sub_tasks=True, db=db, current_user=current_user) for task in items]

    return {
        "items": serialized_items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.get("/incomplete-tasks", response_model=TaskListResponse)
async def get_incomplete_tasks(
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission(
            ["tms.task.list", "tms.task.list.all"],
            condition="ANY",
            current_user=get_current_user,
        )
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    search: str | None = Query(default=None),
):
    query = db.query(Task).options(
        selectinload(Task.sub_tasks),
        selectinload(Task.sub_tasks),
    ).filter(Task.status != TaskStatus.complete.value)

    if not await check_permission(acm_db, current_user.id, "tms.task.list.all"):
        query = query.filter(
            or_(
                Task.created_by == current_user.id,
                Task.id.in_(db.query(SubTask.task_id).filter(SubTask.assigned_to == current_user.id)),
            )
        )

    if search:
        search_pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(Task.title.ilike(search_pattern), Task.description.ilike(search_pattern))
        )

    total = query.count()
    items = (
        query.order_by(Task.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "items": [
            _serialize_task(task, include_sub_tasks=True, db=db, current_user=current_user)
            for task in items
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.put("/tasks/{task_id}/complete")
async def complete_task(
    task_id: int,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.update", current_user=get_current_user)
    ),
):
    task = db.query(Task).filter(Task.id == task_id).first()

    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    is_admin = await check_permission(acm_db, current_user.id, "tms.task.manage.all")
    ensure_user_can_manage_task(task, current_user, is_admin=is_admin)
    ensure_task_not_blocked(task)

    task.status = TaskStatus.complete.value

    admin_ids = await get_user_ids_with_permission(acm_db, "tms.task.manage.all")
    notify_task_completed(
        db,
        task=task,
        completed_by_id=current_user.id,
        admin_ids=admin_ids,
    )

    log_audit_event(
        db=db,
        action="COMPLETE",
        entity_type="task",
        entity_id=task.id,
        user_id=current_user.id,
        message="Task marked complete",
    )
    db.commit()

    return {"message": "Task marked complete"}



@router.get("/tasks", response_model=TaskAdminListResponse)
def get_all_tasks_admin(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.list.all", current_user=get_current_user)
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    search: str | None = Query(default=None),
    status: str | None = Query(default=None),
    overdue: bool | None = Query(default=None),
    department_id: int | None = Query(default=None),
    category_id: int | None = Query(default=None),
):
    query = db.query(Task).options(
        selectinload(Task.sub_tasks),
    )

    if status:
        query = query.filter(Task.status == status)

    if department_id:
        query = query.filter(Task.department_id == department_id)

    if category_id:
        query = query.filter(Task.category_id == category_id)

    if search:
        search_pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(Task.title.ilike(search_pattern), Task.description.ilike(search_pattern))
        )

    if overdue is not None:
        all_tasks = query.order_by(Task.id.desc()).all()
        filtered_tasks = [t for t in all_tasks if is_task_overdue(t) is overdue]
        total = len(filtered_tasks)
        tasks = filtered_tasks[(page - 1) * page_size : page * page_size]
    else:
        total = query.count()
        tasks = (
            query.order_by(Task.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

    result = []
    valid_statuses = {status.value for status in TaskStatus}
    for task in tasks:
        safe_status = task.status if task.status in valid_statuses else TaskStatus.not_complete.value
        result.append(
            {
                "id": task.id,
                "title": task.title,
                "description": task.description,
                "non_priority_flag": task.non_priority_flag,
                "status": safe_status,
                "tag": compute_task_tag(task),
                "is_overdue": is_task_overdue(task),
                "blocked_at": task.blocked_at,
                "blocked_reason": task.blocked_reason,
                "blocked_by": serialize_user_reference(task.blocked_by),
                "previous_status": task.previous_status,
                "total_blocked_seconds": int(task.total_blocked_seconds or 0),
                "estimated_days": task.estimated_days,
                "estimated_hours": task.estimated_hours,
                "start_date": task.start_date,
                "end_date": task.end_date,
                "created_by": serialize_user_reference(task.created_by),
                "department": _serialize_task_department_reference(task),
                "department_id": task.department_id,
                "category": _serialize_task_category_reference(task),
            }
        )

    return {
        "items": result,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }



@router.get("/tasks/{task_id}", response_model=TaskWithSubTasksResponse)
async def get_task_by_id(
    task_id: int,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission(
            ["tms.task.read", "tms.task.list.all"],
            condition="ANY",
            current_user=get_current_user,
        )
    ),
):
    pending_create_sub_task_ids = (
        db.query(SubTaskUpdateRequest.sub_task_id)
        .filter(
            SubTaskUpdateRequest.request_type == SubTaskUpdateRequestType.create.value,
            SubTaskUpdateRequest.status == SubTaskUpdateRequestStatus.pending.value,
        )
    )

    rejected_create_sub_task_ids = (
        db.query(SubTaskUpdateRequest.sub_task_id)
        .filter(
            SubTaskUpdateRequest.request_type == SubTaskUpdateRequestType.create.value,
            SubTaskUpdateRequest.status == SubTaskUpdateRequestStatus.rejected.value,
        )
    )

    sub_tasks_loader = (
        selectinload(
            Task.sub_tasks.and_(
                ~SubTask.id.in_(pending_create_sub_task_ids),
                ~SubTask.id.in_(rejected_create_sub_task_ids),
            )
        )
    )

    task = (
        db.query(Task)
        .options(
            sub_tasks_loader,
        )
        .filter(Task.id == task_id)
        .first()
    )

    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    is_admin = await check_permission(acm_db, current_user.id, "tms.task.list.all")
    ensure_user_can_manage_task(task, current_user, is_admin=is_admin)

    return _serialize_task(task, include_sub_tasks=True, db=db, current_user=current_user, is_admin=is_admin)


@router.get("/tasks/{task_id}/progress", response_model=TaskProgressResponse)
async def get_task_progress(
    task_id: int,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission(
            ["tms.task.read", "tms.task.list.all"],
            condition="ANY",
            current_user=get_current_user,
        )
    ),
):
    task = db.query(Task).filter(Task.id == task_id).first()

    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    is_admin = await check_permission(acm_db, current_user.id, "tms.task.list.all")
    ensure_user_can_manage_task(task, current_user, is_admin=is_admin)
    ensure_task_not_blocked(task)

    excluded_sub_task_ids = (
        db.query(SubTaskUpdateRequest.sub_task_id)
        .filter(
            SubTaskUpdateRequest.request_type == SubTaskUpdateRequestType.create.value,
            SubTaskUpdateRequest.status.in_([
                SubTaskUpdateRequestStatus.pending.value,
                SubTaskUpdateRequestStatus.rejected.value,
            ]),
        )
    )

    total_subtasks = (
        db.query(func.count(SubTask.id))
        .filter(SubTask.task_id == task_id)
        .filter(~SubTask.id.in_(excluded_sub_task_ids))
        .scalar()
        or 0
    )

    completed_subtasks = (
        db.query(func.count(SubTask.id))
        .filter(SubTask.task_id == task_id)
        .filter(SubTask.status == SubTaskStatus.complete.value)
        .filter(~SubTask.id.in_(excluded_sub_task_ids))
        .scalar()
        or 0
    )

    completed_weightage = (
        db.query(func.coalesce(func.sum(SubTask.weightage_priority), 0))
        .filter(SubTask.task_id == task_id)
        .filter(SubTask.status == SubTaskStatus.complete.value)
        .filter(~SubTask.id.in_(excluded_sub_task_ids))
        .scalar()
    )

    progress_percentage = round(completed_weightage, 2)

    return {
        "task_id": task_id,
        "total_subtasks": total_subtasks,
        "completed_subtasks": completed_subtasks,
        "progress_percentage": progress_percentage,
        "is_completed": total_subtasks > 0 and completed_subtasks == total_subtasks,
    }


@router.get("/tasks/{task_id}/timeline", response_model=TaskTimelineResponse)
async def get_task_timeline(
    task_id: int,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission(
            ["tms.task.read", "tms.task.list.all"],
            condition="ANY",
            current_user=get_current_user,
        )
    ),
):
    task = (
        db.query(Task)
        .options(selectinload(Task.sub_tasks))
        .filter(Task.id == task_id)
        .first()
    )

    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    is_admin = await check_permission(acm_db, current_user.id, "tms.task.list.all")
    ensure_user_can_manage_task(task, current_user, is_admin=is_admin)
    ensure_task_not_blocked(task)

    excluded_sub_task_ids = (
        db.query(SubTaskUpdateRequest.sub_task_id)
        .filter(
            SubTaskUpdateRequest.request_type == SubTaskUpdateRequestType.create.value,
            SubTaskUpdateRequest.status.in_([
                SubTaskUpdateRequestStatus.pending.value,
                SubTaskUpdateRequestStatus.rejected.value,
            ]),
        )
    )

    valid_sub_tasks = (
        db.query(SubTask)
        .filter(
            SubTask.task_id == task.id,
            ~SubTask.id.in_(excluded_sub_task_ids),
        )
        .all()
    )

    total_estimated_hours, total_actual_hours, total_expected_hours = (
        calculate_task_behind_hours_from_sub_tasks(valid_sub_tasks)
    )

    sub_tasks_timeline = []

    for sub_task in task.sub_tasks:
        timing = build_sub_task_timing_fields(sub_task)

        sub_tasks_timeline.append(
            {
                "sub_task_id": sub_task.id,
                "title": sub_task.title,
                "status": sub_task.status,
                "priority": sub_task.weightage_priority,
                "estimated_hours": timing["total_estimated_hours"],
                "elapsed_hours": timing["elapsed_hours"],
                "expected_completion_hours": timing["expected_completion_hours"],
                "actual_hours": timing["total_actual_hours"],
                "start_date": sub_task.start_date,
                "end_date": sub_task.end_date,
                "assigned_to": _serialize_user_reference(sub_task.assigned_to)
            }
        )

    if total_estimated_hours > 0:
        estimated_percentage = 100.0
        actual_percentage = round((total_actual_hours / total_estimated_hours) * 100, 2)
        behind_percentage = round((total_expected_hours / total_estimated_hours) * 100, 2)
    else:
        estimated_percentage = 0.0
        actual_percentage = 0.0
        behind_percentage = 0.0

    # Determine status based on actual vs estimated hours
    if total_actual_hours < total_expected_hours:
        status = "behind"
    elif total_actual_hours == total_expected_hours:
        status = "on time"
    else:
        status = "ahead"

    # Calculate expected_days from expected_hours (non-decimal)
    expected_days = int(total_expected_hours / 24) if total_expected_hours > 0 else 0

    return {
        "task_id": task.id,
        "task_title": task.title,
        "start_date": task.start_date,
        "end_date": task.end_date,
        "total_estimated_hours": total_estimated_hours,
        "total_actual_hours": total_actual_hours,
        "total_expected_hours": total_expected_hours,
        "expected_days": expected_days,
        "status": status,
        "bars": [
            {
                "key": "estimated",
                "label": "How much time it will take",
                "hours": total_estimated_hours,
                "percentage": estimated_percentage,
            },
            {
                "key": "actual",
                "label": "How much time user took",
                "hours": total_actual_hours,
                "percentage": actual_percentage,
            },
            {
                "key": "expected",
                "label": "How much time it should have taken",
                "hours": total_expected_hours,
                "percentage": behind_percentage,
            },
        ]
    }


@router.put(
    "/tasks/{task_id}/subtasks/priorities",
    response_model=TaskPriorityBulkUpdateResponse,
)
@router.post(
    "/tasks/{task_id}/subtasks/priorities",
    response_model=TaskPriorityBulkUpdateResponse,
)
def update_task_sub_task_priorities(
    task_id: int,
    payload: TaskPriorityBulkUpdateRequest,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.manage.all", current_user=get_current_user)
    ),
):
    task = (
        db.query(Task)
        .options(selectinload(Task.sub_tasks))
        .filter(Task.id == task_id)
        .first()
    )
    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    ensure_user_can_manage_task(task, current_user, is_admin=True)
    ensure_task_not_blocked(task)

    if not task.sub_tasks:
        raise api_error(
            status_code=400,
            code="SUBTASKS_NOT_FOUND",
            message="Task has no sub-tasks to reprioritize",
        )

    if not payload.items:
        raise api_error(
            status_code=400,
            code="EMPTY_PRIORITY_PAYLOAD",
            message="Provide all sub-task priorities in items",
        )

    if len(payload.items) != len(task.sub_tasks):
        raise api_error(
            status_code=400,
            code="INCOMPLETE_PRIORITY_PAYLOAD",
            message="Payload must include every sub-task exactly once",
        )

    payload_ids = [item.sub_task_id for item in payload.items]
    if len(set(payload_ids)) != len(payload_ids):
        raise api_error(
            status_code=400,
            code="DUPLICATE_SUBTASK_IN_PAYLOAD",
            message="Each sub-task id must appear only once",
        )

    existing_ids = {sub_task.id for sub_task in task.sub_tasks}
    if set(payload_ids) != existing_ids:
        raise api_error(
            status_code=400,
            code="INVALID_SUBTASK_SET",
            message="Payload sub-task ids must exactly match this task's sub-tasks",
        )

    raw_priorities = [item.weightage_priority for item in payload.items]
    if task.non_priority_flag:
        for raw_priority in raw_priorities:
            _validate_raw_weightage_priority(raw_priority, True)
    else:
        for raw_priority in raw_priorities:
            _validate_raw_weightage_priority(raw_priority, False)

    normalized_priorities = _normalize_weightage_priority_values(raw_priorities)

    priority_map = {
        item.sub_task_id: normalized_priority
        for item, normalized_priority in zip(payload.items, normalized_priorities)
    }
    raw_priority_map = {item.sub_task_id: item.weightage_priority for item in payload.items}
    for sub_task in task.sub_tasks:
        if task.non_priority_flag:
            sub_task.weightage_priority = 0
            sub_task.raw_weightage_priority = 0
        else:
            sub_task.weightage_priority = priority_map[sub_task.id]
            sub_task.raw_weightage_priority = raw_priority_map[sub_task.id]

    db.flush()
    total_priority = 0 if task.non_priority_flag else sum(normalized_priorities)

    log_audit_event(
        db=db,
        action="UPDATE",
        entity_type="task",
        entity_id=task.id,
        user_id=current_user.id,
        message="Sub-task priorities updated in bulk",
        details={"sub_task_count": len(payload.items), "total_priority": total_priority},
    )
    db.commit()

    return {
        "task_id": task.id,
        "total_priority": total_priority,
        "items": [
            {
                "sub_task_id": item.sub_task_id,
                "weightage_priority": 0 if task.non_priority_flag else normalized_priority,
            }
            for item, normalized_priority in zip(payload.items, normalized_priorities)
        ],
    }


@router.put("/tasks/{task_id}", response_model=TaskResponse)
async def update_task(
    task_id: int,
    task_update: TaskUpdate,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.update", current_user=get_current_user)
    ),
):
    task = db.query(Task).filter(Task.id == task_id).first()

    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    update_data = task_update.dict(exclude_unset=True)

    if not update_data:
        raise api_error(
            status_code=400,
            code="EMPTY_UPDATE_PAYLOAD",
            message="Provide at least one field to update",
        )

    effective_non_priority_flag = update_data.get("non_priority_flag", task.non_priority_flag)

    is_admin = await check_permission(acm_db, current_user.id, "tms.task.manage.all")
    if not is_admin:
        if effective_non_priority_flag:
            _apply_task_update(db, task, update_data)
            log_audit_event(
                db=db,
                action="UPDATE",
                entity_type="task",
                entity_id=task.id,
                user_id=current_user.id,
                message="Task updated",
                details={"updated_fields": list(update_data.keys()), "non_priority_flag": True},
            )
            db.commit()
            db.refresh(task)
            return _serialize_task(task)

        pending_request = (
            db.query(TaskUpdateRequest)
            .filter(TaskUpdateRequest.task_id == task.id)
            .filter(TaskUpdateRequest.requested_by == current_user.id)
            .filter(TaskUpdateRequest.status == TaskUpdateRequestStatus.pending.value)
            .first()
        )

        if pending_request:
            raise api_error(
                status_code=409,
                code="TASK_UPDATE_REQUEST_ALREADY_PENDING",
                message="You already have a pending update request for this task",
            )

        if "status" in update_data and task.status == TaskStatus.complete.value:
            raise api_error(
                status_code=400,
                code="TASK_ALREADY_COMPLETE",
                message="A completed task cannot be reopened",
            )

        if "status" in update_data and update_data["status"] is not None:
            update_data["status"] = update_data["status"].value

        request = TaskUpdateRequest(
            task_id=task.id,
            requested_by=current_user.id,
            status=TaskUpdateRequestStatus.pending.value,
            requested_changes=update_data,
        )
        db.add(request)

        log_audit_event(
            db=db,
            action="CREATE",
            entity_type="task_update_request",
            entity_id=task.id,
            user_id=current_user.id,
            message="Task update approval requested",
            details={"requested_fields": list(update_data.keys())},
        )
        db.commit()
        db.refresh(request)
        return _serialize_task(task)

    _apply_task_update(db, task, update_data)

    log_audit_event(
        db=db,
        action="UPDATE",
        entity_type="task",
        entity_id=task.id,
        user_id=current_user.id,
        message="Task updated",
        details={"updated_fields": list(update_data.keys())},
    )
    db.commit()
    db.refresh(task)

    return _serialize_task(task)


@router.post("/tasks/{task_id}/revise", response_model=TaskResponse)
async def revise_task(
    task_id: int,
    payload: TaskVersionBumpRequest,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.manage.all", current_user=get_current_user)
    ),
):
    task = db.query(Task).filter(Task.id == task_id).first()

    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    if task.status != TaskStatus.complete.value:
        raise api_error(
            status_code=400,
            code="TASK_NOT_COMPLETE",
            message="Only completed tasks can be revised",
        )

    if not payload.sub_tasks:
        raise api_error(
            status_code=422,
            code="SUBTASKS_REQUIRED",
            message="Sub-tasks are required for revision",
        ) 

    current_major = task.version_major
    current_minor = task.version_minor
    current_patch = task.version_patch

    if payload.bump_type == "major":
        next_major = current_major + 1
        next_minor = 0
        next_patch = 0
    elif payload.bump_type == "minor":
        next_major = current_major
        next_minor = current_minor + 1
        next_patch = 0
    else:
        next_major = current_major
        next_minor = current_minor
        next_patch = current_patch + 1

    revision_sub_tasks = payload.sub_tasks

    revision_payload = TaskCreate(
        title=task.title,
        description=task.description,
        non_priority_flag=task.non_priority_flag,
        sub_tasks=revision_sub_tasks,
        department_id=task.department_id,
        category_id=task.category_id,
    )

    new_task, created_sub_tasks = await _create_task_from_payload(
        db,
        acm_db,
        revision_payload,
        creator_id=current_user.id,
        current_user=current_user,
        is_admin=True,
    )

    new_task.status = TaskStatus.not_complete.value
    new_task.version_major = next_major
    new_task.version_minor = next_minor
    new_task.version_patch = next_patch
    new_task.parent_task_id = task.id

    recalculate_task_estimated_time(db, new_task.id)

    db.commit()
    db.refresh(new_task)
    for sub_task in created_sub_tasks:
        db.refresh(sub_task)


    log_audit_event(
        db=db,
        action="REVISE",
        entity_type="task",
        entity_id=new_task.id,
        user_id=current_user.id,
        message="New task version created",
        details={
            "previous_task_id": task.id,
            "new_version": f"{next_major}.{next_minor}.{next_patch}",
            "bump_type": payload.bump_type,
            "sub_tasks_count": len(created_sub_tasks),
        },
    )
    db.commit()


    return _serialize_task(new_task)


@router.delete("/tasks/{task_id}")
def delete_task(
    task_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.delete", current_user=get_current_user)
    ),
):
    task = db.query(Task).filter(Task.id == task_id).first()

    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    log_audit_event(
        db=db,
        action="DELETE",
        entity_type="task",
        entity_id=task.id,
        user_id=current_user.id,
        message="Task deleted",
        details={"title": task.title},
    )

    sub_task_ids = [sub_task.id for sub_task in db.query(SubTask.id).filter(SubTask.task_id == task.id).all()]
    if sub_task_ids:
        db.query(SubTaskUpdateRequest).filter(
            SubTaskUpdateRequest.sub_task_id.in_(sub_task_ids)
        ).delete(synchronize_session=False)

    db.query(SubTask).filter(SubTask.task_id == task.id).delete(synchronize_session=False)
    db.query(TaskUpdateRequest).filter(TaskUpdateRequest.task_id == task.id).delete(synchronize_session=False)
    db.delete(task)
    db.commit()

    return {"message": "Task deleted successfully"}
