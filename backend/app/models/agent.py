import uuid
from typing import Any, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, created_at, detached_from_column, updated_at, uuid_pk
from .mixins import PermissionMixin


class Agent(Base, PermissionMixin):
    __tablename__ = "agents"
    __table_args__ = (
        UniqueConstraint("namespace", "name", name="uix_agent_namespace_name"),
        CheckConstraint(
            "retention_days IS NULL OR retention_days BETWEEN 0 AND 36500", name="ck_agents_retention_days_non_negative"
        ),
    )

    id: Mapped[uuid_pk]
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("users.id"), index=True
    )  # NULL = workspace-wide
    namespace: Mapped[str] = mapped_column(
        String(255), nullable=False, default="default", index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    description: Mapped[Optional[str]] = mapped_column(Text)

    # LLM Configuration
    llm_provider_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("llm_providers.id"), index=True
    )  # NULL = use default provider
    model: Mapped[Optional[str]] = mapped_column(String(100))  # NULL = use provider's default model
    # Per-agent overrides of provider BEHAVIOR settings (whitelisted keys
    # only — see app.providers.factory.AGENT_OVERRIDABLE). Absent key =
    # inherit the provider's setting. Connection/credential settings are
    # deliberately not overridable here.
    provider_overrides: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    temperature: Mapped[float] = mapped_column(Float, default=0.7)
    max_tokens: Mapped[Optional[int]] = mapped_column(Integer)  # NULL = use provider's default

    # System Prompt (supports Jinja2 templates)
    system_prompt: Mapped[Optional[str]] = mapped_column(Text)

    # Input/Output Schemas (like Functions)
    input_schema: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # JSON Schema defining what input variables are required/allowed
    # Example: {"type": "object", "properties": {"tag_definitions": {"type": "array"}}}

    output_schema: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # JSON Schema defining expected response structure
    # Empty dict {} means no schema enforcement

    # Few-shot learning: initial message history
    initial_messages: Mapped[Optional[list[dict[str, str]]]] = mapped_column(JSON)
    # Example: [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]

    # Tool access
    enabled_functions: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )  # List of "namespace/name" strings
    enabled_agents: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )  # List of agent names
    enabled_skills: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )  # List of {"skill": "namespace/name", "preload": bool}
    function_parameters: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default="{}"
    )  # {"namespace/name": {"param": "value or {{template}}"}}
    status_templates: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default="{}"
    )  # {"function:web/search": "Searching for {{query}}...", "agent:support/helper": "Asking support..."}

    # Query access
    enabled_queries: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )  # List of "namespace/name" query references
    query_parameters: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default="{}"
    )  # {"namespace/name": {"param": "value or {{template}}"}}

    # Store access
    enabled_stores: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )  # List of {"store": "namespace/name", "access": "readonly|readwrite"}

    # Collection access
    enabled_collections: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )  # List of {"collection": "namespace/name", "access": "readonly|readwrite"}

    # Component access
    enabled_components: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )  # List of "namespace/name" component references

    # Connector access
    enabled_connectors: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )  # [{"connector": "ns/name", "operations": [...], "parameters": {...}}]

    # MCP server access
    enabled_mcp_servers: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )  # [{"server": "ns/name", "tools": ["glob", ...]}]  (empty tools = every tool)

    # Pipeline access (pipelines with asTool exposed as tools)
    enabled_pipelines: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )  # List of "namespace/name" pipeline references (wildcards supported)

    # Message lifecycle hooks
    hooks: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    # {"on_user_message": [...], "on_assistant_message": [...]}

    # Icon reference ("collection:ns/coll/file" or "url:https://...")
    icon: Mapped[Optional[str]] = mapped_column(String(512))

    # Long-running workflow settings
    default_job_timeout: Mapped[Optional[int]] = mapped_column(Integer)
    default_keep_alive: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default="false")
    # Chat retention override, in days since a chat's last activity: NULL =
    # the deployment default (CHAT_RETENTION_DAYS), 0 = keep forever.
    retention_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Opt-in Sinas platform capabilities: ["codeExecution", {"name": "databaseIntrospection", "connections": [...]}]
    system_tools: Mapped[list] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )

    # Tool approval rules (permission modes): first-match glob rules over
    # tool names, e.g. {"default": "auto", "rules": [{"match": "write_*",
    # "action": "ask"}]}. An explicit "auto" rule overrides a function's
    # requires_approval; unmatched tools fall back to requires_approval,
    # then to "default". NULL = today's behavior (requires_approval only).
    tool_approvals: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[created_at]
    updated_at: Mapped[updated_at]
    # Config tracking
    managed_by: Mapped[Optional[str]] = mapped_column(Text)
    config_name: Mapped[Optional[str]] = mapped_column(Text)
    config_checksum: Mapped[Optional[str]] = mapped_column(Text)
    detached_from = detached_from_column()

    # Relationships
    user: Mapped[Optional["User"]] = relationship("User", back_populates="agents")
    llm_provider: Mapped[Optional["LLMProvider"]] = relationship("LLMProvider")
    chats: Mapped[list["Chat"]] = relationship("Chat", back_populates="agent")

    @classmethod
    async def get_by_name(
        cls, db: AsyncSession, namespace: str, name: str, user_id: Optional[uuid.UUID] = None
    ) -> Optional["Agent"]:
        """Get agent by namespace and name, optionally filtered by user_id for ownership."""
        query = select(cls).where(
            cls.namespace == namespace, cls.name == name, cls.is_active == True
        )
        if user_id is not None:
            query = query.where(cls.user_id == user_id)
        result = await db.execute(query)
        return result.scalar_one_or_none()
