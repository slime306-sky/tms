from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


def parse_uuid(value: UUID | str | None) -> UUID | None:
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (ValueError, TypeError):
        return None


def get_auth_identity(user_id: UUID | str | None):
    """Look up an Auth Identity by UUID using os_auth's sync database session."""
    uid = parse_uuid(user_id)
    if uid is None:
        return None
    try:
        from os_auth.core.database import SessionLocal as AuthSessionLocal
        from os_auth.services.auth_services import AuthService

        service = AuthService()
        db = AuthSessionLocal()
        try:
            return service.get_identity(db, uid)
        finally:
            db.close()
    except Exception:
        logger.exception("Failed to fetch Auth identity for %s", uid)
        return None


def get_auth_identity_by_username(username: str):
    """Look up an Auth Identity by username using os_auth's sync database session."""
    if not username:
        return None
    try:
        from os_auth.core.database import SessionLocal as AuthSessionLocal
        from os_auth.services.auth_services import AuthService

        service = AuthService()
        db = AuthSessionLocal()
        try:
            for identity in service.list_identities(db):
                if identity.username == username:
                    return identity
            return None
        finally:
            db.close()
    except Exception:
        logger.exception("Failed to fetch Auth identity by username %s", username)
        return None


def serialize_user_reference(
    user_id: UUID | str | None,
    *,
    identity=None,
    fallback_name: str = "Unknown",
) -> dict[str, str] | None:
    """Return a consistent {"id": "<uuid>", "name": "<username>"} reference."""
    uid = parse_uuid(user_id)
    if uid is None:
        return None
    resolved = identity if identity is not None else get_auth_identity(uid)
    name = resolved.username if resolved is not None else fallback_name
    return {"id": str(uid), "name": name}


def get_user_notification_data(user_id: UUID | str | None) -> dict[str, str]:
    """Return {"id", "username", "email"} for Kathayati email templates."""
    uid = parse_uuid(user_id)
    if uid is None:
        return {"id": "", "username": "Unknown", "email": ""}
    identity = get_auth_identity(uid)
    if identity is None:
        return {"id": str(uid), "username": "Unknown", "email": ""}
    return {
        "id": str(identity.user_id),
        "username": identity.username,
        "email": identity.email or "",
    }


async def get_user_ids_with_permission(
    acm_db: AsyncSession,
    permission_name: str,
) -> list[UUID]:
    """Return all active Auth UUIDs whose ACM role grants `permission_name`."""
    from os_acm.model import Permission, Role, RolePermission, Service, UserRole

    result = await acm_db.scalars(
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .join(RolePermission, RolePermission.role_id == Role.id)
        .join(Permission, Permission.id == RolePermission.permission_id)
        .join(Service, Service.id == Permission.service_id)
        .where(
            Permission.name == permission_name,
            Permission.is_active.is_(True),
            Role.is_active.is_(True),
            Service.is_active.is_(True),
        )
    )
    return list(dict.fromkeys(result.all()))


def serialize_department_reference(department_id: int | None) -> dict | None:
    if department_id is None:
        return None
    return {"id": department_id, "name": None}


def serialize_category_reference(category_id: int | None) -> dict | None:
    if category_id is None:
        return None
    return {"id": category_id, "name": None}


def has_oms_work_record_for_task(task_id: int | None) -> bool | None:
    """Check OMS work_records for at least one record linked to `task_id`.

    Returns True/False when OMS_DATABASE_URL is configured, or None if not configured.
    """
    import os
    from sqlalchemy import create_engine, text

    if task_id is None:
        return False
    oms_url = (os.getenv("OMS_DATABASE_URL") or "").strip()
    if not oms_url:
        return None
    if oms_url.startswith("postgres://"):
        oms_url = oms_url.replace("postgres://", "postgresql://", 1)
    elif oms_url.startswith("postgresql+asyncpg://"):
        oms_url = oms_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    try:
        engine = create_engine(oms_url, pool_pre_ping=True)
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT 1 FROM work_records WHERE tms_task_id = :task_id LIMIT 1"),
                    {"task_id": task_id},
                ).first()
                return row is not None
        finally:
            engine.dispose()
    except Exception:
        logger.exception("Failed to check OMS work_records for task_id=%s", task_id)
        return None
