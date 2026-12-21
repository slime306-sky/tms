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



def _has_pending_create_request(db: Session, sub_task_id: int) -> bool:
    """Check if a SubTask has a pending CREATE approval request."""
    request = (
        db.query(SubTaskUpdateRequest)
        .filter(SubTaskUpdateRequest.sub_task_id == sub_task_id)
        .filter(SubTaskUpdateRequest.request_type == SubTaskUpdateRequestType.create.value)
        .filter(SubTaskUpdateRequest.status == SubTaskUpdateRequestStatus.pending.value)
        .first()
    )
    return request is not None


def _filter_active_sub_tasks(db: Session, sub_tasks: list[SubTask], *, is_admin: bool = False) -> list[SubTask]:
    """Filter out pending CREATE subtasks for non-admin users."""
    if is_admin:
        return sub_tasks
    pending_create_ids = {st.id for st in sub_tasks if _has_pending_create_request(db, st.id)}
    return [st for st in sub_tasks if st.id not in pending_create_ids]


def _serialize_user_reference(user_or_id, fallback_id=None):
    return serialize_user_reference(fallback_id if fallback_id is not None else user_or_id)


def _serialize_task_department_reference(task: Task):
    return serialize_department_reference(task.department_id)


def _serialize_task_category_reference(task: Task):
    return serialize_category_reference(task.category_id)


def _serialize_sub_task(sub_task: SubTask):
    parent_task = getattr(sub_task, "task", None)
    return {
        "id": sub_task.id,
        "title": sub_task.title,
        "description": sub_task.description,
        "status": sub_task.status,
        "tag": compute_sub_task_tag(sub_task, parent_task),
        "is_overdue": is_sub_task_overdue(sub_task, parent_task),
        "raw_weightage_priority": sub_task.raw_weightage_priority,
        "weightage_priority": sub_task.weightage_priority,
        "subtask_priority": sub_task.subtask_priority,
        "estimated_days": sub_task.estimated_days,
        "estimated_hours": sub_task.estimated_hours,
        "start_date": sub_task.start_date,
        "end_date": sub_task.calculate_end_date() if sub_task.start_date else None,
        "actual_days": sub_task.actual_days,
        "actual_hours": sub_task.actual_hours,
        **build_sub_task_timing_fields(sub_task),
        "created_at": sub_task.created_at,
        "completed_at": sub_task.completed_at,
        "task_id": sub_task.task_id,
        "created_by": serialize_user_reference(sub_task.created_by),
        "assigned_to": serialize_user_reference(sub_task.assigned_to),
    }


def _serialize_task(
    task: Task,
    include_sub_tasks: bool = False,
    db: Session | None = None,
    current_user: CurrentUser | None = None,
    *,
    is_admin: bool = False,
):
    payload = {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "non_priority_flag": task.non_priority_flag,
        "status": task.status,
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
        "department_id": task.department_id,
        "department": _serialize_task_department_reference(task),
        "category": _serialize_task_category_reference(task),
        "version": f"{task.version_major}.{task.version_minor}.{task.version_patch}",
        "parent_task_id": task.parent_task_id,
    }

    if include_sub_tasks:
        sub_tasks = task.sub_tasks or []
        if db is not None:
            sub_tasks = _filter_active_sub_tasks(db, sub_tasks, is_admin=is_admin)
        payload["sub_tasks"] = [_serialize_sub_task(sub_task) for sub_task in sub_tasks]

    return payload


def _serialize_task_update_request(request: TaskUpdateRequest):
    return {
        "id": request.id,
        "task_id": request.task_id,
        "requested_by": serialize_user_reference(request.requested_by),
        "status": request.status,
        "requested_changes": request.requested_changes,
        "review_comment": request.review_comment,
        "reviewed_by": serialize_user_reference(request.reviewed_by),
        "created_at": request.created_at,
        "reviewed_at": request.reviewed_at,
    }


