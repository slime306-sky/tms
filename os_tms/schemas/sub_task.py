from datetime import datetime, timedelta
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field

from os_tms.models.sub_task import SubTaskPriority, SubTaskStatus
from os_tms.schemas.user import UserReference


class SubTaskCreate(BaseModel):
    title: str
    description: str
    status: SubTaskStatus = SubTaskStatus.not_complete
    weightage_priority: Annotated[int, Field(ge=0, le=10)] | None = None
    subtask_priority: SubTaskPriority | None = None
    estimated_days: Annotated[int, Field(ge=0)] = 0
    estimated_hours: Annotated[int, Field(ge=0)] = 0
    start_date: datetime | None = None
    actual_days: Annotated[int, Field(ge=0)] = 0
    actual_hours: Annotated[int, Field(ge=0)] = 0
    task_id: int
    assigned_to: UUID | None = None
    assigned_to_username: str | None = None

    @property
    def end_date(self) -> datetime | None:
        if self.start_date is None:
            return None
        return self.start_date + timedelta(days=self.estimated_days, hours=self.estimated_hours)


class SubTaskUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    status: SubTaskStatus | None = None
    weightage_priority: Annotated[int, Field(ge=0, le=10)] | None = None
    subtask_priority: SubTaskPriority | None = None
    estimated_days: Annotated[int, Field(ge=0)] | None = None
    estimated_hours: Annotated[int, Field(ge=0)] | None = None
    start_date: datetime | None = None
    actual_days: Annotated[int, Field(ge=0)] | None = None
    actual_hours: Annotated[int, Field(ge=0)] | None = None
    task_id: int | None = None
    assigned_to: UUID | None = None
    assigned_to_username: str | None = None

    @property
    def end_date(self) -> datetime | None:
        if self.start_date is None:
            return None
        return self.start_date + timedelta(days=self.estimated_days, hours=self.estimated_hours)


class SubTaskResponse(BaseModel):
    id: int
    title: str
    description: str
    status: str
    tag: str | None = None
    is_overdue: bool = False
    raw_weightage_priority: Annotated[int | None, Field(ge=0, le=10)]
    weightage_priority: Annotated[int, Field(ge=0, le=100)]
    subtask_priority: str
    estimated_days: int
    estimated_hours: int
    start_date: datetime | None = None
    end_date: datetime | None = None
    actual_days: int
    actual_hours: int
    total_estimated_hours: float
    total_actual_hours: float
    elapsed_hours: float
    expected_completion_hours: float
    created_at: datetime
    completed_at: datetime | None = None
    task_id: int
    created_by: UserReference
    assigned_to: UserReference | None = None

    class Config:
        from_attributes = True


class SubTaskListResponse(BaseModel):
    items: list[SubTaskResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


class SubTaskUpdateRequestDecision(BaseModel):
    comment: str | None = None
    weightage_priority: Annotated[int, Field(ge=0, le=10)] | None = None
    subtask_priority: SubTaskPriority | None = None


class SubTaskUpdateRequestResponse(BaseModel):
    id: int
    sub_task_id: int
    sub_task_title: str | None = None
    task_title: str | None = None
    requested_by: UserReference
    status: str
    requested_changes: dict
    review_comment: str | None = None
    reviewed_by: UserReference | None = None
    created_at: datetime
    reviewed_at: datetime | None = None


class SubTaskUpdateRequestListResponse(BaseModel):
    items: list[SubTaskUpdateRequestResponse]
    total: int
    page: int
    page_size: int
    total_pages: int
