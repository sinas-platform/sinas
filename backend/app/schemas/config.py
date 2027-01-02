"""
Pydantic schemas for declarative configuration
"""
from typing import Any, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator, validator

from app.schemas.spec.overlay import OverlaySpec


class ConfigModel(BaseModel):
    """Base of every model a SinasConfig / SinasPackage document is parsed
    into. An unknown key is an error, not silently dropped: a misspelt field
    (`output_schema:` for `outputSchema:`, `toolDney:` for `toolDeny:`) used
    to parse and then apply without it. ConfigParser reports it per resource,
    naming the key and, where it can tell, the field that was meant.
    """

    model_config = ConfigDict(extra="forbid")


class ConfigMetadata(ConfigModel):
    """Configuration metadata"""

    name: str
    description: Optional[str] = None
    labels: Optional[dict[str, str]] = Field(default_factory=dict)


class RolePermissionConfig(ConfigModel):
    """Role permission configuration"""

    key: str
    value: bool


class RoleConfig(ConfigModel):
    """Role configuration"""

    name: str
    description: Optional[str] = None
    emailDomain: Optional[str] = None
    permissions: list[RolePermissionConfig] = Field(default_factory=list)


class UserPermissionConfig(ConfigModel):
    """User permission configuration"""

    key: str
    value: bool


class UserIdentityConfig(ConfigModel):
    """External identity linked to a user"""

    provider: str
    subject: str
    metadata: Optional[dict[str, Any]] = None


class UserConfig(ConfigModel):
    """User configuration"""

    email: str
    isActive: bool = True
    # Left out: the user's memberships are not managed by this config. A
    # list (even empty) is the full set of roles the user holds.
    roles: Optional[list[str]] = None
    permissions: list[UserPermissionConfig] = Field(default_factory=list)
    customFields: Optional[dict[str, Any]] = None
    identities: list[UserIdentityConfig] = Field(default_factory=list)

    @field_validator("email")
    @classmethod
    def _normalized(cls, value: str) -> str:
        # As the API and login store and look them up: "Ann@X.com " used to
        # miss the existing ann@x.com and create a second user.
        from app.core.auth import normalize_email

        return normalize_email(value)


class LLMProviderConfig(ConfigModel):
    """LLM provider configuration"""

    @field_validator("apiKey")
    @classmethod
    def _blank_key_is_unset(cls, value: Optional[str]) -> Optional[str]:
        # An empty apiKey keeps the stored key, as it always did.
        return value or None

    name: str
    type: str  # openai, azure, ollama, anthropic, etc.
    apiKey: Optional[str] = None
    # The key from this environment variable of the backend process, read
    # when the startup apply (CONFIG_FILE + AUTO_APPLY_CONFIG) runs; every
    # other apply refuses it. Same rules as a secret's valueFromEnv
    # (app/core/secret_env.py).
    apiKeyFromEnv: Optional[str] = None
    endpoint: Optional[str] = None
    models: list[str] = Field(default_factory=list)
    defaultModel: Optional[str] = None
    # Unset: a new provider is not the default and is active; an existing one
    # keeps what it has (made default, or deleted, in the console).
    isDefault: Optional[bool] = None
    # Passthrough for provider-specific config (merged into the DB `config`
    # column, not overwritten). For Azure: api_version, azure_deployment,
    # max_tokens_param, drop_params. For every type: extra_params, headers,
    # budget_errors, propagate_context, run_credential (checked by
    # LLMProviderSpec).
    config: dict[str, Any] = Field(default_factory=dict)
    isActive: Optional[bool] = None
    # Pricing (docs/design/usage-cost.md): {model: LiteLLM per-token fields},
    # {model as called: ratecard model}, a multiplier on deployment
    # ratecard prices, and the LiteLLM provider family to price models as.
    pricing: Optional[dict[str, dict[str, Any]]] = None
    modelAliases: Optional[dict[str, str]] = None
    discount: Optional[float] = None
    pricingProvider: Optional[str] = None

    @model_validator(mode="after")
    def _one_key_source(self) -> "LLMProviderConfig":
        if self.apiKeyFromEnv is not None:
            if self.apiKey is not None:
                raise ValueError("set either apiKey or apiKeyFromEnv, not both")
            from app.core.secret_env import check_env_name

            check_env_name(self.apiKeyFromEnv, "apiKeyFromEnv")
        return self


class DatabaseAnnotationConfig(ConfigModel):
    """Table/column annotation for semantic layer"""

    schemaName: str = "public"
    tableName: str
    columnName: Optional[str] = None
    displayName: Optional[str] = None
    description: Optional[str] = None


