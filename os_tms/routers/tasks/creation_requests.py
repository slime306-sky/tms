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

@router.get("/task-creation-requests/my", response_model=TaskCreationRequestListResponse)
def get_my_task_creation_requests(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.list", current_user=get_current_user)
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
):
    query = db.query(TaskCreationRequest).filter(TaskCreationRequest.requested_by == current_user.id)

    total = query.count()
    items = (
        query.order_by(TaskCreationRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "items": [_serialize_task_creation_request(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.get("/task-creation-requests", response_model=TaskCreationRequestListResponse)
def get_all_task_creation_requests(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.approve", current_user=get_current_user)
    ),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
):
    query = db.query(TaskCreationRequest)
    if status:
        query = query.filter(TaskCreationRequest.status == status)

    total = query.count()
    items = (
        query.order_by(TaskCreationRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "items": [_serialize_task_creation_request(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.put("/task-creation-requests/{request_id}/approve", response_model=TaskCreationRequestResponse)
async def approve_task_creation_request(
    request_id: int,
    payload: TaskCreationRequestDecision,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.approve", current_user=get_current_user)
    ),
):
    logger = logging.getLogger(__name__)

    try:
        request = (
            db.query(TaskCreationRequest)
            .filter(TaskCreationRequest.id == request_id)
            .with_for_update(nowait=False)
            .first()
        )
        if not request:
            raise api_error(
                status_code=404,
                code="TASK_CREATION_REQUEST_NOT_FOUND",
                message="Task creation request not found",
            )

        if request.status != TaskCreationRequestStatus.pending.value:
            raise api_error(
                status_code=400,
                code="TASK_CREATION_REQUEST_ALREADY_REVIEWED",
                message="Request is already reviewed",
            )

        # Ensure requester still exists and is active
        requester = get_auth_identity(request.requested_by)
        if not requester:
            raise api_error(
                status_code=400,
                code="REQUESTER_NOT_FOUND",
                message="User who requested this task no longer exists",
            )
        if not requester.is_active:
            raise api_error(
                status_code=400,
                code="REQUESTER_INACTIVE",
                message="User who requested this task is inactive",
            )

        # Parse stored payload (support legacy and wrapped payload)
        stored = request.requested_payload
        if isinstance(stored, dict) and "payload" in stored:
            payload_body = dict(stored["payload"])
            stored_version = stored.get("version", 1)
            if "department_id" not in payload_body and stored.get("department_id") is not None:
                payload_body["department_id"] = stored["department_id"]
            if "category_id" not in payload_body and stored.get("category_id") is not None:
                payload_body["category_id"] = stored["category_id"]
        else:
            payload_body = stored
            stored_version = 1

        try:
            original_task = TaskCreate(**payload_body)
            # attach stored fingerprints to the TaskCreate instance for later matching
            if isinstance(stored, dict):
                if "subtask_fingerprints" in stored:
                    setattr(original_task, "_stored_subtask_fingerprints", stored.get("subtask_fingerprints"))
            # If temporary ids were embedded in the stored payload sub_tasks, extract them
            stored_temp_ids = None
            if isinstance(payload_body, dict) and payload_body.get("sub_tasks"):
                maybe_ids = [st.get("temporary_subtask_id") if isinstance(st, dict) else None for st in payload_body.get("sub_tasks")]
                if any(maybe_ids):
                    stored_temp_ids = maybe_ids
            # Fallback to separate array key if present (legacy)
            if isinstance(stored, dict) and "subtask_temporary_ids" in stored:
                stored_temp_ids = stored.get("subtask_temporary_ids")
            if stored_temp_ids is not None:
                setattr(original_task, "_stored_subtask_temporary_ids", stored_temp_ids)
            # enforce stored payload version compatibility
            stored_version = stored.get("version", 1) if isinstance(stored, dict) else 1
            if stored_version > getattr(TaskCreate, "__payload_version__", 1):
                raise api_error(
                    status_code=400,
                    code="UNSUPPORTED_STORED_PAYLOAD_VERSION",
                    message="Stored task payload version is newer than supported by this service",
                    details={"stored_version": stored_version, "supported_version": getattr(TaskCreate, "__payload_version__", 1)},
                )
        except Exception as exc:
            # Audit failure in separate session; don't let audit errors break main flow
            try:
                separate_session = SessionLocal()
                log_audit_event(
                    db=separate_session,
                    action="APPROVE_FAILED",
                    entity_type="task_creation_request",
                    entity_id=request.id,
                    user_id=current_user.id,
                    message="Task creation request approval failed - deserialization error",
                    details={"error": str(exc)},
                )
                separate_session.commit()
                separate_session.close()
            except Exception as audit_exc:
                logger.exception("Failed to write separate audit log: %s", audit_exc)
            raise api_error(
                status_code=400,
                code="INVALID_STORED_PAYLOAD",
                message="Stored task payload is corrupted or invalid",
                dev_message=str(exc),
            )

        override_diff = {}
        task_payload = original_task.model_copy(deep=True)
        task_payload.department_id = original_task.department_id
        task_payload.category_id = original_task.category_id
        if payload.approved_payload:
            override_diff = _validate_approved_payload_safe_override(original_task, payload.approved_payload)
            if payload.approved_payload.non_priority_flag is not None:
                task_payload.non_priority_flag = payload.approved_payload.non_priority_flag

            if payload.approved_payload.sub_tasks is not None and task_payload.sub_tasks is not None:
                approved_sub_tasks = []
                original_temp_ids = []
                stored_temp_ids = getattr(original_task, "_stored_subtask_temporary_ids", None)
                if isinstance(stored_temp_ids, list):
                    original_temp_ids = stored_temp_ids

                original_lookup: dict[str, list[int]] = {}

                def _fingerprint_from_obj(st):
                    title = getattr(st, "title", None) or (st.get("title") if isinstance(st, dict) else "")
                    desc = getattr(st, "description", None) or (st.get("description") if isinstance(st, dict) else "")
                    days = getattr(st, "estimated_days", None) or (st.get("estimated_days") if isinstance(st, dict) else "")
                    hours = getattr(st, "estimated_hours", None) or (st.get("estimated_hours") if isinstance(st, dict) else "")
                    assignee = getattr(st, "assigned_to_username", None) or (st.get("assigned_to_username") if isinstance(st, dict) else "")
                    return f"{str(title).strip().lower()}|{str(desc).strip().lower()}|{str(days)}|{str(hours)}|{str(assignee).strip().lower()}"

                for idx, st in enumerate(original_task.sub_tasks or []):
                    if idx < len(original_temp_ids) and original_temp_ids[idx] is not None:
                        original_lookup.setdefault(f"client:{original_temp_ids[idx]}", []).append(idx)
                    original_lookup.setdefault(_fingerprint_from_obj(st), []).append(idx)

                for override_st in payload.approved_payload.sub_tasks:
                    temporary_id = getattr(override_st, "temporary_subtask_id", None)
                    orig_idx = None
                    if temporary_id is not None and f"client:{temporary_id}" in original_lookup and original_lookup[f"client:{temporary_id}"]:
                        orig_idx = original_lookup[f"client:{temporary_id}"].pop(0)
                    else:
                        fp = _fingerprint_from_obj(override_st)
                        if fp in original_lookup and original_lookup[fp]:
                            orig_idx = original_lookup[fp].pop(0)
                    if orig_idx is None:
                        raise api_error(
                            status_code=400,
                            code="UNMATCHED_OVERRIDE_SUBTASK",
                            message="Override sub_task does not match any original sub_task",
                            details={"temporary_id": temporary_id},
                        )

                    original_st = original_task.sub_tasks[orig_idx]
                    override_fields = getattr(override_st, "model_fields_set", set())
                    override_update = {
                        field: getattr(override_st, field)
                        for field in ("weightage_priority", "subtask_priority")
                        if field in override_fields
                    }
                    copied_sub_task = original_st.model_copy(
                        update=override_update,
                        deep=True,
                    )
                    approved_sub_tasks.append(copied_sub_task)

                task_payload.sub_tasks = approved_sub_tasks

        # Create the task (will be committed with this transaction)
        try:
            new_task, created_sub_tasks = await _create_task_from_payload(
                db,
                acm_db,
                task_payload,
                creator_id=request.requested_by,
                current_user=current_user,
                is_admin=True,
            )
        except Exception as exc:
            # Audit creation failure in separate session; keep main exception semantics
            try:
                separate_session = SessionLocal()
                log_audit_event(
                    db=separate_session,
                    action="APPROVE_FAILED",
                    entity_type="task_creation_request",
                    entity_id=request.id,
                    user_id=current_user.id,
                    message="Task creation request approval failed - task creation error",
                    details={"error": str(exc)},
                )
                separate_session.commit()
                separate_session.close()
            except Exception as audit_exc:
                logger.exception("Failed to write separate audit log for creation error: %s", audit_exc)
            raise

        # Update request as approved
        request.status = TaskCreationRequestStatus.approved.value
        request.review_comment = payload.comment
        request.reviewed_by = current_user.id
        request.reviewed_at = datetime.utcnow()
        request.approved_task_id = new_task.id

        # Include override diff in audit details
        audit_details = {
            "task_id": new_task.id,
            "sub_tasks_count": len(created_sub_tasks),
            "requested_payload": payload_body,
            "created_task_snapshot": {
                **_serialize_task(new_task, include_sub_tasks=True, db=db, current_user=current_user),
                "sub_tasks": [_serialize_sub_task(st) for st in created_sub_tasks],
            },
        }
        if override_diff:
            audit_details["override_diff"] = override_diff

        audit_details = jsonable_encoder(audit_details)

        log_audit_event(
            db=db,
            action="APPROVE",
            entity_type="task_creation_request",
            entity_id=request.id,
            user_id=current_user.id,
            message="Task creation request approved",
            details=audit_details,
        )

        notify_task_decision(
            db,
            request_id=request.id,
            task_title=new_task.title,
            requested_by_id=request.requested_by,
            approved=True,
            reviewed_by_id=current_user.id,
            comment=request.review_comment,
            task_id=new_task.id,
            subtasks=[
                {
                    "id": st.id,
                    "title": st.title,
                    "assignee": (
                        serialize_user_reference(st.assigned_to)["name"]
                        if st.assigned_to is not None
                        else "Unassigned"
                    ),
                    "estimated_days": st.estimated_days or 0,
                    "estimated_hours": st.estimated_hours or 0,
                }
                for st in created_sub_tasks
            ],
        )

        assigned_user_ids = {
            subtask.assigned_to
            for subtask in created_sub_tasks
            if subtask.assigned_to is not None
        }

        for user_id in assigned_user_ids:
            user_subtasks = [
                subtask
                for subtask in created_sub_tasks
                if subtask.assigned_to == user_id
            ]
            notify_task_assigned(
                db,
                task=new_task,
                assigned_to_id=user_id,
                assigned_by_id=current_user.id,
                subtasks=user_subtasks,
            )

        db.flush()
        db.commit()
        db.refresh(request)
        return _serialize_task_creation_request(request)
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


@router.put("/task-creation-requests/{request_id}/reject", response_model=TaskCreationRequestResponse)
def reject_task_creation_request(
    request_id: int,
    payload: TaskCreationRequestDecision,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.task.approve", current_user=get_current_user)
    ),
):
    request = db.query(TaskCreationRequest).filter(TaskCreationRequest.id == request_id).first()
    if not request:
        raise api_error(
            status_code=404,
            code="TASK_CREATION_REQUEST_NOT_FOUND",
            message="Task creation request not found",
        )

    if request.status != TaskCreationRequestStatus.pending.value:
        raise api_error(
            status_code=400,
            code="TASK_CREATION_REQUEST_ALREADY_REVIEWED",
            message="Request is already reviewed",
        )

    if not payload.comment or not payload.comment.strip():
        raise api_error(
            status_code=400,
            code="TASK_CREATION_REJECTION_REASON_REQUIRED",
            message="Rejection reason is required",
        )

    request.status = TaskCreationRequestStatus.rejected.value
    request.review_comment = payload.comment.strip()
    request.reviewed_by = current_user.id
    request.reviewed_at = datetime.utcnow()

    log_audit_event(
        db=db,
        action="REJECT",
        entity_type="task_creation_request",
        entity_id=request.id,
        user_id=current_user.id,
        message="Task creation request rejected",
        details={"requested_by": request.requested_by},
    )

    notify_task_decision(
        db,
        request_id=request.id,
        task_title="Task creation request",
        requested_by_id=request.requested_by,
        approved=False,
        reviewed_by_id=current_user.id,
        comment=request.review_comment,
    )

    db.commit()
    db.refresh(request)
    return _serialize_task_creation_request(request)


