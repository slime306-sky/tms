import enum
from datetime import datetime

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import relationship
from sqlalchemy.types import Uuid

from os_tms.core.database import Base


class TaskCreationRequestStatus(str, enum.Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"


class TaskCreationRequest(Base):
    __tablename__ = "task_creation_requests"

    id = Column(Integer, primary_key=True, index=True)
    requested_by = Column(Uuid, nullable=False, index=True)
    status = Column(String, default=TaskCreationRequestStatus.pending.value, nullable=False, index=True)
    requested_payload = Column(JSON, nullable=False)
    review_comment = Column(String, nullable=True)
    reviewed_by = Column(Uuid, nullable=True, index=True)
    approved_task_id = Column(Integer, ForeignKey("tasks.id"), nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    reviewed_at = Column(DateTime, nullable=True)

    approved_task = relationship("Task", foreign_keys=[approved_task_id])
