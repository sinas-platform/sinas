"""Overlays: an org's adaptation of a resource a package installed.
The org's change lives here, in its own row, as operations over
the package's version (add/remove on reference lists, append to the
prompt, set a model, stricter approvals); the effective resource is
materialized on the package's row, which stays the package's.

An overlay is never part of a package, so an upgrade never writes it. Its
target is bound to the package: the install name and the declared package
name. It applies only while the target row belongs to that install of that
package; otherwise it is dormant. At most one overlay per target.
"""
import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import JSON, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, created_at, updated_at, uuid_pk


class Overlay(Base):
    __tablename__ = "overlays"
    __table_args__ = (
        UniqueConstraint(
            "target_kind", "target_package", "target_key", name="uq_overlay_target"
        ),
    )

    id: Mapped[uuid_pk]
    # The target: a resource kind ("agents"), the install name of the package
    # that ships it, and its key ("namespace/name").
    target_kind: Mapped[str] = mapped_column(String(50), nullable=False)
    target_package: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    target_key: Mapped[str] = mapped_column(String(512), nullable=False)
    # The declared package name (package.name) the install must have: another
    # package installed under the same name never inherits the overlay.
    target_package_name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    # The operations, by canonical field name: {"enabled_functions": {"add":
    # [...], "remove": [...]}, "system_prompt": {"append": "..."}, ...}.
    operations: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    # Statuses are computed when an overlay is read; these keep the last
    # recorded one (a write, a package check) and "suspended", which only an
    # operator's decision sets.
    status: Mapped[Optional[str]] = mapped_column(String(20))
    status_reason: Mapped[Optional[str]] = mapped_column(Text)
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id"))

    managed_by: Mapped[Optional[str]] = mapped_column(Text)
    config_name: Mapped[Optional[str]] = mapped_column(Text)
    config_checksum: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[created_at]
    updated_at: Mapped[updated_at]

    @property
    def key(self) -> str:
        return overlay_key(self.target_kind, self.target_package, self.target_key)


def overlay_key(kind: str, package: str, key: str) -> str:
    """An overlay's key in change history and config: one per target."""
    return f"{kind}:{package}:{key}"