class DatabaseConnectionConfig(ConfigModel):
    """Database connection configuration"""

    name: str
    connectionType: str  # postgresql (checked per resource by DatabaseConnectionSpec)
    host: str
    port: int
    database: str
    username: str
    password: Optional[str] = None  # Stored encrypted; no env interpolation
    sslMode: Optional[str] = None
    config: dict[str, Any] = Field(default_factory=dict)
    # Unset: a new connection is active and writable; an existing one keeps
    # what it has (switched off, or made read-only, in the console).
    readOnly: Optional[bool] = None
    isActive: Optional[bool] = None
    annotations: list[DatabaseAnnotationConfig] = Field(default_factory=list)

    @field_validator("password")
    @classmethod
    def _blank_password_is_unset(cls, value: Optional[str]) -> Optional[str]:
        # An empty password keeps the stored one, as it always did.
        return value or None


class QueryConfig(ConfigModel):
    """Query configuration"""

    namespace: str = "default"
    name: str
    description: Optional[str] = None
    connectionName: str  # Ref to DatabaseConnection by name
    operation: str  # "read" or "write"
    sql: str
    inputSchema: Optional[dict[str, Any]] = None
    outputSchema: Optional[dict[str, Any]] = None
    timeoutMs: int = 5000
    maxRows: int = 1000
    # Unset: a new query is active, an existing one keeps its state.
    isActive: Optional[bool] = None


class FunctionConfig(ConfigModel):
    """Function configuration"""

    namespace: str = "default"
    name: str
    description: Optional[str] = None
    code: str
    inputSchema: Optional[dict[str, Any]] = None
    outputSchema: Optional[dict[str, Any]] = None
    icon: Optional[str] = None
    timeout: Optional[int] = None
    # Queued runs: retries of the function's own failures (0 = never).
    maxRetries: Optional[int] = None
    # Unset: a new function gets the default, an existing one keeps its value.
    sharedPool: Optional[bool] = None
    requiresApproval: Optional[bool] = None
    isActive: Optional[bool] = None


class SkillConfig(ConfigModel):
    """Skill configuration"""

    namespace: str = "default"
    name: str
    description: str  # What this skill helps with (shown to LLM)
    content: str  # Markdown instructions (retrieved on demand)
    # Unset: a new skill is active, an existing one keeps its state.
    isActive: Optional[bool] = None


class EnabledStoreConfigYaml(ConfigModel):
    """Configuration for an enabled store in agent/component config"""

    store: str = Field(..., description="Store identifier in format 'namespace/name'")
    access: str = Field(default="readonly", description="Access mode: 'readonly' or 'readwrite'")


class EnabledCollectionConfigYaml(ConfigModel):
    """Configuration for an enabled collection in agent/component config"""

    collection: str = Field(..., description="Collection identifier in format 'namespace/name'")
    access: str = Field(default="readonly", description="Access mode: 'readonly' or 'readwrite'")


class ComponentConfig(ConfigModel):
    """Component configuration"""

    namespace: str = "default"
    name: str
    title: Optional[str] = None
    description: Optional[str] = None
    sourceCode: str
    inputSchema: Optional[dict[str, Any]] = None
    enabledAgents: list[str] = Field(default_factory=list)
    enabledFunctions: list[str] = Field(default_factory=list)
    enabledQueries: list[str] = Field(default_factory=list)
    enabledComponents: list[str] = Field(default_factory=list)
    enabledStores: list[Union[str, EnabledStoreConfigYaml]] = Field(default_factory=list)
    visibility: str = "private"
    # Unset: a new component is active, an existing one keeps its state.
    isActive: Optional[bool] = None


class EnabledSkillConfigYaml(ConfigModel):
    """Configuration for an enabled skill in agent config"""

    skill: str = Field(..., description="Skill identifier in format 'namespace/name'")
    preload: bool = Field(
        default=False, description="If true, inject into system prompt instead of exposing as tool"
    )


class EnabledMcpServerConfigYaml(ConfigModel):
    """Configuration for an enabled MCP server in agent config"""

    server: str = Field(..., description="MCP server identifier in format 'namespace/name'")
    tools: list[str] = Field(
        default_factory=list,
        description="Glob patterns on the server's tool names; empty = every tool the server allows",
    )


