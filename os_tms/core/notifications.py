import logging
from typing import Any
from uuid import UUID

from kathayati import notify
from sqlalchemy.orm import Session

from os_tms.core.identity import (
    get_auth_identity,
    get_user_notification_data,
    parse_uuid,
)
from os_tms.models.sub_task import SubTask
from os_tms.models.task import Task

logger = logging.getLogger(__name__)

CHANNEL = "resend"


def _send(
    db: Session,
    *,
    template: str,
    recipient_email: str,
    data: dict[str, Any],
) -> None:
    """Queue one email in the current SQLAlchemy transaction."""
    if not recipient_email:
        return

    notify(
        template=template,
        channel=CHANNEL,
        recipient=recipient_email,
        data=data,
        connection=db.connection(),
    )


def notify_user_id(
    db: Session,
    *,
    user_id: UUID | str | None,
    template: str,
    data: dict[str, Any],
) -> None:
    uid = parse_uuid(user_id)
    if uid is None:
        logger.warning("Notification %s skipped: missing recipient user_id", template)
        return

    identity = get_auth_identity(uid)
    if identity is None or not identity.email:
        logger.warning(
            "Notification %s skipped: Auth identity missing or has no email for %s",
            template,
            uid,
        )
        return

    _send(
        db,
        template=template,
        recipient_email=identity.email,
        data={
            **data,
            "recipient": {
                "id": str(identity.user_id),
                "username": identity.username,
                "email": identity.email,
            },
        },
    )


def notify_user_ids(
    db: Session,
    *,
    user_ids: list[UUID],
    template: str,
    data: dict[str, Any],
) -> None:
    for uid in dict.fromkeys(user_ids):
        try:
            notify_user_id(db, user_id=uid, template=template, data=data)
        except Exception:
            logger.exception("Failed to queue %s for user %s", template, uid)


def notify_subtask_assigned(
    db: Session,
    sub_task: SubTask,
    assigned_by_id: UUID,
) -> None:
    if sub_task.assigned_to is None:
        return

    task = db.query(Task).filter(Task.id == sub_task.task_id).first()
    if not task:
        logger.warning(
            "Subtask assignment notification skipped: task not found for subtask %s",
            sub_task.id,
        )
        return

    notify_user_id(
        db,
        user_id=sub_task.assigned_to,
        template="subtask-assigned",
        data={
            "assigned_by": get_user_notification_data(assigned_by_id),
            "task": {"id": task.id, "title": task.title},
            "subtask": {
                "id": sub_task.id,
                "title": sub_task.title,
                "description": sub_task.description or "",
            },
        },
    )


def notify_task_requested(
    db: Session,
    *,
    request_id: int,
    task_title: str,
    requested_by_id: UUID,
    approver_ids: list[UUID],
) -> None:
    notify_user_ids(
        db,
        user_ids=approver_ids,
        template="task-requested",
        data={
            "request": {"id": request_id, "title": task_title},
            "requested_by": get_user_notification_data(requested_by_id),
        },
    )


def notify_task_decision(
    db: Session,
    *,
    request_id: int,
    task_title: str,
    requested_by_id: UUID | None,
    approved: bool,
    reviewed_by_id: UUID,
    comment: str | None,
    task_id: int | None = None,
    subtasks: list[dict] | None = None,
) -> None:
    template = "task-request-approved" if approved else "task-request-rejected"
    notify_user_id(
        db,
        user_id=requested_by_id,
        template=template,
        data={
            "request": {"id": request_id},
            "task": {"id": task_id, "title": task_title},
            "approved": approved,
            "reviewed_by": get_user_notification_data(reviewed_by_id),
            "comment": comment or "No comment provided.",
            "subtasks": subtasks or [],
        },
    )


def notify_activity_logged(
    db: Session,
    *,
    activity_title: str,
    task: Task,
    subtask: SubTask,
    created_by_id: UUID,
    admin_ids: list[UUID],
) -> None:
    notify_user_ids(
        db,
        user_ids=admin_ids,
        template="activity-logged",
        data={
            "activity": {"title": activity_title},
            "task": {"id": task.id, "title": task.title},
            "subtask": {"id": subtask.id, "title": subtask.title},
            "created_by": get_user_notification_data(created_by_id),
        },
    )


def notify_task_assigned(
    db: Session,
    *,
    task: Task,
    assigned_to_id: UUID,
    assigned_by_id: UUID,
    subtasks: list[SubTask],
) -> None:
    notify_user_id(
        db,
        user_id=assigned_to_id,
        template="task-assigned",
        data={
            "task": {
                "id": task.id,
                "title": task.title,
                "description": task.description or "",
            },
            "assigned_by": get_user_notification_data(assigned_by_id),
            "subtasks": [
                {
                    "id": subtask.id,
                    "title": subtask.title,
                    "description": subtask.description or "",
                    "estimated_days": subtask.estimated_days or 0,
                    "estimated_hours": subtask.estimated_hours or 0,
                }
                for subtask in subtasks
            ],
        },
    )


def notify_subtask_completed(
    db: Session,
    *,
    task: Task,
    subtask: SubTask,
    completed_by_id: UUID,
    admin_ids: list[UUID],
) -> None:
    notify_user_ids(
        db,
        user_ids=admin_ids,
        template="subtask-completed",
        data={
            "task": {"id": task.id, "title": task.title},
            "subtask": {"id": subtask.id, "title": subtask.title},
            "completed_by": get_user_notification_data(completed_by_id),
        },
    )


def notify_task_completed(
    db: Session,
    *,
    task: Task,
    completed_by_id: UUID,
    admin_ids: list[UUID],
) -> None:
    recipients = list(admin_ids)
    if task.created_by is not None:
        recipients.append(task.created_by)
    notify_user_ids(
        db,
        user_ids=recipients,
        template="task-completed",
        data={
            "task": {"id": task.id, "title": task.title},
            "completed_by": get_user_notification_data(completed_by_id),
        },
    )
