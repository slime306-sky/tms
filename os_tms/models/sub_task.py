import enum
from datetime import datetime, timedelta

from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import relationship
from sqlalchemy.types import Uuid

from os_tms.core.database import Base


class SubTaskStatus(str, enum.Enum):
    complete = "complete"
    not_complete = "not complete"


class SubTaskPriority(str, enum.Enum):
    critical = "critical"
    high = "high"
    medium = "medium"
    low = "low"


class SubTaskTag(str, enum.Enum):
    early = "early"
    late = "late"
    in_progress = "in progress"
    overdue = "overdue"


class SubTask(Base):
    __tablename__ = "sub_tasks"
    __table_args__ = (
        CheckConstraint(
            "weightage_priority >= 0 AND weightage_priority <= 100",
            name="ck_subtask_weightage_range",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, nullable=False)
    description = Column(String)
    status = Column(String, default=SubTaskStatus.not_complete.value)
    tag = Column(String, default=SubTaskTag.in_progress.value)
    non_priority_flag = Column(Boolean, default=False, nullable=False)
    raw_weightage_priority = Column(Integer, default=0)
    weightage_priority = Column(Integer, default=0)
    subtask_priority = Column(String, default=SubTaskPriority.medium.value)
    estimated_days = Column(Integer, default=0)
    estimated_hours = Column(Integer, default=0)
    actual_days = Column(Integer, default=0)
    actual_hours = Column(Integer, default=0)
    start_date = Column(DateTime, nullable=True)
    end_date = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)

    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False)
    created_by = Column(Uuid, nullable=False, index=True)
    assigned_to = Column(Uuid, nullable=True, index=True)

    task = relationship("Task", backref="sub_tasks")

    def calculate_end_date(self):
        """Calculate end_date based on start_date, estimated_days, and estimated_hours."""
        if self.start_date is None:
            return None
        return self.start_date + timedelta(days=self.estimated_days, hours=self.estimated_hours)
