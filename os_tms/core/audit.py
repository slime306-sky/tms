from uuid import UUID

from sqlalchemy.orm import Session

from os_tms.models.audit_log import AuditLog


def log_audit_event(
    db: Session,
    action: str,
    entity_type: str,
    message: str,
    user_id: UUID | str | None = None,
    entity_id: int | None = None,
    details: dict | None = None,
):
    parsed_user_id = UUID(str(user_id)) if user_id is not None and not isinstance(user_id, UUID) else user_id
    audit_log = AuditLog(
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        message=message,
        details=details,
        user_id=parsed_user_id,
    )
    db.add(audit_log)
