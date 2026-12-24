"""Template schemas."""
import uuid
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, EmailStr, Field


class TemplateCreate(BaseModel):
    namespace: str = Field(
        default="default", min_length=1, max_length=255, pattern=r"^[a-z][a-z0-9_-]*$"
    )
    name: str = Field(..., min_length=1, max_length=255, pattern=r"^[a-z][a-z0-9_-]*$")
    # Use snake_case or kebab-case for names (e.g., "otp-email", "sales_report_output")
    description: Optional[str] = None
    title: Optional[str] = None  # For emails (subject line), notifications (title), etc.
    html_content: str = Field(..., min_length=1)  # Jinja2 template
    text_content: Optional[str] = None  # Plain text fallback (for emails)
    variable_schema: Optional[dict[str, Any]] = None  # JSON schema for variables


class TemplateUpdate(BaseModel):
    namespace: Optional[str] = Field(
        None, min_length=1, max_length=255, pattern=r"^[a-z][a-z0-9_-]*$"
    )
    name: Optional[str] = Field(None, min_length=1, max_length=255, pattern=r"^[a-z][a-z0-9_-]*$")
    description: Optional[str] = None
    title: Optional[str] = None
    html_content: Optional[str] = Field(None, min_length=1)
    text_content: Optional[str] = None
    variable_schema: Optional[dict[str, Any]] = None
    is_active: Optional[bool] = None


class TemplateResponse(BaseModel):
    id: uuid.UUID
    namespace: str
    name: str
    description: Optional[str]
    title: Optional[str]
    html_content: str
    text_content: Optional[str]
    variable_schema: dict[str, Any]
    is_active: bool
    user_id: Optional[uuid.UUID]
    created_by: Optional[uuid.UUID]
    updated_by: Optional[uuid.UUID]
    created_at: datetime
    updated_at: datetime
    managed_by: Optional[str]
    config_name: Optional[str]
    config_checksum: Optional[str]
    # Set when it was detached from a package: {install_name, package_name,
    # detached_at, detached_by, detached_by_email}.
    detached_from: Optional[dict[str, Any]] = None

    model_config = {"from_attributes": True}


class TemplateRenderRequest(BaseModel):
    """Request to render a template with variables."""

    variables: dict[str, Any] = Field(default_factory=dict)


class TemplateEmailRequest(BaseModel):
    """Request to send email with template."""

    to: EmailStr
    from_alias: Optional[str] = None
    from_name: Optional[str] = None
    variables: dict[str, Any]


class TemplateRenderResponse(BaseModel):
    """Rendered template output."""

    title: Optional[str] = None
    html_content: str
    text_content: Optional[str] = None


class TemplateEmailResponse(BaseModel):
    """Response from email sending."""

    message: str
    to: str
