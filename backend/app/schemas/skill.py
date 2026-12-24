"""Skill schemas."""
import uuid
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field


class SkillCreate(BaseModel):
    namespace: str = Field(
        default="default", min_length=1, max_length=255, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$"
    )
    name: str = Field(..., min_length=1, max_length=255, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$")
    description: str = Field(
        ...,
        min_length=1,
        description="What this skill helps with (shown to LLM as tool description)",
    )
    content: str = Field(
        ..., min_length=1, description="Markdown instructions (retrieved when LLM calls the skill)"
    )


class SkillUpdate(BaseModel):
    namespace: Optional[str] = Field(
        None, min_length=1, max_length=255, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$"
    )
    name: Optional[str] = Field(
        None, min_length=1, max_length=255, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$"
    )
    description: Optional[str] = Field(None, min_length=1)
    content: Optional[str] = Field(None, min_length=1)
    is_active: Optional[bool] = None


class SkillResponse(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    namespace: str
    name: str
    description: str
    content: str
    is_active: bool
    created_at: datetime
    updated_at: Optional[datetime]
    managed_by: Optional[str] = None
    # Set when it was detached from a package: {install_name, package_name,
    # detached_at, detached_by, detached_by_email}.
    detached_from: Optional[dict[str, Any]] = None

    class Config:
        from_attributes = True