class AgentConfig(ConfigModel):
    """Agent configuration"""

    namespace: str = "default"
    name: str
    description: Optional[str] = None
    llmProviderName: Optional[str] = None  # NULL = use default provider
    model: Optional[str] = None  # NULL = use provider's default model
    # Whitelisted provider behavior overrides, e.g. {"prompt_caching": false}
    providerOverrides: Optional[dict[str, Any]] = None
    temperature: float = 0.7
    maxTokens: Optional[int] = None
    systemPrompt: Optional[str] = None
    enabledFunctions: list[str] = Field(default_factory=list)  # List of "namespace/name" strings
    functionParameters: dict[str, Any] = Field(
        default_factory=dict
    )  # {"namespace/name": {"param": "value or {{template}}"}}
    statusTemplates: dict[str, str] = Field(
        default_factory=dict
    )  # {"function:web/search": "Searching for {{query}}...", "agent:support/helper": "Asking support..."}
    enabledAgents: list[str] = Field(default_factory=list)  # Other agents this agent can call
    enabledSkills: list[Union[str, EnabledSkillConfigYaml]] = Field(
        default_factory=list
    )  # List of skill configs (string for backward compat, dict for preload)
    enabledStores: list[Union[str, EnabledStoreConfigYaml]] = Field(default_factory=list)
    enabledQueries: list[str] = Field(default_factory=list)  # List of "namespace/name" query refs
    queryParameters: dict[str, Any] = Field(
        default_factory=dict
    )  # {"namespace/name": {"param": "value or {{template}}"}}
    enabledCollections: list[Union[str, EnabledCollectionConfigYaml]] = Field(default_factory=list)
    enabledComponents: list[str] = Field(default_factory=list)  # List of "namespace/name" component refs
    enabledConnectors: list[dict[str, Any]] = Field(default_factory=list)  # [{"connector": "ns/name", "operations": [...]}]
    enabledMcpServers: list[Union[str, EnabledMcpServerConfigYaml]] = Field(
        default_factory=list
    )  # "ns/name" or {"server": "ns/name", "tools": [...]}
    enabledPipelines: list[str] = Field(default_factory=list)  # List of "namespace/name" pipeline refs (asTool)
    inputSchema: Optional[dict[str, Any]] = None
    outputSchema: Optional[dict[str, Any]] = None
    initialMessages: Optional[list[dict[str, str]]] = None
    hooks: Optional[dict[str, Any]] = None  # {"onUserMessage": [...], "onAssistantMessage": [...], "onToolCall": [...], "onToolResult": [...]}
    icon: Optional[str] = None
    # Unset: a new agent is not the default and is active; an existing one
    # keeps what it has (the console may have made it the default, or it
    # may have been deleted, which switches it off).
    isDefault: Optional[bool] = None
    isActive: Optional[bool] = None
    defaultJobTimeout: Optional[int] = None
    defaultKeepAlive: bool = False
    # Chat retention override: days since a chat's last activity; 0 or
    # "never" = keep forever; unset = the deployment default.
    retentionDays: Optional[Union[int, str]] = None
    systemTools: list[Any] = Field(
        default_factory=list,
        description=(
            "Opt-in Sinas platform tools. Simple string or {name, ...config}. "
            "Supported: 'codeExecution', 'packageManagement', 'artifacts', 'configIntrospection', "
            "'databaseIntrospection' (requires connections list), 'workbench' "
            "(per-chat persistent working tree)."
        ),
    )
    toolApprovals: Optional[dict[str, Any]] = Field(
        default=None,
        description=(
            "Tool approval rules: {'default': 'auto'|'ask', 'rules': "
            "[{'match': '<glob>', 'action': 'auto'|'ask'}]}. First matching "
            "rule wins; 'auto' overrides a function's requiresApproval."
        ),
    )

    # Packages only: which fields an org may adapt with an overlay. Unset:
    # the whole whitelist; false: nothing; {locked: [field, ...]}: all but
    # those. Config apply refuses it.
    adaptable: Optional[Union[bool, dict[str, Any]]] = None

    @field_validator("adaptable", mode="before")
    @classmethod
    def _validate_adaptable(cls, v):
        from app.schemas.spec.overlay import validate_adaptable

        return validate_adaptable(v)

    @field_validator("toolApprovals", mode="before")
    @classmethod
    def _validate_tool_approvals(cls, v):
        from app.services.approval_rules import validate_tool_approvals

        return validate_tool_approvals(v)

    @field_validator("hooks", mode="before")
    @classmethod
    def _validate_hooks(cls, v):
        # Checked here too so config validate (and a package's check) reports
        # a misspelt hook list; the agent spec normalizes what's applied.
        from app.schemas.spec.agent import normalize_hooks

        normalize_hooks(v)
        return v

    @field_validator("retentionDays", mode="before")
    @classmethod
    def _retention_days(cls, v):
        from app.services.retention.policy import normalize_retention_days

        return normalize_retention_days(v)



class WebhookDedupConfig(ConfigModel):
    """Webhook deduplication configuration"""

    key: str
    ttlSeconds: int = 300


