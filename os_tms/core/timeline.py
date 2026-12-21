from datetime import datetime, timedelta, timezone

from os_tms.core.errors import api_error
from os_tms.models.sub_task import SubTask, SubTaskStatus, SubTaskTag
from os_tms.models.task import Task, TaskStatus


def to_total_hours(days: int | None, hours: int | None) -> float:
    return float(((days or 0) * 24) + (hours or 0))


def _normalize_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None and value.tzinfo.utcoffset(value) is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def get_effective_reference_time(
    task: Task | None,
    reference_time: datetime | None = None,
) -> datetime:
    """Return effective UTC time for a task, frozen at blocked_at and excluding paused seconds."""
    now = _normalize_datetime(reference_time) or datetime.utcnow()
    if task is None:
        return now
    if task.status == TaskStatus.blocked.value and task.blocked_at is not None:
        now = _normalize_datetime(task.blocked_at) or now
    paused_seconds = max(0, int(getattr(task, "total_blocked_seconds", 0) or 0))
    if paused_seconds > 0:
        now = now - timedelta(seconds=paused_seconds)
    return now


def is_task_overdue(task: Task, reference_time: datetime | None = None) -> bool:
    """Return True when a task is past end_date and neither complete nor blocked/paused."""
    if task.status in {TaskStatus.complete.value, TaskStatus.blocked.value}:
        return False
    end_date = _normalize_datetime(task.end_date)
    if end_date is None:
        return False
    return get_effective_reference_time(task, reference_time) > end_date


def compute_task_tag(task: Task, reference_time: datetime | None = None) -> str:
    """Compute display tag for a task (overdue, blocked, complete, or current status)."""
    if task.status == TaskStatus.blocked.value:
        return "blocked"
    if task.status == TaskStatus.complete.value:
        return "complete"
    if is_task_overdue(task, reference_time):
        return "overdue"
    return task.status


def is_sub_task_overdue(
    sub_task: SubTask,
    parent_task: Task | None = None,
    reference_time: datetime | None = None,
) -> bool:
    """Return True when a sub-task is past its deadline and neither complete nor parent-blocked."""
    task_obj = parent_task if parent_task is not None else getattr(sub_task, "task", None)
    if sub_task.status == SubTaskStatus.complete.value:
        return False
    if task_obj is not None and task_obj.status == TaskStatus.blocked.value:
        return False
    end_date = _normalize_datetime(sub_task.end_date) or _normalize_datetime(
        sub_task.calculate_end_date()
    )
    if end_date is None:
        return False
    return get_effective_reference_time(task_obj, reference_time) > end_date


def compute_sub_task_tag(
    sub_task: SubTask,
    parent_task: Task | None = None,
    reference_time: datetime | None = None,
) -> str:
    """Return 'overdue' when past deadline, otherwise the stored SubTaskTag."""
    if is_sub_task_overdue(sub_task, parent_task, reference_time):
        return SubTaskTag.overdue.value
    return sub_task.tag or SubTaskTag.in_progress.value


def ensure_task_not_blocked(task: Task | None) -> None:
    """Raise 409 TASK_BLOCKED if the parent task is currently blocked/paused."""
    if task is not None and task.status == TaskStatus.blocked.value:
        raise api_error(
            status_code=409,
            code="TASK_BLOCKED",
            message="Task is currently blocked (paused). Unblock the task before making changes.",
        )


def calculate_elapsed_hours(sub_task: SubTask, reference_time: datetime | None = None) -> float:
    start_date = _normalize_datetime(sub_task.start_date)
    if start_date is None:
        return 0.0

    if sub_task.status == SubTaskStatus.complete.value and sub_task.completed_at:
        end = _normalize_datetime(sub_task.completed_at)
    else:
        end = get_effective_reference_time(getattr(sub_task, "task", None), reference_time)

    if end is None:
        return 0.0

    elapsed_seconds = (end - start_date).total_seconds()
    return round(max(0.0, elapsed_seconds / 3600), 2)


def calculate_expected_completion_hours(
    sub_task: SubTask,
    elapsed_hours: float | None = None,
    reference_time: datetime | None = None,
) -> float:
    # Keep this helper for compatibility while delegating to schedule-based progress.
    return calculate_sub_task_expected_progress_hours(sub_task, reference_time)


def calculate_sub_task_expected_progress_hours(
    sub_task: SubTask,
    reference_time: datetime | None = None,
) -> float:
    """Return schedule-based expected progress hours for a sub-task."""
    estimated_hours = to_total_hours(sub_task.estimated_days, sub_task.estimated_hours)
    if estimated_hours <= 0:
        return 0.0

    start_date = _normalize_datetime(sub_task.start_date)
    if start_date is None:
        return 0.0

    end_date = _normalize_datetime(sub_task.end_date)
    if end_date is None or end_date <= start_date:
        end_date = start_date + timedelta(hours=estimated_hours)

    if sub_task.status == SubTaskStatus.complete.value and sub_task.completed_at:
        now = _normalize_datetime(sub_task.completed_at)
    else:
        now = get_effective_reference_time(getattr(sub_task, "task", None), reference_time)

    if now <= start_date:
        return 0.0

    scheduled_seconds = (end_date - start_date).total_seconds()
    if scheduled_seconds <= 0:
        return round(estimated_hours if now > end_date else 0.0, 2)

    if now >= end_date:
        return round(estimated_hours, 2)

    elapsed_seconds = (now - start_date).total_seconds()
    progress_ratio = max(0.0, min(1.0, elapsed_seconds / scheduled_seconds))
    return round(estimated_hours * progress_ratio, 2)


def calculate_task_behind_hours_from_sub_tasks(
    sub_tasks: list[SubTask],
    reference_time: datetime | None = None,
) -> tuple[float, float, float]:
    """Return total estimated, actual, and behind-schedule hours for a task from subtasks."""
    total_estimated_hours = 0.0
    total_actual_hours = 0.0
    expected_progress_hours = 0.0

    for sub_task in sub_tasks:
        total_estimated_hours += to_total_hours(sub_task.estimated_days, sub_task.estimated_hours)
        total_actual_hours += to_total_hours(sub_task.actual_days, sub_task.actual_hours)
        expected_progress_hours += calculate_sub_task_expected_progress_hours(
            sub_task,
            reference_time,
        )

    behind_hours = max(expected_progress_hours - total_actual_hours, 0.0)
    return (
        round(total_estimated_hours, 2),
        round(total_actual_hours, 2),
        round(behind_hours, 2),
    )


def build_sub_task_timing_fields(sub_task: SubTask, reference_time: datetime | None = None) -> dict:
    elapsed_hours = calculate_elapsed_hours(sub_task, reference_time)
    expected_completion_hours = calculate_expected_completion_hours(
        sub_task,
        elapsed_hours,
        reference_time,
    )
    return {
        "total_estimated_hours": round(
            to_total_hours(sub_task.estimated_days, sub_task.estimated_hours), 2
        ),
        "total_actual_hours": round(
            to_total_hours(sub_task.actual_days, sub_task.actual_hours), 2
        ),
        "elapsed_hours": elapsed_hours,
        "expected_completion_hours": expected_completion_hours,
    }
