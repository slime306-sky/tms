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

@router.get("/subtask-update-requests/my", response_model=SubTaskUpdateRequestListResponse)
def get_my_sub_task_update_requests(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.subtask.list", current_user=get_current_user)
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
):
    query = db.query(SubTaskUpdateRequest).filter(
        SubTaskUpdateRequest.requested_by == current_user.id
    )

    total = query.count()
    items = (
        query.order_by(SubTaskUpdateRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "items": [_serialize_sub_task_update_request(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.get("/subtask-update-requests", response_model=SubTaskUpdateRequestListResponse)
def get_all_sub_task_update_requests(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.subtask.approve", current_user=get_current_user)
    ),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
):
    query = db.query(SubTaskUpdateRequest)
    if status:
        query = query.filter(SubTaskUpdateRequest.status == status)

    total = query.count()
    items = (
        query.order_by(SubTaskUpdateRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "items": [_serialize_sub_task_update_request(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.put("/subtask-update-requests/{request_id}/approve", response_model=SubTaskUpdateRequestResponse)
def approve_sub_task_update_request(
    request_id: int,
    payload: SubTaskUpdateRequestDecision,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.subtask.approve", current_user=get_current_user)
    ),
):
    request = db.query(SubTaskUpdateRequest).filter(SubTaskUpdateRequest.id == request_id).first()
    if not request:
        raise api_error(
            status_code=404,
            code="SUBTASK_UPDATE_REQUEST_NOT_FOUND",
            message="Sub-task update request not found",
        )

    if request.status != SubTaskUpdateRequestStatus.pending.value:
        raise api_error(
            status_code=400,
            code="SUBTASK_UPDATE_REQUEST_ALREADY_REVIEWED",
            message="Request is already reviewed",
        )

    sub_task = db.query(SubTask).filter(SubTask.id == request.sub_task_id).first()
    if not sub_task:
        raise api_error(
            status_code=404,
            code="SUBTASK_NOT_FOUND",
            message="Sub task not found",
        )

    update_data = dict(request.requested_changes or {})
    if payload.weightage_priority is not None:
        update_data["weightage_priority"] = payload.weightage_priority
    if payload.subtask_priority is not None:
        update_data["subtask_priority"] = payload.subtask_priority

    _normalize_update_data(db, sub_task, update_data)
    old_task_id = sub_task.task_id
    target_task_id = update_data.get("task_id", sub_task.task_id)
    target_task = validate_task(db, target_task_id)
    effective_non_priority_flag = sub_task.non_priority_flag
    if effective_non_priority_flag:
        update_data["weightage_priority"] = 0
        update_data["subtask_priority"] = SubTaskPriority.medium.value
    elif request.request_type == SubTaskUpdateRequestType.create.value or "weightage_priority" in update_data:
        _validate_raw_weightage_priority(
            update_data.get("weightage_priority"),
            False,
            required=request.request_type == SubTaskUpdateRequestType.create.value,
        )

    _validate_sub_task_update_constraints(db, sub_task, update_data)
    _apply_sub_task_update(db, sub_task, update_data)

    if request.request_type == SubTaskUpdateRequestType.create.value:
        request.status = SubTaskUpdateRequestStatus.approved.value
        request.review_comment = payload.comment
        request.reviewed_by = current_user.id
        request.reviewed_at = datetime.utcnow()
        db.flush()

    if target_task_id != old_task_id:
        old_task = validate_task(db, old_task_id)
        _rebalance_task_weightage_priorities(db, old_task_id)
        _rebalance_task_weightage_priorities(db, target_task_id)
    elif "weightage_priority" in update_data:
        _rebalance_task_weightage_priorities(db, target_task_id)

    if request.request_type != SubTaskUpdateRequestType.create.value:
        request.status = SubTaskUpdateRequestStatus.approved.value
        request.review_comment = payload.comment
        request.reviewed_by = current_user.id
        request.reviewed_at = datetime.utcnow()

    log_audit_event(
        db=db,
        action="APPROVE",
        entity_type="sub_task_update_request",
        entity_id=request.id,
        user_id=current_user.id,
        message="Sub-task update request approved",
        details={"sub_task_id": request.sub_task_id},
    )
    db.commit()
    db.refresh(request)
    return _serialize_sub_task_update_request(request)


@router.put("/subtask-update-requests/{request_id}/reject", response_model=SubTaskUpdateRequestResponse)
def reject_sub_task_update_request(
    request_id: int,
    payload: SubTaskUpdateRequestDecision,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.subtask.approve", current_user=get_current_user)
    ),
):
    request = db.query(SubTaskUpdateRequest).filter(SubTaskUpdateRequest.id == request_id).first()
    if not request:
        raise api_error(
            status_code=404,
            code="SUBTASK_UPDATE_REQUEST_NOT_FOUND",
            message="Sub-task update request not found",
        )

    if request.status != SubTaskUpdateRequestStatus.pending.value:
        raise api_error(
            status_code=400,
            code="SUBTASK_UPDATE_REQUEST_ALREADY_REVIEWED",
            message="Request is already reviewed",
        )

    request.status = SubTaskUpdateRequestStatus.rejected.value
    request.review_comment = payload.comment
    request.reviewed_by = current_user.id
    request.reviewed_at = datetime.utcnow()

    log_audit_event(
        db=db,
        action="REJECT",
        entity_type="sub_task_update_request",
        entity_id=request.id,
        user_id=current_user.id,
        message="Sub-task update request rejected",
        details={"sub_task_id": request.sub_task_id},
    )
    db.commit()
    db.refresh(request)
    return _serialize_sub_task_update_request(request)


