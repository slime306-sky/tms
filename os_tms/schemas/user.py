from uuid import UUID

from pydantic import BaseModel


class UserReference(BaseModel):
    id: UUID
    name: str


class DepartmentReference(BaseModel):
    id: int
    name: str | None = None


class CategoryReference(BaseModel):
    id: int
    name: str | None = None
