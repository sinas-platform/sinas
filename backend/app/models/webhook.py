import enum
import uuid
from typing import Any, Optional

from sqlalchemy import JSON, Boolean, Enum, ForeignKey, String, Text, UniqueConstraint, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, created_at, detached_from_column, updated_at, uuid_pk


class HTTPMethod(str, enum.Enum):
    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    DELETE = "DELETE"
    PATCH = "PATCH"


class Webhook(Base):
    __tablename__ = "webhooks"
    __table_args__ = (UniqueConstraint("path", "http_method", name="uix_webhook_path_method"),)

    id: Mapped[uuid_pk]
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    path: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    # Target: "function" (default), "agent", or "pipeline"
    target_type: Mapped[str] = mapped_column(
        String(10), default="function", server_default="function", nullable=False
    )
    function_namespace: Mapped[str] = mapped_column(String(255), nullable=False, default="default")
    function_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # Agent target fields (target_type == "agent")
    agent_namespace: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    agent_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # Pipeline target fields (target_type == "pipeline")
    pipeline_namespace: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    pipeline_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    message_template: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    session_key_template: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    http_method: Mapped[HTTPMethod] = mapped_column(
        Enum(HTTPMethod), default=HTTPMethod.POST, nullable=False
    )
    description: Mapped[Optional[str]] = mapped_column(Text)
    default_values: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    requires_auth: Mapped[bool] = mapped_column(Boolean, default=True)
    response_mode: Mapped[str] = mapped_column(String(10), default="sync", server_default="sync", nullable=False)
    dedup: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[created_at]
    updated_at: Mapped[updated_at]
    # Config tracking
    managed_by: Mapped[Optional[str]] = mapped_column(Text)
    config_name: Mapped[Optional[str]] = mapped_column(Text)
    config_checksum: Mapped[Optional[str]] = mapped_column(Text)
    detached_from = detached_from_column()

    # Relationships
    user: Mapped["User"] = relationship("User")

    @classmethod
    async def get_by_path(
        cls,
        db: AsyncSession,
        path: str,
        user_id: Optional[uuid.UUID] = None,
        http_method: Optional[HTTPMethod] = None,
    ) -> Optional["Webhook"]:
        """Get webhook by path, optionally filtered by user_id and HTTP method."""
        query = select(cls).where(cls.path == path, cls.is_active == True)
        if user_id is not None:
            query = query.where(cls.user_id == user_id)
        if http_method:
            query = query.where(cls.http_method == http_method)
        result = await db.execute(query)
        return result.scalar_one_or_none()
