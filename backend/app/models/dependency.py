import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, detached_from_column, uuid_pk


class Dependency(Base):
    """
    Global packages approved by admins for use in functions.

    Packages are installed in containers based on function requirements.
    - Shared workers: Install all packages
    - User containers: Install only packages needed by accessible functions
    """

    __tablename__ = "dependencies"
    __table_args__ = (UniqueConstraint("package_name", name="uix_dependency_package_name"),)

    id: Mapped[uuid_pk]
    package_name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    version: Mapped[Optional[str]] = mapped_column(String(50))  # Locked version for reproducibility
    installed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    installed_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id"), nullable=True
    )  # Audit only

    # Config management (who declared it: a config file or a package)
    managed_by: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    config_name: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    config_checksum: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    detached_from = detached_from_column()

    # Relationship
    installed_by_user: Mapped[Optional["User"]] = relationship("User", foreign_keys=[installed_by])