def _serialize_task_creation_request(request: TaskCreationRequest):
    def _normalize_requested_payload(requested_payload):
        if not isinstance(requested_payload, dict):
            return requested_payload

        normalized = dict(requested_payload)
        payload = normalized.get("payload")
        if isinstance(payload, dict):
            payload_copy = dict(payload)
            sub_tasks = payload_copy.get("sub_tasks")
            if isinstance(sub_tasks, list):
                temp_ids = normalized.get("subtask_temporary_ids") or normalized.get("subtask_client_ids")
                for idx, sub_task in enumerate(sub_tasks):
                    if not isinstance(sub_task, dict):
                        continue
                    embedded_id = sub_task.get("temporary_subtask_id")
                    if embedded_id is None and isinstance(temp_ids, list) and idx < len(temp_ids):
                        embedded_id = temp_ids[idx]
                    if embedded_id is None:
                        embedded_id = sub_task.get("client_subtask_id")
                    if embedded_id is not None:
                        sub_task = dict(sub_task)
                        sub_task["temporary_subtask_id"] = embedded_id
                        sub_task.pop("client_subtask_id", None)
                        sub_tasks[idx] = sub_task
                payload_copy["sub_tasks"] = sub_tasks
            normalized["payload"] = payload_copy

        normalized.pop("subtask_temporary_ids", None)
        normalized.pop("subtask_client_ids", None)
        return normalized

    return {
        "id": request.id,
        "requested_by": serialize_user_reference(request.requested_by),
        "status": request.status,
        "requested_payload": _normalize_requested_payload(request.requested_payload),
        "review_comment": request.review_comment,
        "reviewed_by": serialize_user_reference(request.reviewed_by),
        "approved_task_id": request.approved_task_id,
        "created_at": request.created_at,
        "reviewed_at": request.reviewed_at,
    }


def _validate_non_admin_task_priority_payload(task: TaskCreate):
    """Allow non-admin priority requests only when every sub-task follows the same mode.

    - non_priority_flag=True: no sub-task may explicitly set priority fields.
    - non_priority_flag=False: either all sub-tasks provide both priority fields or none do.
    """
    if not task.sub_tasks:
        return

    priority_field_set = {"weightage_priority", "subtask_priority"}
    saw_complete_priority = False
    saw_missing_priority = False

    for idx, sub_task in enumerate(task.sub_tasks):
        fields_set = getattr(sub_task, "model_fields_set", set())
        provided_fields = priority_field_set.intersection(fields_set)
        has_weightage = sub_task.weightage_priority is not None
        has_subtask_priority = sub_task.subtask_priority is not None
        has_any_priority = has_weightage or has_subtask_priority
        has_all_priority = has_weightage and has_subtask_priority

        if task.non_priority_flag:
            if has_any_priority:
                raise api_error(
                    status_code=400,
                    code="NON_PRIORITY_TASK_HAS_PRIORITY_FIELDS",
                    message="Non-priority tasks cannot include weightage_priority or subtask_priority",
                    details={"sub_task_index": idx, "restricted_fields": sorted(provided_fields)},
                )
            continue

        if provided_fields and provided_fields != priority_field_set:
            raise api_error(
                status_code=400,
                code="INCOMPLETE_SUBTASK_PRIORITY_FIELDS",
                message="Each sub-task must include both weightage_priority and subtask_priority when using priority review",
                details={"sub_task_index": idx, "provided_fields": sorted(provided_fields)},
            )

        if has_any_priority and not has_all_priority:
            raise api_error(
                status_code=400,
                code="INCOMPLETE_SUBTASK_PRIORITY_FIELDS",
                message="Each sub-task must include both weightage_priority and subtask_priority when using priority review",
                details={
                    "sub_task_index": idx,
                    "provided_fields": sorted(provided_fields),
                    "weightage_priority": sub_task.weightage_priority,
                    "subtask_priority": sub_task.subtask_priority,
                },
            )

        if has_all_priority:
            saw_complete_priority = True
        else:
            saw_missing_priority = True

    if not task.non_priority_flag and saw_complete_priority and saw_missing_priority:
        raise api_error(
            status_code=400,
            code="MIXED_SUBTASK_PRIORITY_REVIEW",
            message="Provide weightage_priority and subtask_priority for every sub-task or for none of them",
        )


