"""Agent schemas."""
import uuid
from datetime import datetime
from typing import Any, Optional, Union

from pydantic import BaseModel, Field, field_validator, model_serializer, model_validator


class EnabledSkillConfig(BaseModel):
    """Configuration for an enabled skill."""

    skill: str = Field(..., description="Skill identifier in format 'namespace/name'")
    preload: bool = Field(
        default=False, description="If true, inject into system prompt instead of exposing as tool"
    )


class EnabledMcpServerConfig(BaseModel):
    """Configuration for an enabled MCP server."""

    model_config = {"extra": "forbid"}

    server: str = Field(..., description="MCP server identifier in format 'namespace/name'")
    tools: list[str] = Field(
        default_factory=list,
        description="Glob patterns on the server's tool names; empty = every tool the server allows",
    )


class EnabledStoreConfig(BaseModel):
    """Configuration for an enabled store."""

    store: str = Field(..., description="Store identifier in format 'namespace/name'")
    access: str = Field(
        default="readonly", description="Access mode: 'readonly' or 'readwrite'", pattern=r"^(readonly|readwrite)$"
    )


class EnabledCollectionConfig(BaseModel):
    """Configuration for an enabled collection."""

    collection: str = Field(..., description="Collection identifier in format 'namespace/name'")
    access: str = Field(
        default="readonly", description="Access mode: 'readonly' or 'readwrite'", pattern=r"^(readonly|readwrite)$"
    )


class SystemToolConfig(BaseModel):
    """Configuration for a system tool that requires parameters."""

    name: str = Field(..., description="System tool name (e.g. 'databaseIntrospection')")
    connections: Optional[list[str]] = Field(
        None, description="Allowed database connection names (for databaseIntrospection)"
    )
    internet: Optional[bool] = Field(
        None,
        description=(
            "codeExecution only: false runs the agent's code in a sandbox without any "
            "network access. Left out (or the bare 'codeExecution' string): internet access."
        ),
    )

    # Extensible: add more optional config fields for future system tools here

    @model_validator(mode="after")
    def _internet_only_for_code_execution(self) -> "SystemToolConfig":
        if self.internet is not None and self.name != "codeExecution":
            raise ValueError(f"{self.name}: 'internet' only applies to codeExecution")
        return self

    @model_serializer(mode="wrap")
    def _leave_out_unset_internet(self, handler):
        # Unset, it says nothing: stored entries keep the shape they always had.
        data = handler(self)
        if isinstance(data, dict) and data.get("internet") is None:
            data.pop("internet", None)
        return data


class HookConfig(BaseModel):
    """Configuration for a single message hook."""

    function: str = Field(..., description="Function reference in format 'namespace/name'")
    async_: bool = Field(default=False, alias="async", description="If true, fire-and-forget")
    on_timeout: str = Field(
        default="passthrough", pattern=r"^(block|passthrough)$",
        description="Behavior on timeout: 'block' stops the pipeline, 'passthrough' continues"
    )

    model_config = {"populate_by_name": True}


class AgentHooks(BaseModel):
    """Message lifecycle hooks configuration."""

    on_user_message: list[HookConfig] = Field(default_factory=list)
    on_assistant_message: list[HookConfig] = Field(default_factory=list)


def _refuse_adaptable(data: Any) -> Any:
    """`adaptable` is the package author's say, never a REST field:
    refused rather than silently ignored."""
    if isinstance(data, dict) and "adaptable" in data:
        raise ValueError("adaptable is only for resources a package ships")
    return data


