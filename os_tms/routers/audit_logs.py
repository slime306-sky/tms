from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from os_tms.core.identity import serialize_user_reference
from os_tms.core.security import (
    CurrentUser,
    check_permission,
    get_acm_db,
    get_current_user,
    get_db,
    require_permission,
)
from os_tms.models.audit_log import AuditLog
from os_tms.schemas.audit_log import AuditLogListResponse

router = APIRouter(tags=["audit-logs"])


def _serialize_audit_log(log: AuditLog):
    return {
        "id": log.id,
        "action": log.action,
        "entity_type": log.entity_type,
        "entity_id": log.entity_id,
        "message": log.message,
        "details": log.details,
        "user_id": log.user_id,
        "user": serialize_user_reference(log.user_id),
        "created_at": log.created_at,
    }


@router.get("/audit-logs", response_model=AuditLogListResponse)
async def get_audit_logs(
    db: Session = Depends(get_db),
    acm_db: AsyncSession = Depends(get_acm_db),
    current_user: CurrentUser = Depends(
        require_permission(
            ["tms.audit_log.list", "tms.audit_log.list.all"],
            condition="ANY",
            current_user=get_current_user,
        )
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    action: str | None = Query(default=None),
    entity_type: str | None = Query(default=None),
    entity_id: int | None = Query(default=None),
    user_id: UUID | None = Query(default=None),
    search: str | None = Query(default=None),
    start_date: datetime | None = Query(default=None),
    end_date: datetime | None = Query(default=None),
):
    can_list_all = await check_permission(acm_db, current_user.id, "tms.audit_log.list.all")
    query = db.query(AuditLog)

    if not can_list_all:
        query = query.filter(AuditLog.user_id == current_user.id)
    elif user_id is not None:
        query = query.filter(AuditLog.user_id == user_id)

    if action:
        query = query.filter(AuditLog.action == action)

    if entity_type:
        query = query.filter(AuditLog.entity_type == entity_type)

    if entity_id is not None:
        query = query.filter(AuditLog.entity_id == entity_id)

    if start_date:
        query = query.filter(AuditLog.created_at >= start_date)

    if end_date:
        query = query.filter(AuditLog.created_at <= end_date)

    if search:
        search_pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(
                AuditLog.message.ilike(search_pattern),
                AuditLog.action.ilike(search_pattern),
                AuditLog.entity_type.ilike(search_pattern),
            )
        )

    total = query.count()
    items = (
        query.order_by(AuditLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "items": [_serialize_audit_log(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }
