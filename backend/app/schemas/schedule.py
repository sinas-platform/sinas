"""Schedule schemas."""
import uuid
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, validator


class ScheduledJobCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    schedule_type: Literal["function", "agent", "pipeline"] = "function"
    target_namespace: str = Field(
        # Agent and pipeline namespaces may contain "-"; see schemas/spec/schedule.py.
        default="default", min_length=1, max_length=255, pattern=r"^[a-zA-Z_][a-zA-Z0-9_-]*$"
    )
    target_name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    cron_expression: str = Field(..., min_length=1)
    timezone: str = "UTC"
    input_data: dict[str, Any] = Field(default_factory=dict)
    content: Optional[str] = None

    @validator("cron_expression")
    def validate_cron(cls, v):
        from croniter import croniter

        if not croniter.is_valid(v):
            raise ValueError("Invalid cron expression")
        return v

    @validator("content", always=True)
    def validate_content(cls, v, values):
        if values.get("schedule_type") == "agent" and not v:
            raise ValueError("content is required for agent schedules")
        return v


class ScheduledJobUpdate(BaseModel):
    name: Optional[str] = None
    schedule_type: Optional[Literal["function", "agent", "pipeline"]] = None
    target_namespace: Optional[str] = None
    target_name: Optional[str] = None
    description: Optional[str] = None
    cron_expression: Optional[str] = None
    timezone: Optional[str] = None
    input_data: Optional[dict[str, Any]] = None
    content: Optional[str] = None
    is_active: Optional[bool] = None
    # cron_expression is validated by ScheduleSpec when the patch is merged:
    # a form that resends a stored (legacy, invalid) cron unchanged must not
    # be refused for it.


class ScheduledJobResponse(BaseModel):
    id: uuid.UUID
    name: str
    schedule_type: str
    target_namespace: str
    target_name: str
    description: Optional[str]
    cron_expression: str
    timezone: str
    input_data: dict[str, Any]
    content: Optional[str]
    is_active: bool
    last_run: Optional[datetime]
    next_run: Optional[datetime]
    created_at: datetime
    managed_by: Optional[str] = None
    # Set when it was detached from a package: {install_name, package_name,
    # detached_at, detached_by, detached_by_email}.
    detached_from: Optional[dict[str, Any]] = None

    class Config:
        from_attributes = True
