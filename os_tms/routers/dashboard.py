from datetime import datetime

from fastapi import APIRouter, Depends
from sqlalchemy import or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, selectinload

from os_tms.core.identity import serialize_user_reference
from os_tms.core.security import (
    CurrentUser,
    check_permission,
    get_acm_db,
    get_current_user,
    get_db,
    require_permission,
)
from os_tms.core.timeline import (
    calculate_elapsed_hours,
    calculate_expected_completion_hours,
    to_total_hours,
)
from os_tms.models.sub_task import SubTask, SubTaskStatus
from os_tms.models.task import Task, TaskStatus
from os_tms.schemas.dashboard import AdminTaskSummaryResponse, DashboardResponse

router = APIRouter(tags=["dashboard"])


def _serialize_recent_task(task: Task):
    return {
        "id": task.id,
        "title": task.title,
        "status": task.status,
        "created_by": serialize_user_reference(task.created_by),
    }


@router.get("/dashboard", response_model=DashboardResponse)
async def get_dashboard(
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission("tms.dashboard.read", current_user=get_current_user)
    ),
):
    can_view_all = await check_permission(acm_db, current_user.id, "tms.task.list.all")
    query = db.query(Task)
    if not can_view_all:
        query = query.filter(
            or_(
                Task.created_by == current_user.id,
                Task.id.in_(
                    db.query(SubTask.task_id).filter(SubTask.assigned_to == current_user.id)
                ),
            )
        )

    total_tasks = query.count()
    completed_tasks = query.filter(Task.status == TaskStatus.complete.value).count()
    in_progress_tasks = query.filter(Task.status == TaskStatus.in_progress.value).count()
    pending_tasks = query.filter(Task.status == TaskStatus.not_complete.value).count()
    now = datetime.utcnow()
    overdue_tasks = (
        query.filter(Task.end_date.is_not(None))
        .filter(Task.end_date < now)
        .filter(Task.status != TaskStatus.complete.value)
        .count()
    )

    recent_tasks = query.order_by(Task.id.desc()).limit(3).all()

    return {
        "total_tasks": total_tasks,
        "completed_tasks": completed_tasks,
        "in_progress_tasks": in_progress_tasks,
        "pending_tasks": pending_tasks,
        "overdue": overdue_tasks,
        "recent_tasks": [_serialize_recent_task(task) for task in recent_tasks],
    }


@router.get("/timeline", response_model=AdminTaskSummaryResponse)
def get_admin_task_summary(
    db: Session = Depends(get_db),
    _current_user: CurrentUser = Depends(
        require_permission("tms.task.list.all", current_user=get_current_user)
    ),
):
    tasks = (
        db.query(Task)
        .options(selectinload(Task.sub_tasks))
        .order_by(Task.id.desc())
        .all()
    )

    items = []
    for task in tasks:
        assignee_id = next(
            (sub_task.assigned_to for sub_task in task.sub_tasks if sub_task.assigned_to),
            None,
        )
        total_estimated_hours = 0.0
        total_actual_hours = 0.0
        total_elapsed_hours = 0.0
        total_expected_completion_hours = 0.0
        completed_sub_task_count = 0

        for sub_task in task.sub_tasks:
            total_estimated_hours += to_total_hours(
                sub_task.estimated_days, sub_task.estimated_hours
            )
            total_actual_hours += to_total_hours(sub_task.actual_days, sub_task.actual_hours)
            elapsed_hours = calculate_elapsed_hours(sub_task)
            total_elapsed_hours += elapsed_hours
            total_expected_completion_hours += calculate_expected_completion_hours(
                sub_task, elapsed_hours
            )
            if sub_task.status == SubTaskStatus.complete.value:
                completed_sub_task_count += 1

        items.append(
            {
                "id": task.id,
                "title": task.title,
                "start_date": task.start_date,
                "end_date": task.end_date,
                "assignee": serialize_user_reference(assignee_id),
                "sub_task_count": len(task.sub_tasks),
                "completed_sub_task_count": completed_sub_task_count,
                "total_estimated_hours": round(total_estimated_hours, 2),
                "total_actual_hours": round(total_actual_hours, 2),
                "total_elapsed_hours": round(total_elapsed_hours, 2),
                "total_expected_completion_hours": round(total_expected_completion_hours, 2),
            }
        )

    return {"items": items}
