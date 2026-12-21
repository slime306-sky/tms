from fastapi import APIRouter

from . import crud, requests
from .helpers import (
    PRIORITY_TOTAL_TARGET,
    _normalize_weightage_priority_values,
    _validate_raw_weightage_priority,
    ensure_user_can_manage_sub_task,
    ensure_user_can_manage_task,
    recalculate_task_estimated_time,
    resolve_assigned_user_id,
    sync_task_completion_status,
    validate_task,
)

router = APIRouter(tags=["sub-tasks"])
router.include_router(crud.router)
router.include_router(requests.router)

__all__ = [
    "router",
    "PRIORITY_TOTAL_TARGET",
    "_normalize_weightage_priority_values",
    "_validate_raw_weightage_priority",
    "ensure_user_can_manage_sub_task",
    "ensure_user_can_manage_task",
    "recalculate_task_estimated_time",
    "resolve_assigned_user_id",
    "sync_task_completion_status",
    "validate_task",
]
