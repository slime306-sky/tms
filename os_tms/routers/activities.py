from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from os_tms.core.audit import log_audit_event
from os_tms.core.errors import api_error
from os_tms.core.identity import get_user_ids_with_permission, serialize_user_reference
from os_tms.core.notifications import notify_activity_logged
from os_tms.core.security import (
    CurrentUser,
    check_permission,
    get_acm_db,
    get_current_user,
    get_db,
    require_permission,
)
from os_tms.core.timeline import ensure_task_not_blocked
from os_tms.models.activity import Activity
from os_tms.models.sub_task import SubTask
from os_tms.models.sub_task_update_request import (
    SubTaskUpdateRequest,
    SubTaskUpdateRequestStatus,
    SubTaskUpdateRequestType,
)
from os_tms.models.task import Task
from os_tms.routers.sub_tasks import (
    ensure_user_can_manage_sub_task,
    ensure_user_can_manage_task,
)
from os_tms.schemas.activity import (
    ActivityCreate,
    ActivityListResponse,
    ActivityResponse,
    ActivityUpdate,
)

router = APIRouter(tags=["activities"])


def _has_pending_create_request(db: Session, sub_task_id: int) -> bool:
    request = (
        db.query(SubTaskUpdateRequest)
        .filter(SubTaskUpdateRequest.sub_task_id == sub_task_id)
        .filter(SubTaskUpdateRequest.request_type == SubTaskUpdateRequestType.create.value)
        .filter(SubTaskUpdateRequest.status == SubTaskUpdateRequestStatus.pending.value)
        .first()
    )
    return request is not None


def _has_rejected_create_request(db: Session, sub_task_id: int) -> bool:
    request = (
        db.query(SubTaskUpdateRequest)
        .filter(SubTaskUpdateRequest.sub_task_id == sub_task_id)
        .filter(SubTaskUpdateRequest.request_type == SubTaskUpdateRequestType.create.value)
        .filter(SubTaskUpdateRequest.status == SubTaskUpdateRequestStatus.rejected.value)
        .first()
    )
    return request is not None


def _serialize_activity(activity: Activity):
    return {
        "id": activity.id,
        "title": activity.title,
        "description": activity.description,
        "note": activity.note,
        "date": activity.date,
        "status": activity.status,
        "sub_task_id": activity.sub_task_id,
        "created_by": serialize_user_reference(activity.created_by),
    }


@router.post("/activities", response_model=ActivityResponse)
async def create_activity(
    activity: ActivityCreate,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.activity.create", current_user=get_current_user)
    ),
):
    sub_task = db.query(SubTask).filter(SubTask.id == activity.sub_task_id).first()
    if not sub_task:
        raise api_error(status_code=404, code="SUBTASK_NOT_FOUND", message="Sub task not found")

    task = db.query(Task).filter(Task.id == sub_task.task_id).first()
    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    is_admin = await check_permission(acm_db, current_user.id, "tms.task.manage.all")
    ensure_user_can_manage_sub_task(sub_task, current_user, task, is_admin=is_admin)
    ensure_task_not_blocked(task)

    if _has_pending_create_request(db, activity.sub_task_id):
        raise api_error(
            status_code=409,
            code="SUBTASK_PENDING_CREATE_APPROVAL",
            message="Cannot create activities for subtask while pending creation approval",
        )

    if _has_rejected_create_request(db, activity.sub_task_id):
        raise api_error(
            status_code=409,
            code="SUBTASK_REJECTED_CREATE_APPROVAL",
            message="Cannot create activities for subtask with rejected creation approval",
        )

    new_activity = Activity(
        title=activity.title,
        description=activity.description,
        note=activity.note,
        date=activity.date,
        sub_task_id=activity.sub_task_id,
        created_by=current_user.id,
    )
    db.add(new_activity)

    admin_ids = await get_user_ids_with_permission(acm_db, "tms.task.manage.all")
    notify_activity_logged(
        db,
        activity_title=new_activity.title,
        task=task,
        subtask=sub_task,
        created_by_id=current_user.id,
        admin_ids=admin_ids,
    )

    db.commit()
    db.refresh(new_activity)

    log_audit_event(
        db=db,
        action="CREATE",
        entity_type="activity",
        entity_id=new_activity.id,
        user_id=current_user.id,
        message="Activity created",
        details={
            "sub_task_id": new_activity.sub_task_id,
            "title": new_activity.title,
            "note": new_activity.note,
        },
    )
    db.commit()
    return _serialize_activity(new_activity)


@router.put("/activities/{activity_id}", response_model=ActivityResponse)
def update_activity(
    activity_id: int,
    activity_update: ActivityUpdate,
    db: Session = Depends(get_db),
    admin: CurrentUser = Depends(
        require_permission("tms.activity.update", current_user=get_current_user)
    ),
):
    activity = db.query(Activity).filter(Activity.id == activity_id).first()
    if not activity:
        raise api_error(status_code=404, code="ACTIVITY_NOT_FOUND", message="Activity not found")

    update_data = activity_update.model_dump(exclude_unset=True)

    if "status" in update_data and activity.status == "complete":
        raise api_error(
            status_code=400,
            code="ACTIVITY_ALREADY_COMPLETE",
            message="A completed activity cannot be reopened",
        )

    if "status" in update_data and update_data["status"] not in ["complete", "not complete"]:
        raise api_error(status_code=400, code="INVALID_ACTIVITY_STATUS", message="Invalid status")

    if "sub_task_id" in update_data:
        sub_task = db.query(SubTask).filter(SubTask.id == update_data["sub_task_id"]).first()
        if not sub_task:
            raise api_error(
                status_code=404, code="SUBTASK_NOT_FOUND", message="Sub task not found"
            )

    for key, value in update_data.items():
        setattr(activity, key, value)

    log_audit_event(
        db=db,
        action="UPDATE",
        entity_type="activity",
        entity_id=activity.id,
        user_id=admin.id,
        message="Activity updated",
        details={"updated_fields": list(update_data.keys())},
    )
    db.commit()
    db.refresh(activity)
    return _serialize_activity(activity)


