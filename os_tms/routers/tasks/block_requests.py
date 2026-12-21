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

@router.get("/tasks/block-requests", response_model=TaskBlockRequestListResponse)
async def list_task_block_requests(
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission(
            ["tms.task.list", "tms.task.approve"],
            condition="ANY",
            current_user=get_current_user,
        )
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    status: str | None = Query(default=None),
    request_type: str | None = Query(default=None),
):
    query = db.query(TaskBlockRequest).options(
        selectinload(TaskBlockRequest.task),
    )
    if not await check_permission(acm_db, current_user.id, "tms.task.approve"):
        query = query.filter(TaskBlockRequest.requested_by == current_user.id)
    if status:
        query = query.filter(TaskBlockRequest.status == status)
    if request_type:
        query = query.filter(TaskBlockRequest.request_type == request_type)
    total = query.count()
    items = (
        query.order_by(TaskBlockRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {
        "items": [_serialize_block_request(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.post("/tasks/block-requests/{request_id}/decision", response_model=TaskBlockRequestResponse)
def decide_task_block_request(
    request_id: int,
    payload: TaskBlockRequestDecision,
    db: Session = Depends(get_db),
    admin: CurrentUser = Depends(
        require_permission("tms.task.approve", current_user=get_current_user)
    ),
):
    req = db.query(TaskBlockRequest).filter(TaskBlockRequest.id == request_id).first()
    if not req:
        raise api_error(status_code=404, code="BLOCK_REQUEST_NOT_FOUND", message="Block request not found")
    if req.status != TaskBlockRequestStatus.pending.value:
        raise api_error(status_code=409, code="BLOCK_REQUEST_ALREADY_REVIEWED", message="Block request already reviewed")

    task = db.query(Task).filter(Task.id == req.task_id).first()
    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    req.reviewed_by = admin.id
    req.reviewed_at = datetime.utcnow()
    req.review_comment = payload.comment
    req_type = getattr(req, "request_type", TaskBlockRequestType.block.value)

    if payload.decision == "approve":
        if req_type == TaskBlockRequestType.unblock.value:
            _apply_task_unblock(db, task, admin)
        else:
            _apply_task_block(db, task, admin, req.reason)
        req.status = TaskBlockRequestStatus.approved.value
    else:
        req.status = TaskBlockRequestStatus.rejected.value
        log_audit_event(
            db=db,
            action=(
                "REJECT_UNBLOCK_REQUEST"
                if req_type == TaskBlockRequestType.unblock.value
                else "REJECT_BLOCK_REQUEST"
            ),
            entity_type="task",
            entity_id=task.id,
            user_id=admin.id,
            message=f"Rejected {req_type} request #{req.id}: {payload.comment or ''}",
        )

    db.commit()
    db.refresh(req)
    return _serialize_block_request(req)



@router.post("/tasks/{task_id}/block-request", response_model=TaskBlockRequestResponse, status_code=201)
async def create_task_block_request(
    task_id: int,
    payload: TaskBlockRequestCreate,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.update", current_user=get_current_user)
    ),
):
    is_admin = await check_permission(acm_db, current_user.id, "tms.task.manage.all")
    return _create_block_or_unblock_request(
        db, task_id, payload, current_user, TaskBlockRequestType.block, is_admin=is_admin
    )


@router.post("/tasks/{task_id}/unblock-request", response_model=TaskBlockRequestResponse, status_code=201)
async def create_task_unblock_request(
    task_id: int,
    payload: TaskBlockRequestCreate,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.update", current_user=get_current_user)
    ),
):
    is_admin = await check_permission(acm_db, current_user.id, "tms.task.manage.all")
    return _create_block_or_unblock_request(
        db, task_id, payload, current_user, TaskBlockRequestType.unblock, is_admin=is_admin
    )


@router.post("/tasks/{task_id}/block", response_model=TaskResponse)
def block_task_admin(
    task_id: int,
    payload: TaskBlockDirectRequest | None = None,
    db: Session = Depends(get_db),
    admin: CurrentUser = Depends(
        require_permission("tms.task.manage.all", current_user=get_current_user)
    ),
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")
    reason = payload.reason.strip() if payload and payload.reason else None
    _apply_task_block(db, task, admin, reason)
    db.commit()
    db.refresh(task)
    return _serialize_task(task)


@router.post("/tasks/{task_id}/unblock", response_model=TaskResponse)
def unblock_task_admin(
    task_id: int,
    db: Session = Depends(get_db),
    admin: CurrentUser = Depends(
        require_permission("tms.task.manage.all", current_user=get_current_user)
    ),
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")
    _apply_task_unblock(db, task, admin)
    db.commit()
    db.refresh(task)
    return _serialize_task(task)