class WebhookConfig(ConfigModel):
    """Webhook configuration"""

    path: str
    targetType: str = "function"  # "function", "agent", or "pipeline"
    functionName: Optional[str] = None  # for function targets ("namespace/name" or "name")
    agentName: Optional[str] = None  # for agent targets (namespace/name)
    pipelineName: Optional[str] = None  # for pipeline targets (namespace/name)
    messageTemplate: Optional[str] = None  # Jinja2, rendered against the request payload
    sessionKeyTemplate: Optional[str] = None  # Jinja2, optional conversation continuity key
    httpMethod: str = "POST"
    description: Optional[str] = None
    requiresAuth: bool = True
    defaultValues: dict[str, Any] = Field(default_factory=dict)
    responseMode: str = "sync"  # "sync", "async", or "raw" (raw: function targets only)
    dedup: Optional[WebhookDedupConfig] = None
    # Unset: a new webhook is active, an existing one keeps its state — an
    # operator who disabled one must not see a re-apply silently re-arm it.
    isActive: Optional[bool] = None

    @validator("dedup", always=True)
    def validate_target(cls, v, values):
        target_type = values.get("targetType", "function")
        if target_type not in ("function", "agent", "pipeline"):
            raise ValueError("targetType must be 'function', 'agent', or 'pipeline'")
        if values.get("responseMode") not in ("sync", "async", "raw"):
            raise ValueError("responseMode must be 'sync', 'async', or 'raw'")
        if target_type == "function":
            if not values.get("functionName"):
                raise ValueError("functionName is required for function-target webhooks")
        elif target_type == "pipeline":
            if not values.get("pipelineName"):
                raise ValueError("pipelineName is required for pipeline-target webhooks")
            if values.get("responseMode") == "raw":
                raise ValueError("responseMode 'raw' is only supported for function-target webhooks")
        else:
            if not values.get("agentName"):
                raise ValueError("agentName is required for agent-target webhooks")
            if not values.get("messageTemplate"):
                raise ValueError("messageTemplate is required for agent-target webhooks")
            if values.get("responseMode") == "raw":
                raise ValueError("responseMode 'raw' is only supported for function-target webhooks")
        return v


class ScheduleConfig(ConfigModel):
    """Schedule configuration"""

    name: str
    scheduleType: str = "function"  # "function", "agent", or "pipeline"
    functionName: Optional[str] = None  # for function schedules
    agentName: Optional[str] = None  # for agent schedules (namespace/name)
    pipelineName: Optional[str] = None  # for pipeline schedules (namespace/name)
    content: Optional[str] = None  # message content for agent schedules
    description: Optional[str] = None
    cronExpression: str
    timezone: str = "UTC"
    inputData: dict[str, Any] = Field(default_factory=dict)
    # Unset: a new one is active, an existing one keeps its state (a paused one stays paused).
    isActive: Optional[bool] = None

    @validator("isActive", always=True)
    def validate_target(cls, v, values):
        schedule_type = values.get("scheduleType", "function")
        if schedule_type == "function" and not values.get("functionName"):
            raise ValueError("functionName is required for function schedules")
        if schedule_type == "agent" and not values.get("agentName"):
            raise ValueError("agentName is required for agent schedules")
        if schedule_type == "agent" and not values.get("content"):
            raise ValueError("content is required for agent schedules")
        if schedule_type == "pipeline" and not values.get("pipelineName"):
            raise ValueError("pipelineName is required for pipeline schedules")
        return v


class ManifestResourceRef(ConfigModel):
    """Resource reference in manifest config"""

    type: str = Field(..., description="Resource type: agent, function, skill, collection")
    namespace: str = "default"
    name: str


class ManifestConfig(ConfigModel):
    """Manifest registration configuration"""

    namespace: str = "default"
    name: str
    description: Optional[str] = None
    requiredResources: list[ManifestResourceRef] = Field(default_factory=list)
    requiredPermissions: list[str] = Field(default_factory=list)
    optionalPermissions: list[str] = Field(default_factory=list)
    exposedNamespaces: dict[str, list[str]] = Field(default_factory=dict)
    storeDependencies: list[dict] = Field(default_factory=list)
    # Published on the unauthenticated GET /info under services[namespace].
    # Package variables substitute into it, so an installer can supply e.g.
    # the browser-reachable URL of the service this manifest describes.
    publicInfo: dict[str, Any] = Field(default_factory=dict)
    # Unset: a new manifest is active, an existing one keeps its state.
    isActive: Optional[bool] = None

    @field_validator("publicInfo")
    @classmethod
    def _validate_public_info(cls, v: dict[str, Any]) -> dict[str, Any]:
        from app.schemas.manifest import validate_public_info

        return validate_public_info(v)


class CollectionConfig(ConfigModel):
    """Collection configuration"""

    namespace: str = "default"
    name: str
    metadataSchema: Optional[dict[str, Any]] = None
    contentFilterFunction: Optional[str] = None  # "namespace/name" format
    postUploadFunction: Optional[str] = None  # "namespace/name" format
    maxFileSizeMb: int = 100
    maxTotalSizeGb: int = 10
    isPublic: bool = False
    allowSharedFiles: bool = True
    allowPrivateFiles: bool = True


class StoreConfig(ConfigModel):
    """Store configuration"""

    namespace: str = "default"
    name: str
    description: Optional[str] = None
    schema: Optional[dict[str, Any]] = None
    strict: bool = False
    defaultVisibility: str = "private"
    encrypted: bool = False


class TemplateConfig(ConfigModel):
    """Template configuration"""

    namespace: str = "default"
    name: str
    description: Optional[str] = None
    title: Optional[str] = None
    htmlContent: str
    textContent: Optional[str] = None
    variableSchema: Optional[dict[str, Any]] = None
    # Unset: a new template is active, an existing one keeps its state.
    isActive: Optional[bool] = None


class DatabaseTriggerConfig(ConfigModel):
    """Database trigger (CDC) configuration"""

    name: str
    connectionName: str  # Reference DatabaseConnection by name
    schemaName: str = "public"
    tableName: str
    operations: list[str] = Field(default=["INSERT", "UPDATE"])
    targetType: str = "function"  # "function" or "pipeline"
    functionName: Optional[str] = None  # "namespace/name" format (function targets)
    pipelineName: Optional[str] = None  # "namespace/name" format (pipeline targets)
    pollColumn: str
    pollIntervalSeconds: int = 10
    batchSize: int = 100
    # Unset: a new one is active, an existing one keeps its state (a paused one stays paused).
    isActive: Optional[bool] = None

    @validator("targetType")
    def validate_target_type(cls, v):
        if v not in ("function", "pipeline"):
            raise ValueError("targetType must be 'function' or 'pipeline'")
        return v

    @validator("isActive", always=True)
    def validate_target(cls, v, values):
        if values.get("targetType", "function") == "pipeline":
            if not values.get("pipelineName"):
                raise ValueError("pipelineName is required for pipeline-target triggers")
        elif not values.get("functionName"):
            raise ValueError("functionName is required for function-target triggers")
        return v

    @validator("operations")
    def validate_operations(cls, v):
        valid = {"INSERT", "UPDATE"}
        invalid = set(v) - valid
        if invalid:
            raise ValueError(f"Invalid operations: {invalid}. Must be subset of {valid}")
        return v


class SecretConfig(ConfigModel):
    """Secret configuration"""

    name: str
    value: Optional[str] = None  # Omit to skip value update on re-apply
    # The value from this environment variable of the backend process, read
    # when the startup apply (CONFIG_FILE + AUTO_APPLY_CONFIG) runs; every
    # other apply refuses it. Never one of Sinas's own settings. See
    # app/core/secret_env.py.
    valueFromEnv: Optional[str] = None
    description: Optional[str] = None

    @model_validator(mode="after")
    def _one_value_source(self) -> "SecretConfig":
        if self.valueFromEnv is not None:
            if self.value is not None:
                raise ValueError("set either value or valueFromEnv, not both")
            from app.core.secret_env import check_env_name

            check_env_name(self.valueFromEnv)
        return self


class ConnectorOperationConfig(ConfigModel):
    """Connector operation configuration"""

    name: str
    method: str
    path: str
    description: Optional[str] = None
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})
    requestBodyMapping: str = "json"
    responseMapping: str = "json"


class TokenResponsePathsConfig(ConfigModel):
    """Dot-paths into a nonstandard OAuth token response (issue #109)."""

    accessToken: Optional[str] = None
    refreshToken: Optional[str] = None
    expiresIn: Optional[str] = None
    scope: Optional[str] = None
    successFlag: Optional[str] = None
    error: Optional[str] = None
    errorDescription: Optional[str] = None


class ConnectorAuthConfig(ConfigModel):
    """Connector auth configuration"""

    type: str = "none"
    secret: Optional[str] = None
    header: Optional[str] = None
    position: Optional[str] = None
    paramName: Optional[str] = None
    # OAuth 2.0 (client-credentials and authorization-code) fields.
    tokenUrl: Optional[str] = None
    clientId: Optional[str] = None
    scopes: Optional[list[str]] = None
    clientAuthMethod: Optional[str] = None
    authorizeUrl: Optional[str] = None
    tokenParams: Optional[dict[str, str]] = None
    tokenResponsePaths: Optional[TokenResponsePathsConfig] = None


