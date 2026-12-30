"""REST shapes for overlays.

Requests take the overlay spec (app/schemas/spec/overlay.py), in snake_case
or the config's camelCase. Responses give the stored overlay with its status
computed now."""
import uuid
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel


class OverlayTargetResponse(BaseModel):
    kind: str
    package: str
    package_name: str
    key: str


class OverlayStatusResponse(BaseModel):
    status: str  # applied | redundant | conflict | broken | dormant | suspended
    status_reason: Optional[str] = None
    checked_at: datetime


class OverlayResponse(BaseModel):
    id: uuid.UUID
    target: OverlayTargetResponse
    description: Optional[str]
    # By canonical field name: {"enabled_functions": {"add": [...], "remove": [...]}, ...}
    operations: dict[str, Any]
    status: str
    status_reason: Optional[str] = None
    checked_at: datetime
    managed_by: Optional[str]
    config_name: Optional[str]
    created_at: datetime
    updated_at: Optional[datetime]

    @classmethod
    def of(cls, row, status) -> "OverlayResponse":
        return cls(
            id=row.id,
            target=OverlayTargetResponse(
                kind=row.target_kind, package=row.target_package,
                package_name=row.target_package_name, key=row.target_key,
            ),
            description=row.description,
            operations=dict(row.operations or {}),
            status=status.status,
            status_reason=status.reason,
            checked_at=status.checked_at,
            managed_by=row.managed_by,
            config_name=row.config_name,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