def _get_non_admin_task_creation_mode(task: TaskCreate) -> str:
    """Classify the non-admin create path.

    Returns:
    - "direct" when every sub-task has both priority fields populated.
    - "approval" when no sub-task priority values are provided.
    - raises when the payload mixes complete and missing priority data.
    """
    if not task.sub_tasks:
        return "approval"

    saw_complete_priority = False
    saw_missing_priority = False

    for idx, sub_task in enumerate(task.sub_tasks):
        has_weightage = sub_task.weightage_priority is not None
        has_subtask_priority = sub_task.subtask_priority is not None
        has_any_priority = has_weightage or has_subtask_priority
        has_all_priority = has_weightage and has_subtask_priority

        if has_any_priority and not has_all_priority:
            raise api_error(
                status_code=400,
                code="INCOMPLETE_SUBTASK_PRIORITY_FIELDS",
                message="Each sub-task must include both weightage_priority and subtask_priority when using priority review",
                details={
                    "sub_task_index": idx,
                    "weightage_priority": sub_task.weightage_priority,
                    "subtask_priority": sub_task.subtask_priority,
                },
            )

        if has_all_priority:
            saw_complete_priority = True
        else:
            saw_missing_priority = True

    if saw_complete_priority and saw_missing_priority:
        raise api_error(
            status_code=400,
            code="MIXED_SUBTASK_PRIORITY_REVIEW",
            message="Provide weightage_priority and subtask_priority for every sub-task or for none of them",
        )

    return "direct" if saw_complete_priority else "approval"