class ConnectorRetryConfig(ConfigModel):
    """Connector retry configuration"""

    maxAttempts: int = 1
    backoff: str = "none"


class ConnectorConfig(ConfigModel):
    """Connector configuration"""

    namespace: str = "default"
    name: str
    description: Optional[str] = None
    baseUrl: str
    auth: ConnectorAuthConfig = Field(default_factory=ConnectorAuthConfig)
    headers: dict[str, str] = Field(default_factory=dict)
    retry: ConnectorRetryConfig = Field(default_factory=ConnectorRetryConfig)
    timeoutSeconds: int = 30
    operations: list[ConnectorOperationConfig] = Field(default_factory=list)
    # Unset: a new connector is active, an existing one keeps its state.
    isActive: Optional[bool] = None


class McpServerAuthConfig(ConfigModel):
    """MCP server auth configuration"""

    type: str = "none"
    secret: Optional[str] = None
    header: Optional[str] = None


class McpServerConfig(ConfigModel):
    """MCP server configuration (see ADR 2026-10-09-mcp-client)"""

    namespace: str = "default"
    name: str
    description: Optional[str] = None
    url: str
    transport: str = "streamable_http"
    auth: McpServerAuthConfig = Field(default_factory=McpServerAuthConfig)
    headers: dict[str, str] = Field(default_factory=dict)
    toolAllow: list[str] = Field(default_factory=list)
    toolDeny: list[str] = Field(default_factory=list)
    timeoutSeconds: int = 60
    connectTimeoutSeconds: int = 10
    # Unset: a new server is active, an existing one keeps its state.
    isActive: Optional[bool] = None


class PackageRepositoryAuthConfig(ConfigModel):
    """Package repository auth configuration"""

    type: str = "none"
    secret: Optional[str] = None
    header: Optional[str] = None


class PackageRepositoryConfig(ConfigModel):
    """Package repository (see ADR 2026-10-13-package-repositories)"""

    name: str
    description: Optional[str] = None
    url: str
    auth: PackageRepositoryAuthConfig = Field(default_factory=PackageRepositoryAuthConfig)
    # Unset: a new repository is active, an existing one keeps its state.
    isActive: Optional[bool] = None


class RoleMappingConfig(ConfigModel):
    """An identity provider's role mapping: one matcher, the roles it grants"""

    group: Optional[str] = None
    emailDomain: Optional[str] = None
    roles: list[str]


class ClaimMappingConfig(ConfigModel):
    """An identity provider's claim mapping: a claim path, the custom field it fills"""

    claim: str
    field: str
    target: Optional[str] = None  # "user" (default) or "session"


class IdentityProviderConfig(ConfigModel):
    """OpenID Connect identity provider (see docs/design/oidc-sso.md)"""

    name: str
    displayName: str
    issuer: str
    clientId: str
    clientSecret: Optional[str] = None  # the name of a shared Secret
    scopes: Optional[list[str]] = None
    emailClaim: Optional[str] = None
    groupsClaim: Optional[str] = None
    roleMappings: list[RoleMappingConfig] = Field(default_factory=list)
    claimMappings: list[ClaimMappingConfig] = Field(default_factory=list)
    allowedDomains: list[str] = Field(default_factory=list)
    autoProvision: bool = False
    defaultRole: Optional[str] = None
    enforceForDomains: list[str] = Field(default_factory=list)
    sessionHours: Optional[int] = None
    # Unset: a new provider is active, an existing one keeps its state.
    isActive: Optional[bool] = None


class PipelineConfig(ConfigModel):
    """Pipeline configuration (see ADR 2026-07-28-pipelines-triggers-and-linear-steps).

    `steps` and `perUser` are passed through verbatim — camelCase keys and `.$`
    mapping keys are data (one representation across YAML/API/DB); shape is
    validated by validate_pipeline_definition at apply time.
    """

    model_config = {"populate_by_name": True}

    namespace: str = "default"
    name: str
    description: Optional[str] = None
    inputSchema: Optional[dict[str, Any]] = None
    steps: list[dict[str, Any]] = Field(default_factory=list)
    perUser: Optional[dict[str, Any]] = None
    asTool: bool = False
    toolDescription: Optional[str] = None
    syncTimeoutSeconds: int = 120
    concurrency: Optional[str] = None  # "single" | "parallel" | None (auto)
    disableAfterFailures: Optional[int] = None
    output: Optional[Any] = None
    outputExpr: Optional[str] = Field(default=None, alias="output.$")
    # Unset: a new pipeline is active, an existing one keeps its state (it
    # may have been switched off, or auto-disabled after failures).
    isActive: Optional[bool] = None

    def output_mapping(self) -> Optional[dict[str, Any]]:
        """Build the stored output-mapping dict from the YAML-level fields."""
        if self.outputExpr is not None:
            return {"output.$": self.outputExpr}
        if self.output is not None:
            return {"output": self.output}
        return None


