from sqlalchemy import Column, Date, ForeignKey, Integer, String
from sqlalchemy.orm import relationship
from sqlalchemy.types import Uuid

from os_tms.core.database import Base


class Activity(Base):
    __tablename__ = "activities"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, nullable=False)
    description = Column(String)
    note = Column(String)
    date = Column(Date)
    status = Column(String, default="not complete")

    sub_task_id = Column(Integer, ForeignKey("sub_tasks.id"))
    created_by = Column(Uuid, nullable=False, index=True)

    sub_task = relationship("SubTask", backref="activities")
