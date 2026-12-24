"""Role schemas."""
import uuid
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field


class RoleCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    email_domain: Optional[str] = Field(None, max_length=255)
    permissions: dict[str, bool] = Field(
        default_factory=dict,
        description=(
            "Optional initial permission map, set atomically with the role "
            "(requires sinas.roles.manage_permissions:all)."
        ),
    )


class RoleUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None
    email_domain: Optional[str] = Field(None, max_length=255)


class RoleResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: Optional[str]
    email_domain: Optional[str]
    # "system" for roles the platform owns (e.g. the built-in Deployers).
    managed_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    # Set when it was detached from a package: {install_name, package_name,
    # detached_at, detached_by, detached_by_email}.
    detached_from: Optional[dict[str, Any]] = None

    class Config:
        from_attributes = True


class UserRoleResponse(BaseModel):
    id: uuid.UUID
    role_id: uuid.UUID
    user_id: uuid.UUID
    user_email: str
    active: bool
    added_at: datetime
    # "idp:<provider>" when an identity provider's role mapping granted it
    # (its SSO logins keep it in sync); None when granted by hand or config.
    source: Optional[str] = None

    class Config:
        from_attributes = True


class UserRoleAdd(BaseModel):
    user_id: uuid.UUID


class RolePermissionResponse(BaseModel):
    id: uuid.UUID
    role_id: uuid.UUID
    permission_key: str
    permission_value: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class RolePermissionUpdate(BaseModel):
    permission_key: str
    permission_value: bool