class DependencyConfig(ConfigModel):
    """Python dependency configuration"""

    packageName: str
    version: Optional[str] = None

    @model_validator(mode="after")
    def _normalize(self) -> "DependencyConfig":
        # "package==1.2.3" in one field declares the version too, and a blank
        # version is no version (the pinned one is kept) — decided here, so
        # config apply sees what is actually declared.
        if "==" in self.packageName:
            name, pinned = self.packageName.split("==", 1)
            self.packageName = name
            self.version = self.version or pinned
        self.version = self.version or None
        return self


class VariableConfig(ConfigModel):
    """Install-time variable declaration for packages.

    Variables are resolved before resource persistence via ${{ vars.NAME }}
    substitution in the raw YAML. NOT Jinja2 — simple regex replace.
    """

    name: str = Field(..., pattern=r"^[A-Z][A-Z0-9_]*$", description="Variable name (UPPER_SNAKE_CASE)")
    type: str = Field(
        ...,
        description="Variable type: text, boolean, enum, resource_ref, secret",
    )
    description: Optional[str] = None
    default: Optional[Any] = None
    required: bool = True
    example: Optional[str] = None

    # Type-specific fields
    pattern: Optional[str] = Field(None, description="Regex pattern for 'text' type validation")
    choices: Optional[list[str]] = Field(None, description="Allowed values for 'enum' type")
    resource: Optional[str] = Field(
        None,
        description="Resource type for 'resource_ref': llm_providers, database_connections, roles, secrets, collections",
    )


class ConfigSpec(ConfigModel):
    """Configuration specification"""

    variables: list[VariableConfig] = Field(default_factory=list)
    roles: list[RoleConfig] = Field(default_factory=list)
    users: list[UserConfig] = Field(default_factory=list)
    llmProviders: list[LLMProviderConfig] = Field(default_factory=list)
    databaseConnections: list[DatabaseConnectionConfig] = Field(default_factory=list)
    dependencies: list[DependencyConfig] = Field(default_factory=list)
    secrets: list[SecretConfig] = Field(default_factory=list)
    connectors: list[ConnectorConfig] = Field(default_factory=list)
    mcpServers: list[McpServerConfig] = Field(default_factory=list)
    packageRepositories: list[PackageRepositoryConfig] = Field(default_factory=list)
    identityProviders: list[IdentityProviderConfig] = Field(default_factory=list)

    skills: list[SkillConfig] = Field(default_factory=list)
    components: list[ComponentConfig] = Field(default_factory=list)
    functions: list[FunctionConfig] = Field(default_factory=list)
    queries: list[QueryConfig] = Field(default_factory=list)
    pipelines: list[PipelineConfig] = Field(default_factory=list)
    collections: list[CollectionConfig] = Field(default_factory=list)
    templates: list[TemplateConfig] = Field(default_factory=list)
    stores: list[StoreConfig] = Field(default_factory=list)
    manifests: list[ManifestConfig] = Field(default_factory=list)
    agents: list[AgentConfig] = Field(default_factory=list)
    webhooks: list[WebhookConfig] = Field(default_factory=list)
    schedules: list[ScheduleConfig] = Field(default_factory=list)
    databaseTriggers: list[DatabaseTriggerConfig] = Field(default_factory=list)
    # The org's adaptations of package resources. Never in a
    # package. Applied after everything they can refer to.
    overlays: list[OverlaySpec] = Field(default_factory=list)


