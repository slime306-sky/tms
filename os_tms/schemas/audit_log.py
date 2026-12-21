from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from os_tms.schemas.user import UserReference


class AuditLogResponse(BaseModel):
    id: int
    action: str
    entity_type: str
    entity_id: int | None = None
    message: str
    details: dict | None = None
    user_id: UUID | None = None
    user: UserReference | None = None
    created_at: datetime

    class Config:
        from_attributes = True


class AuditLogListResponse(BaseModel):
    items: list[AuditLogResponse]
    total: int
    page: int
    page_size: int
    total_pages: int
