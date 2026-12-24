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


class OverlayTargetInfoResponse(BaseModel):
    """What adapting a package's resource starts from (the console's Adapt
    and Layers): the package's values and the effective ones for the
    adaptable fields, which fields the package locks, and the overlay if
    there is one."""

    target: OverlayTargetResponse
    # The install's version, or None when the package isn't installed.
    package_version: Optional[str] = None
    # The package's values for the adaptable fields (canonical names), as it
    # declares them (variables substituted). None: it doesn't ship the target
    # (or isn't installed).
    base: Optional[dict[str, Any]] = None
    # The same fields as the resource has them now (overlay included). None:
    # no such resource.
    effective: Optional[dict[str, Any]] = None
    # Whether the resource is the package's (else an overlay is dormant).
    owned_by_package: bool = False
    # Every adaptable field (config names), and those the package locks.
    adaptable: list[str]
    locked: list[str]
    overlay_id: Optional[uuid.UUID] = None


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