def _validate_approved_payload_safe_override(original_task: TaskCreate, override_task: TaskCreate | None) -> dict:
    """Ensure approved_payload only modifies priority-related fields, not core task properties.
    Returns dict of changes for audit logging."""
    changes = {}
    if override_task is None:
        return changes

    payload_version = getattr(override_task, "__payload_version__", 1)
    if payload_version > getattr(TaskCreate, "__payload_version__", 1):
        raise api_error(
            status_code=400,
            code="UNSUPPORTED_OVERRIDE_PAYLOAD_VERSION",
            message="Override payload schema version is not supported",
            details={"provided_version": payload_version, "supported_version": getattr(TaskCreate, "__payload_version__", 1)},
        )

    # Top-level whitelist: only non-priority and sub-task priority-related fields may be overridden
    provided_top_level = getattr(override_task, "model_fields_set", set())
    allowed_top_level = {"sub_tasks", "non_priority_flag"}
    extra_top = provided_top_level.difference(allowed_top_level)
    if extra_top:
        raise api_error(
            status_code=400,
            code="INVALID_OVERRIDE_TOP_LEVEL_FIELDS",
            message="Override may only include sub_tasks and non_priority_flag",
            details={"invalid_fields": sorted(list(extra_top))},
        )

    if override_task.non_priority_flag != original_task.non_priority_flag:
        changes["non_priority_flag"] = {
            "from": original_task.non_priority_flag,
            "to": override_task.non_priority_flag,
        }

    if override_task.sub_tasks is None and original_task.sub_tasks is not None:
        raise api_error(
            status_code=400,
            code="INVALID_OVERRIDE_SUBTASKS_NULL",
            message="Cannot remove all sub_tasks in override - sub_tasks must remain",
        )

    if override_task.sub_tasks and original_task.sub_tasks:
        def _fingerprint_from_obj(st):
            title = getattr(st, "title", None) or (st.get("title") if isinstance(st, dict) else "")
            desc = getattr(st, "description", None) or (st.get("description") if isinstance(st, dict) else "")
            days = getattr(st, "estimated_days", None) or (st.get("estimated_days") if isinstance(st, dict) else "")
            hours = getattr(st, "estimated_hours", None) or (st.get("estimated_hours") if isinstance(st, dict) else "")
            assignee = getattr(st, "assigned_to_username", None) or (st.get("assigned_to_username") if isinstance(st, dict) else "")
            return f"{str(title).strip().lower()}|{str(desc).strip().lower()}|{str(days)}|{str(hours)}|{str(assignee).strip().lower()}"

        orig_map: dict[str, list[int]] = {}

        # If the original TaskCreate has stored fingerprints, prefer them
        stored_temp_ids = getattr(original_task, "_stored_subtask_temporary_ids", None)
        stored_fps = getattr(original_task, "_stored_subtask_fingerprints", None)

        # Prefer client id mapping if present
        if stored_temp_ids and isinstance(stored_temp_ids, list) and len(stored_temp_ids) == len(original_task.sub_tasks):
            for idx, cid in enumerate(stored_temp_ids):
                if cid is not None:
                    orig_map.setdefault(f"client:{cid}", []).append(idx)

        # Fallback to fingerprint mapping
        if stored_fps and isinstance(stored_fps, list) and len(stored_fps) == len(original_task.sub_tasks):
            for idx, fp in enumerate(stored_fps):
                orig_map.setdefault(fp, []).append(idx)
        else:
            for idx, st in enumerate(original_task.sub_tasks):
                fp = _fingerprint_from_obj(st)
                orig_map.setdefault(fp, []).append(idx)

        subtask_changes = []
        # For each override subtask, find matching original
        for override_st in override_task.sub_tasks:
            # If override provides a temporary subtask id, try id mapping first
            temporary_id = getattr(override_st, "temporary_subtask_id", None) or (override_st.get("temporary_subtask_id") if isinstance(override_st, dict) else None)
            matched = False
            if temporary_id is not None and f"client:{temporary_id}" in orig_map and orig_map[f"client:{temporary_id}"]:
                orig_idx = orig_map[f"client:{temporary_id}"].pop(0)
                orig_st = original_task.sub_tasks[orig_idx]
                matched = True
            else:
                fp = _fingerprint_from_obj(override_st)
                if fp not in orig_map or not orig_map[fp]:
                    raise api_error(
                        status_code=400,
                        code="UNMATCHED_OVERRIDE_SUBTASK",
                        message="Override sub_task does not match any original sub_task by fingerprint",
                        details={"fingerprint": fp, "temporary_id": temporary_id},
                    )
                orig_idx = orig_map[fp].pop(0)
                orig_st = original_task.sub_tasks[orig_idx]
                matched = True

            # Per-subtask whitelist of allowed override fields
            provided_fields = getattr(override_st, "model_fields_set", set())
            allowed_fields = {"temporary_subtask_id", "weightage_priority", "subtask_priority"}
            extra = set(provided_fields) - allowed_fields
            if extra:
                raise api_error(
                    status_code=400,
                    code="INVALID_OVERRIDE_SUBTASK_FIELDS",
                    message="Override sub_task contains disallowed fields",
                    details={"sub_task_index": orig_idx, "invalid_fields": sorted(list(extra))},
                )

            # Track changes for audit logging
            st_changes = {}
            if getattr(override_st, "weightage_priority", None) != getattr(orig_st, "weightage_priority", None):
                st_changes["weightage_priority"] = {
                    "from": getattr(orig_st, "weightage_priority", None),
                    "to": getattr(override_st, "weightage_priority", None),
                }
            if getattr(override_st, "subtask_priority", None) != getattr(orig_st, "subtask_priority", None):
                st_changes["subtask_priority"] = {
                    "from": getattr(orig_st, "subtask_priority", None),
                    "to": getattr(override_st, "subtask_priority", None),
                }
            if st_changes:
                subtask_changes.append({"index": orig_idx, "changes": st_changes})

        if subtask_changes:
            changes["sub_tasks"] = subtask_changes

    return changes