class PackageRequirement(ConfigModel):
    """Another package this package needs (docs/design/package-dependencies.md).
    Not the `dependencies` resource kind, which approves Python packages."""

    name: str = Field(..., pattern=r"^[a-z0-9][a-z0-9._-]*$", max_length=255)
    # A version range, pyproject style: ">=1.2,<2", "~=1.4", "==1.2.*".
    # Left out: any version.
    version: Optional[str] = None
    # Repository to look in first when the package has to be installed.
    repository: Optional[str] = Field(None, max_length=100)
    # Which install of the package: its install name. Left out: the package's
    # own name (its default install). For multiInstance packages.
    instance: Optional[str] = Field(None, pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")

    @field_validator("version")
    @classmethod
    def _valid_range(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        from app.services.package_dependencies import parse_range

        parse_range(value)  # raises ValueError with the reason
        return value.strip()

    @property
    def install_name(self) -> str:
        return self.instance or self.name


class PackageMetadataConfig(ConfigModel):
    """Package metadata for SinasPackage kind"""

    name: str
    version: str = "1.0.0"
    description: Optional[str] = None
    author: Optional[str] = None
    url: Optional[str] = None
    # The package may be installed more than once on one instance, each
    # install under its own name (`instance` on install). The package must
    # then use ${{ install.name }} wherever uniqueness matters (namespaces,
    # role names, permission keys); it resolves to the install name.
    multiInstance: bool = False
    # Other packages this one needs, installed first when missing.
    requires: list[PackageRequirement] = Field(default_factory=list)

    @field_validator("requires", mode="before")
    @classmethod
    def _none_is_empty(cls, value: Any) -> Any:
        return [] if value is None else value

    @model_validator(mode="after")
    def _requirements_are_distinct(self):
        seen: set[str] = set()
        for req in self.requires:
            if req.name == self.name:
                raise ValueError(f"package '{self.name}' can't require itself")
            if req.install_name in seen:
                raise ValueError(f"package.requires lists '{req.install_name}' twice")
            seen.add(req.install_name)
        return self


class SinasConfig(ConfigModel):
    """Root configuration schema"""

    apiVersion: str = Field(..., pattern=r"^sinas\.co/v\d+$")
    kind: str = Field(..., pattern=r"^(SinasConfig|SinasPackage)$")
    metadata: Optional[ConfigMetadata] = None
    package: Optional[PackageMetadataConfig] = None
    spec: ConfigSpec

    @validator("apiVersion")
    def validate_api_version(cls, v):
        if v != "sinas.co/v1":
            raise ValueError("Only apiVersion 'sinas.co/v1' is currently supported")
        return v

    @validator("metadata", always=True)
    def validate_metadata(cls, v, values):
        kind = values.get("kind")
        if kind == "SinasConfig" and v is None:
            raise ValueError("'metadata' is required for SinasConfig kind")
        return v

    @validator("package", always=True)
    def validate_package(cls, v, values):
        kind = values.get("kind")
        if kind == "SinasPackage" and v is None:
            raise ValueError("'package' is required for SinasPackage kind")
        return v


class OwnershipSkip(str):
    """A warning that a declared resource was left alone because someone else
    (another config, another package, a hand edit) owns it. Still a plain
    string in the response; the type lets callers that can't accept such a
    skip (a multi-instance package install) find them."""


# Response schemas
class ResourceChange(BaseModel):
    """A single resource change"""

    action: str  # create, update, delete, unchanged, skipped (left alone: someone else owns it)
    resourceType: str
    resourceName: str
    details: Optional[str] = None
    changes: Optional[dict[str, Any]] = None
    # Why, where a caller can act on it: "edited_by_hand" on a package skip
    # that installing with adoptUnmanaged would take over; "adopted" on the
    # update that takes it over.
    reason: Optional[str] = None


class ConfigApplySummary(BaseModel):
    """Summary of config application"""

    created: dict[str, int] = Field(default_factory=dict)
    updated: dict[str, int] = Field(default_factory=dict)
    unchanged: dict[str, int] = Field(default_factory=dict)
    # Declared but left alone because someone else owns the resource (a hand
    # edit, another config or package); a warning on the response says who.
    # Never folded into `unchanged`: the resource may differ from the declaration.
    skipped: dict[str, int] = Field(default_factory=dict)
    deleted: dict[str, int] = Field(default_factory=dict)


class ConfigApplyResponse(BaseModel):
    """Response from config apply"""

    success: bool
    summary: ConfigApplySummary
    changes: list[ResourceChange]
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ConfigApplyRequest(BaseModel):
    """Request to apply config"""

    config: str  # YAML content
    dryRun: bool = False
    force: bool = False
    # Also remove what this config (same metadata.name) applied earlier but no
    # longer declares. Opt-in: a config file may be partial. Never removes
    # secrets, LLM providers, database connections or dependencies, nor
    # anything edited by hand since (an edit detaches it from the config).
    prune: bool = False


class ConfigValidateRequest(BaseModel):
    """Request to validate config"""

    config: str  # YAML content


class ValidationError(BaseModel):
    """Validation error"""

    path: str
    message: str


class ConfigValidateResponse(BaseModel):
    """Response from config validation"""

    valid: bool
    errors: list[ValidationError] = Field(default_factory=list)
    warnings: list[ValidationError] = Field(default_factory=list)
