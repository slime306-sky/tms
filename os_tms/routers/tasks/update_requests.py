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

@router.get("/task-update-requests/my", response_model=TaskUpdateRequestListResponse)
def get_my_task_update_requests(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.list", current_user=get_current_user)
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
):
    query = db.query(TaskUpdateRequest).filter(TaskUpdateRequest.requested_by == current_user.id)

    total = query.count()
    items = (
        query.order_by(TaskUpdateRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "items": [_serialize_task_update_request(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.get("/task-update-requests", response_model=TaskUpdateRequestListResponse)
def get_all_task_update_requests(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.approve", current_user=get_current_user)
    ),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
):
    query = db.query(TaskUpdateRequest)
    if status:
        query = query.filter(TaskUpdateRequest.status == status)

    total = query.count()
    items = (
        query.order_by(TaskUpdateRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "items": [_serialize_task_update_request(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }



@router.put("/task-update-requests/{request_id}/approve", response_model=TaskUpdateRequestResponse)
def approve_task_update_request(
    request_id: int,
    payload: TaskUpdateRequestDecision,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.approve", current_user=get_current_user)
    ),
):
    request = db.query(TaskUpdateRequest).filter(TaskUpdateRequest.id == request_id).first()
    if not request:
        raise api_error(status_code=404, code="TASK_UPDATE_REQUEST_NOT_FOUND", message="Task update request not found")

    if request.status != TaskUpdateRequestStatus.pending.value:
        raise api_error(
            status_code=400,
            code="TASK_UPDATE_REQUEST_ALREADY_REVIEWED",
            message="Request is already reviewed",
        )

    task = db.query(Task).filter(Task.id == request.task_id).first()
    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    update_data = dict(request.requested_changes or {})
    _apply_task_update(task, update_data)

    request.status = TaskUpdateRequestStatus.approved.value
    request.review_comment = payload.comment
    request.reviewed_by = current_user.id
    request.reviewed_at = datetime.utcnow()

    log_audit_event(
        db=db,
        action="APPROVE",
        entity_type="task_update_request",
        entity_id=request.id,
        user_id=current_user.id,
        message="Task update request approved",
        details={"task_id": request.task_id},
    )

    notify_task_decision(
        db,
        request_id=request.id,
        task_title=task.title,
        requested_by_id=request.requested_by,
        approved=True,
        reviewed_by_id=current_user.id,
        comment=request.review_comment,
        task_id=task.id,
    )

    db.commit()
    db.refresh(request)
    return _serialize_task_update_request(request)


@router.put("/task-update-requests/{request_id}/reject", response_model=TaskUpdateRequestResponse)
def reject_task_update_request(
    request_id: int,
    payload: TaskUpdateRequestDecision,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.approve", current_user=get_current_user)
    ),
):
    request = db.query(TaskUpdateRequest).filter(TaskUpdateRequest.id == request_id).first()
    if not request:
        raise api_error(status_code=404, code="TASK_UPDATE_REQUEST_NOT_FOUND", message="Task update request not found")

    if request.status != TaskUpdateRequestStatus.pending.value:
        raise api_error(
            status_code=400,
            code="TASK_UPDATE_REQUEST_ALREADY_REVIEWED",
            message="Request is already reviewed",
        )

    request.status = TaskUpdateRequestStatus.rejected.value
    request.review_comment = payload.comment
    request.reviewed_by = current_user.id
    request.reviewed_at = datetime.utcnow()

    log_audit_event(
        db=db,
        action="REJECT",
        entity_type="task_update_request",
        entity_id=request.id,
        user_id=current_user.id,
        message="Task update request rejected",
        details={"task_id": request.task_id},
    )

    notify_task_decision(
        db,
        request_id=request.id,
        task_title="Task update request",
        requested_by_id=request.requested_by,
        approved=False,
        reviewed_by_id=current_user.id,
        comment=request.review_comment,
        task_id=request.task_id,
    )

    db.commit()
    db.refresh(request)
    return _serialize_task_update_request(request)