async def _create_task_from_payload(
    db: Session,
    acm_db: AsyncSession,
    task: TaskCreate,
    *,
    creator_id,
    current_user: CurrentUser,
    is_admin: bool = False,
):
    new_task = Task(
        title=task.title,
        description=task.description,
        status=TaskStatus.in_progress.value,
        non_priority_flag=task.non_priority_flag,
        department_id=task.department_id,
        category_id=task.category_id,
        created_by=creator_id,
    )

    db.add(new_task)
    created_sub_tasks: list[SubTask] = []
    db.flush()

    if task.sub_tasks:
        payload_raws = [
            _validate_raw_weightage_priority(
                sub_task.weightage_priority,
                task.non_priority_flag,
                required=not task.non_priority_flag,
            )
            for sub_task in task.sub_tasks
        ]

        if not task.non_priority_flag:
            normalized_priorities = _normalize_weightage_priority_values(
                payload_raws
            )
        else:
            normalized_priorities = [0] * len(task.sub_tasks)

        for idx, (sub_task, normalized_priority) in enumerate(zip(task.sub_tasks, normalized_priorities)):
            print(
                "SUBTASK:",
                sub_task.title,
                "assigned_to=",
                sub_task.assigned_to,
                "assigned_to_username=",
                sub_task.assigned_to_username,
            )
            assigned_user_id = await resolve_assigned_user_id(
                acm_db=acm_db,
                assigned_to=sub_task.assigned_to,
                assigned_to_username=sub_task.assigned_to_username,
                current_user=current_user,
                is_admin=is_admin,
            )

            effective_non_priority_flag = task.non_priority_flag

            if not effective_non_priority_flag and (
                sub_task.weightage_priority is None or sub_task.subtask_priority is None
            ):
                raise api_error(
                    status_code=400,
                    code="MISSING_PRIORITY_SUBTASK_FIELDS",
                    message="Priority sub-task must include weightage_priority and subtask_priority",
                    details={"title": sub_task.title},
                )

            weightage_priority = normalized_priority
            subtask_priority = (
                SubTaskPriority.medium.value
                if effective_non_priority_flag
                else sub_task.subtask_priority.value
            )

            raw_weightage_priority = payload_raws[idx]

            new_sub_task = SubTask(
                title=sub_task.title,
                description=sub_task.description,
                status=sub_task.status.value,
                tag="in progress",
                non_priority_flag=task.non_priority_flag,
                raw_weightage_priority=raw_weightage_priority,
                weightage_priority=weightage_priority,
                subtask_priority=subtask_priority,
                estimated_days=sub_task.estimated_days,
                estimated_hours=sub_task.estimated_hours,
                start_date=sub_task.start_date,
                end_date=(
                    sub_task.start_date
                    + timedelta(days=sub_task.estimated_days, hours=sub_task.estimated_hours)
                    if sub_task.start_date
                    else None
                ),
                actual_days=sub_task.actual_days,
                actual_hours=sub_task.actual_hours,
                task_id=new_task.id,
                created_by=creator_id,
                assigned_to=assigned_user_id,
            )
            db.add(new_sub_task)
            db.flush()
            created_sub_tasks.append(new_sub_task)

    recalculate_task_estimated_time(db, new_task.id)
    sync_task_completion_status(db, new_task.id)

    return new_task, created_sub_tasks



def _apply_task_update(db: Session, task: Task, update_data: dict):
    if "status" in update_data and update_data["status"] is not None:
        if task.status == TaskStatus.complete.value and update_data["status"].value != TaskStatus.complete.value:
            raise api_error(
                status_code=400,
                code="TASK_ALREADY_COMPLETE",
                message="A completed task cannot be reopened",
            )
        update_data["status"] = update_data["status"].value

    # department_id and category_id reference OMS entities logically (no local FK).

    for key, value in update_data.items():
        setattr(task, key, value)

    if update_data.get("non_priority_flag") is True:
        db.query(SubTask).filter(SubTask.task_id == task.id).update(
            {
                SubTask.non_priority_flag: True,
                SubTask.raw_weightage_priority: 0,
                SubTask.weightage_priority: 0,
                SubTask.subtask_priority: SubTaskPriority.medium.value,
            },
            synchronize_session=False,
        )



def _serialize_block_request(req: TaskBlockRequest):
    return {
        "id": req.id,
        "task_id": req.task_id,
        "task_title": req.task.title if getattr(req, "task", None) else None,
        "requested_by": serialize_user_reference(req.requested_by),
        "request_type": getattr(req, "request_type", TaskBlockRequestType.block.value),
        "status": req.status,
        "reason": req.reason,
        "review_comment": req.review_comment,
        "reviewed_by": serialize_user_reference(req.reviewed_by),
        "created_at": req.created_at,
        "reviewed_at": req.reviewed_at,
    }