class AgentCreate(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def _no_adaptable(cls, data: Any) -> Any:
        return _refuse_adaptable(data)

    namespace: str = Field(
        default="default", min_length=1, max_length=255, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$"
    )
    name: str = Field(..., min_length=1, max_length=255, pattern=r"^[a-zA-Z][a-zA-Z0-9 _\-():]*$")
    description: Optional[str] = None
    llm_provider_id: Optional[uuid.UUID] = None  # NULL = use default provider
    model: Optional[str] = None  # NULL = use provider's default model
    # Whitelisted provider behavior overrides (e.g. {"prompt_caching": false});
    # absent key = inherit provider setting. See providers.factory.AGENT_OVERRIDABLE.
    provider_overrides: Optional[dict[str, Any]] = None

    @field_validator("provider_overrides")
    @classmethod
    def _check_provider_overrides(cls, v):
        from app.providers.factory import validate_provider_overrides

        errors = validate_provider_overrides(v)
        if errors:
            raise ValueError("; ".join(errors))
        return v

    temperature: Optional[float] = 0.7
    max_tokens: Optional[int] = None  # NULL = use provider's default
    system_prompt: Optional[str] = None
    input_schema: Optional[dict[str, Any]] = None
    output_schema: Optional[dict[str, Any]] = None
    initial_messages: Optional[list[dict[str, str]]] = None
    enabled_functions: Optional[list[str]] = None  # List of "namespace/name" strings

    enabled_agents: Optional[list[str]] = None  # List of agent names that can be called as tools
    enabled_skills: Optional[
        list[EnabledSkillConfig]
    ] = None  # List of skill configs with preload option
    function_parameters: Optional[
        dict[str, Any]
    ] = None  # {"namespace/name": {"param": "value or {{template}}"}}
    status_templates: Optional[
        dict[str, str]
    ] = None  # {"function:web/search": "Searching for {{query}}...", "agent:support/helper": "Asking support..."}

    enabled_queries: Optional[list[str]] = None  # List of "namespace/name" query references
    query_parameters: Optional[
        dict[str, Any]
    ] = None  # {"namespace/name": {"param": "value or {{template}}"}}

    enabled_stores: Optional[list[EnabledStoreConfig]] = None  # Store access configs
    enabled_collections: Optional[list[EnabledCollectionConfig]] = None  # Collection access configs
    enabled_components: Optional[list[str]] = None  # List of "namespace/name" component references
    enabled_connectors: Optional[list[dict[str, Any]]] = None  # [{"connector": "ns/name", "operations": [...], "parameters": {...}}]
    enabled_mcp_servers: Optional[list[EnabledMcpServerConfig]] = None  # MCP servers exposed as tool sources
    enabled_pipelines: Optional[list[str]] = None  # List of "namespace/name" pipeline references (asTool)
    hooks: Optional[AgentHooks] = None
    icon: Optional[str] = None  # "collection:ns/coll/file" or "url:https://..."
    is_default: Optional[bool] = False

    # Long-running workflow settings
    default_job_timeout: Optional[int] = Field(None, gt=0, description="Default job timeout in seconds for chats with this agent")
    default_keep_alive: Optional[bool] = Field(False, description="Default keep_alive for chats with this agent")
    retention_days: Optional[int] = Field(
        None,
        ge=0,
        le=36500,
        description=(
            "Chat retention override, in days since a chat's last activity: null = the "
            "deployment default (CHAT_RETENTION_DAYS), 0 = keep forever, at most 36500. Setting it takes "
            "sinas.retention.update:all."
        ),
    )
    system_tools: Optional[list[Union[str, SystemToolConfig]]] = Field(
        default=None,
        description=(
            "Opt-in Sinas platform tools. Simple string for tools with no config, "
            "or {name, ...config} for tools that need parameters. "
            "Supported: 'codeExecution' ({name: 'codeExecution', internet: false} runs "
            "the code without network access), 'packageManagement', 'artifacts', 'configIntrospection', "
            "'databaseIntrospection' (requires connections list), 'workbench' "
            "(per-chat persistent working tree)."
        ),
    )
    tool_approvals: Optional[dict[str, Any]] = Field(
        default=None,
        description=(
            "Tool approval rules: {'default': 'auto'|'ask', 'rules': "
            "[{'match': '<glob>', 'action': 'auto'|'ask'}]}. First matching "
            "rule wins; an explicit 'auto' overrides a function's "
            "requires_approval; unmatched tools fall back to "
            "requires_approval, then to 'default'."
        ),
    )

    @field_validator("tool_approvals", mode="before")
    @classmethod
    def _validate_tool_approvals(cls, v):
        from app.services.approval_rules import validate_tool_approvals

        return validate_tool_approvals(v)



class AgentUpdate(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def _no_adaptable(cls, data: Any) -> Any:
        return _refuse_adaptable(data)

    namespace: Optional[str] = Field(
        None, min_length=1, max_length=255, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$"
    )
    name: Optional[str] = Field(
        None, min_length=1, max_length=255, pattern=r"^[a-zA-Z][a-zA-Z0-9 _\-():]*$"
    )
    description: Optional[str] = None
    llm_provider_id: Optional[uuid.UUID] = None
    model: Optional[str] = None
    provider_overrides: Optional[dict[str, Any]] = None

    @field_validator("provider_overrides")
    @classmethod
    def _check_provider_overrides(cls, v):
        from app.providers.factory import validate_provider_overrides

        errors = validate_provider_overrides(v)
        if errors:
            raise ValueError("; ".join(errors))
        return v

    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    system_prompt: Optional[str] = None
    input_schema: Optional[dict[str, Any]] = None
    output_schema: Optional[dict[str, Any]] = None
    initial_messages: Optional[list[dict[str, str]]] = None
    enabled_functions: Optional[list[str]] = None  # List of "namespace/name" strings

    enabled_agents: Optional[list[str]] = None  # List of agent names that can be called as tools
    enabled_skills: Optional[
        list[EnabledSkillConfig]
    ] = None  # List of skill configs with preload option
    function_parameters: Optional[
        dict[str, Any]
    ] = None  # {"namespace/name": {"param": "value or {{template}}"}}
    status_templates: Optional[
        dict[str, str]
    ] = None  # {"function:web/search": "Searching for {{query}}...", "agent:support/helper": "Asking support..."}

    enabled_queries: Optional[list[str]] = None  # List of "namespace/name" query references
    query_parameters: Optional[
        dict[str, Any]
    ] = None  # {"namespace/name": {"param": "value or {{template}}"}}

    enabled_stores: Optional[list[EnabledStoreConfig]] = None  # Store access configs
    enabled_collections: Optional[list[EnabledCollectionConfig]] = None  # Collection access configs
    enabled_components: Optional[list[str]] = None  # List of "namespace/name" component references
    enabled_connectors: Optional[list[dict[str, Any]]] = None  # [{"connector": "ns/name", "operations": [...], "parameters": {...}}]
    enabled_mcp_servers: Optional[list[EnabledMcpServerConfig]] = None  # MCP servers exposed as tool sources
    enabled_pipelines: Optional[list[str]] = None  # List of "namespace/name" pipeline references (asTool)
    hooks: Optional[AgentHooks] = None
    icon: Optional[str] = None  # "collection:ns/coll/file" or "url:https://..."
    is_active: Optional[bool] = None
    is_default: Optional[bool] = None

    # Long-running workflow settings
    default_job_timeout: Optional[int] = Field(None, gt=0)
    default_keep_alive: Optional[bool] = None
    # Unlike the other fields, an explicit null here means "back to the
    # deployment default" (left out = unchanged). Changing it takes
    # sinas.retention.update:all.
    retention_days: Optional[int] = Field(None, ge=0, le=36500)
    system_tools: Optional[list[Union[str, SystemToolConfig]]] = None
    tool_approvals: Optional[dict[str, Any]] = None

    @field_validator("tool_approvals", mode="before")
    @classmethod
    def _validate_tool_approvals(cls, v):
        from app.services.approval_rules import validate_tool_approvals

        return validate_tool_approvals(v)



class AgentResponse(BaseModel):
    id: uuid.UUID
    user_id: Optional[uuid.UUID]
    namespace: str
    name: str
    description: Optional[str]
    llm_provider_id: Optional[uuid.UUID]
    model: Optional[str]
    provider_overrides: Optional[dict[str, Any]] = None
    temperature: float
    max_tokens: Optional[int]
    system_prompt: Optional[str]
    input_schema: dict[str, Any] = {}
    output_schema: dict[str, Any] = {}
    initial_messages: Optional[list[dict[str, str]]]
    enabled_functions: list[str] = []
    enabled_agents: list[str] = []
    enabled_skills: list[EnabledSkillConfig] = []
    function_parameters: dict[str, Any] = {}
    status_templates: dict[str, str] = {}
    enabled_queries: list[str] = []
    query_parameters: dict[str, Any] = {}
    enabled_stores: list[EnabledStoreConfig] = []
    enabled_collections: list[EnabledCollectionConfig] = []
    enabled_components: list[str] = []
    enabled_connectors: list[dict[str, Any]] = []
    enabled_mcp_servers: list[EnabledMcpServerConfig] = []
    enabled_pipelines: list[str] = []
    hooks: Optional[dict[str, Any]] = None
    icon: Optional[str] = None
    icon_url: Optional[str] = None
    is_active: bool
    is_default: bool
    default_job_timeout: Optional[int] = None
    default_keep_alive: bool = False
    retention_days: Optional[int] = None
    system_tools: list[Union[str, SystemToolConfig]] = []
    tool_approvals: Optional[dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime
    managed_by: Optional[str] = None
    # Set when it was detached from a package: {install_name, package_name,
    # detached_at, detached_by, detached_by_email}.
    detached_from: Optional[dict[str, Any]] = None

    @field_validator("enabled_skills", mode="before")
    @classmethod
    def convert_enabled_skills(cls, v):
        """Convert dicts from database to EnabledSkillConfig objects."""
        if not v:
            return []

        result = []
        for item in v:
            if isinstance(item, dict):
                result.append(EnabledSkillConfig(**item))
            elif isinstance(item, EnabledSkillConfig):
                result.append(item)
            else:
                # Fallback for unexpected types
                result.append(EnabledSkillConfig(skill=str(item), preload=False))
        return result

    @field_validator("enabled_stores", mode="before")
    @classmethod
    def convert_enabled_stores(cls, v):
        """Convert dicts from database to EnabledStoreConfig objects."""
        if not v:
            return []

        result = []
        for item in v:
            if isinstance(item, dict):
                result.append(EnabledStoreConfig(**item))
            elif isinstance(item, EnabledStoreConfig):
                result.append(item)
            else:
                result.append(EnabledStoreConfig(store=str(item), access="readonly"))
        return result

    @field_validator("enabled_collections", mode="before")
    @classmethod
    def convert_enabled_collections(cls, v):
        """Convert dicts/strings from database to EnabledCollectionConfig objects."""
        if not v:
            return []

        result = []
        for item in v:
            if isinstance(item, dict):
                result.append(EnabledCollectionConfig(**item))
            elif isinstance(item, EnabledCollectionConfig):
                result.append(item)
            else:
                # Backward compat: plain string = readonly
                result.append(EnabledCollectionConfig(collection=str(item), access="readonly"))
        return result

    @field_validator("system_tools", mode="before")
    @classmethod
    def convert_system_tools(cls, v):
        """Convert dicts from database to SystemToolConfig objects."""
        if not v:
            return []

        result = []
        for item in v:
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, dict):
                result.append(SystemToolConfig(**item))
            elif isinstance(item, SystemToolConfig):
                result.append(item)
        return result

    class Config:
        from_attributes = True
