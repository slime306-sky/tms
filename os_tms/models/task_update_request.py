import enum
from datetime import datetime

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import relationship
from sqlalchemy.types import Uuid

from os_tms.core.database import Base


class TaskUpdateRequestStatus(str, enum.Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"


class TaskUpdateRequest(Base):
    __tablename__ = "task_update_requests"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False, index=True)
    requested_by = Column(Uuid, nullable=False, index=True)
    status = Column(String, default=TaskUpdateRequestStatus.pending.value, nullable=False, index=True)
    requested_changes = Column(JSON, nullable=False)
    review_comment = Column(String, nullable=True)
    reviewed_by = Column(Uuid, nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    reviewed_at = Column(DateTime, nullable=True)

    task = relationship("Task")