@router.delete("/activities/{activity_id}")
def delete_activity(
    activity_id: int,
    db: Session = Depends(get_db),
    admin: CurrentUser = Depends(
        require_permission("tms.activity.delete", current_user=get_current_user)
    ),
):
    activity = db.query(Activity).filter(Activity.id == activity_id).first()
    if not activity:
        raise api_error(status_code=404, code="ACTIVITY_NOT_FOUND", message="Activity not found")

    log_audit_event(
        db=db,
        action="DELETE",
        entity_type="activity",
        entity_id=activity.id,
        user_id=admin.id,
        message="Activity deleted",
        details={"title": activity.title},
    )
    db.delete(activity)
    db.commit()
    return {"message": "Activity deleted successfully"}


@router.get("/tasks/{task_id}/activities", response_model=ActivityListResponse)
async def get_task_activities(
    task_id: int,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    user: CurrentUser = Depends(
        require_permission(
            ["tms.activity.list", "tms.activity.list.all"],
            condition="ANY",
            current_user=get_current_user,
        )
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    search: str | None = Query(default=None),
    status: str | None = Query(default=None),
    sub_task_id: int | None = Query(default=None),
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    is_admin = await check_permission(acm_db, user.id, "tms.activity.list.all")
    ensure_user_can_manage_task(task, user, is_admin=is_admin)

    query = (
        db.query(Activity)
        .join(SubTask, SubTask.id == Activity.sub_task_id)
        .filter(SubTask.task_id == task_id)
    )

    if sub_task_id is not None:
        query = query.filter(Activity.sub_task_id == sub_task_id)

    if status:
        query = query.filter(Activity.status == status)

    if search and search.strip():
        search_pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(
                Activity.title.ilike(search_pattern),
                Activity.description.ilike(search_pattern),
            )
        )

    total = query.count()
    items = (
        query.order_by(Activity.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "items": [_serialize_activity(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.get("/subtasks/{sub_task_id}/activities", response_model=ActivityListResponse)
async def get_sub_task_activities(
    sub_task_id: int,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission(
            ["tms.activity.list", "tms.activity.list.all"],
            condition="ANY",
            current_user=get_current_user,
        )
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    search: str | None = Query(default=None),
    status: str | None = Query(default=None),
):
    sub_task = db.query(SubTask).filter(SubTask.id == sub_task_id).first()
    if not sub_task:
        raise api_error(status_code=404, code="SUBTASK_NOT_FOUND", message="Sub task not found")

    task = db.query(Task).filter(Task.id == sub_task.task_id).first()
    if not task:
        raise api_error(status_code=404, code="TASK_NOT_FOUND", message="Task not found")

    is_admin = await check_permission(acm_db, current_user.id, "tms.activity.list.all")
    ensure_user_can_manage_sub_task(sub_task, current_user, task, is_admin=is_admin)
    ensure_task_not_blocked(task)

    query = db.query(Activity).filter(Activity.sub_task_id == sub_task_id)

    if status:
        query = query.filter(Activity.status == status)

    if search and search.strip():
        search_pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(
                Activity.title.ilike(search_pattern),
                Activity.description.ilike(search_pattern),
                Activity.note.ilike(search_pattern),
            )
        )

    total = query.count()
    items = (
        query.order_by(Activity.date.desc(), Activity.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "items": [_serialize_activity(activity) for activity in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.get("/activities", response_model=ActivityListResponse)
async def get_activities(
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission(
            ["tms.activity.list", "tms.activity.list.all"],
            condition="ANY",
            current_user=get_current_user,
        )
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    search: str | None = Query(default=None),
    status: str | None = Query(default=None),
):
    can_list_all = await check_permission(acm_db, current_user.id, "tms.activity.list.all")
    query = db.query(Activity)

    if not can_list_all:
        query = query.filter(Activity.created_by == current_user.id)

    if status:
        query = query.filter(Activity.status == status)

    if search and search.strip():
        search_pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(
                Activity.title.ilike(search_pattern),
                Activity.description.ilike(search_pattern),
                Activity.note.ilike(search_pattern),
            )
        )

    total = query.count()
    items = (
        query.order_by(Activity.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "items": [_serialize_activity(activity) for activity in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.get("/activity/{activity_id}", response_model=ActivityResponse)
async def get_activity_by_id(
    activity_id: int,
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission(
            ["tms.activity.read", "tms.activity.list.all"],
            condition="ANY",
            current_user=get_current_user,
        )
    ),
):
    can_list_all = await check_permission(acm_db, current_user.id, "tms.activity.list.all")
    query = db.query(Activity).filter(Activity.id == activity_id)

    if not can_list_all:
        query = query.filter(Activity.created_by == current_user.id)

    activity = query.first()
    if not activity:
        raise api_error(status_code=404, code="ACTIVITY_NOT_FOUND", message="Activity not found")

    return _serialize_activity(activity)