def _apply_task_block(db: Session, task: Task, actor: CurrentUser, reason: str | None) -> None:
    if task.status == TaskStatus.complete.value:
        raise api_error(
            status_code=409,
            code="TASK_ALREADY_COMPLETE",
            message="Cannot block a completed task",
        )
    if task.status == TaskStatus.blocked.value:
        raise api_error(
            status_code=409,
            code="TASK_ALREADY_BLOCKED",
            message="Task is already blocked",
        )
    task.previous_status = task.status
    task.status = TaskStatus.blocked.value
    task.blocked_at = datetime.utcnow()
    task.blocked_reason = reason
    task.blocked_by = actor.id
    log_audit_event(
        db=db,
        action="BLOCK",
        entity_type="task",
        entity_id=task.id,
        user_id=actor.id,
        message=f"Task blocked (paused): {reason or 'No reason provided'}",
    )


def _apply_task_unblock(db: Session, task: Task, actor: CurrentUser) -> None:
    if task.status != TaskStatus.blocked.value:
        raise api_error(
            status_code=409,
            code="TASK_NOT_BLOCKED",
            message="Task is not currently blocked",
        )
    now = datetime.utcnow()
    if task.blocked_at is not None:
        paused_delta = max(0, int((now - task.blocked_at).total_seconds()))
        task.total_blocked_seconds = int(task.total_blocked_seconds or 0) + paused_delta
    restored = task.previous_status or TaskStatus.not_complete.value
    if restored == TaskStatus.blocked.value:
        restored = TaskStatus.not_complete.value
    task.status = restored
    task.blocked_at = None
    task.blocked_reason = None
    task.blocked_by = None
    task.previous_status = None
    log_audit_event(
        db=db,
        action="UNBLOCK",
        entity_type="task",
        entity_id=task.id,
        user_id=actor.id,
        message=f"Task unblocked and restored to '{restored}'",
    )



def _create_block_or_unblock_request(
    db: Session,
    task_id: int,
    payload: TaskBlockRequestCreate,
    current_user: CurrentUser,
    request_type: TaskBlockRequestType,
    *,
    is_admin: bool = False,
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    if not is_admin and task.created_by != current_user.id:
        is_assignee = (
            db.query(SubTask)
            .filter(SubTask.task_id == task_id, SubTask.assigned_to == current_user.id)
            .first()
            is not None
        )
        if not is_assignee:
            raise api_error(
                status_code=403,
                code="INSUFFICIENT_PERMISSIONS",
                message=f"You do not have permission to request {request_type.value}ing this task",
            )

    if task.status == TaskStatus.complete.value:
        raise api_error(
            status_code=409,
            code="TASK_ALREADY_COMPLETE",
            message=f"Cannot {request_type.value} a completed task",
        )
    if request_type == TaskBlockRequestType.block and task.status == TaskStatus.blocked.value:
        raise api_error(status_code=409, code="TASK_ALREADY_BLOCKED", message="Task is already blocked")
    if request_type == TaskBlockRequestType.unblock and task.status != TaskStatus.blocked.value:
        raise api_error(status_code=409, code="TASK_NOT_BLOCKED", message="Task is not currently blocked")

    existing_pending = (
        db.query(TaskBlockRequest)
        .filter(
            TaskBlockRequest.task_id == task_id,
            TaskBlockRequest.request_type == request_type.value,
            TaskBlockRequest.status == TaskBlockRequestStatus.pending.value,
        )
        .first()
    )
    if existing_pending:
        raise api_error(
            status_code=409,
            code=f"{request_type.value.upper()}_REQUEST_ALREADY_PENDING",
            message=f"A pending {request_type.value} request already exists for this task",
        )

    block_req = TaskBlockRequest(
        task_id=task_id,
        requested_by=current_user.id,
        request_type=request_type.value,
        status=TaskBlockRequestStatus.pending.value,
        reason=payload.reason.strip(),
    )
    db.add(block_req)
    db.flush()
    log_audit_event(
        db=db,
        action=f"REQUEST_{request_type.value.upper()}",
        entity_type="task",
        entity_id=task.id,
        user_id=current_user.id,
        message=f"Requested to {request_type.value} task: {block_req.reason}",
    )
    db.commit()
    db.refresh(block_req)
    return _serialize_block_request(block_req)


