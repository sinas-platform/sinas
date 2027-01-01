"""Overlay spec.

An overlay adapts one resource a package installed, with operations from a
per-field whitelist rather than a copy, so the author's upgrades keep
flowing through everything the org didn't touch. The first cut adapts
agents only:

| field                                   | operation         |
|-----------------------------------------|-------------------|
| enabledFunctions, enabledConnectors, …  | add, remove       |
| systemPrompt                            | append            |
| llmProviderName, model, temperature,    | set               |
| maxTokens, providerOverrides            |                   |
| systemTools                             | remove, restrict  |
| toolApprovals                           | stricter only     |

Everything else (identity, hooks, schemas, parameters, …) is the author's.

Config form:

    overlays:
      - target: {kind: agent, package: support-desk, name: support/triage}
        enabledFunctions: {add: [acme/lookup], remove: [support/escalate]}
        systemPrompt: {append: "Answer in Dutch."}
        model: {set: gpt-5.1}
        systemTools: {remove: [packageManagement], restrict: [{name: codeExecution, internet: false}]}
        toolApprovals: {default: ask, rules: [{match: "support__refund*", action: ask}]}
"""

from typing import Any, Optional, Union

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel

from app.schemas.spec.base import SpecModel

# ---- the agent whitelist (canonical field names) ------------------------

AGENT_LIST_FIELDS = (
    "enabled_functions", "enabled_connectors", "enabled_queries", "enabled_skills",
    "enabled_pipelines", "enabled_agents", "enabled_mcp_servers", "enabled_stores",
    "enabled_collections", "enabled_components",
)
AGENT_APPEND_FIELDS = ("system_prompt",)
AGENT_SET_FIELDS = ("llm_provider_name", "model", "temperature", "max_tokens", "provider_overrides")
AGENT_REMOVE_FIELDS = ("system_tools",)
AGENT_APPROVAL_FIELDS = ("tool_approvals",)
AGENT_OVERLAY_FIELDS = (
    AGENT_LIST_FIELDS + AGENT_APPEND_FIELDS + AGENT_SET_FIELDS
    + AGENT_REMOVE_FIELDS + AGENT_APPROVAL_FIELDS
)
# As a package (and the console) names them: the names `adaptable.locked` takes.
AGENT_ADAPTABLE_NAMES = {to_camel(field): field for field in AGENT_OVERLAY_FIELDS}

# Kinds an overlay may target, by the names config may use for them.
TARGET_KINDS = {"agent": "agents", "agents": "agents"}


class _Op(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class ListOps(_Op):
    """Set semantics on the reference: the package's list, minus `remove`
    (references), plus `add` (entries: a reference, or an object such as
    {connector, operations}). An added entry for a reference the package
    already has takes its place."""

    add: list[Any] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)

    @field_validator("add", "remove", mode="before")
    @classmethod
    def _none_is_empty(cls, value: Any) -> Any:
        return [] if value is None else value


class AppendOp(_Op):
    append: str = Field(min_length=1)


class SetOp(_Op):
    """The org's value wins (null: back to the platform default)."""

    set: Any = Field(...)


class RemoveOnlyOp(_Op):
    remove: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _no_add(cls, data: Any) -> Any:
        if isinstance(data, dict) and "add" in data:
            raise ValueError(
                "capabilities can only be switched off (remove); an overlay can't add one"
            )
        return data


class SystemToolsOp(RemoveOnlyOp):
    """Switch capabilities off (`remove`), or narrow one the package keeps
    (`restrict`). Restricting only ever takes something away: today, the
    internet access of codeExecution (`{name: codeExecution, internet:
    false}`)."""

    restrict: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("remove", "restrict", mode="before")
    @classmethod
    def _none_is_empty(cls, value: Any) -> Any:
        return [] if value is None else value

    @field_validator("restrict")
    @classmethod
    def _restrict(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        restricted = []
        for entry in value:
            if entry.get("name") != "codeExecution":
                raise ValueError(
                    f"restrict: only codeExecution can be restricted, not {entry.get('name')!r}"
                )
            if set(entry) != {"name", "internet"} or entry["internet"] is not False:
                raise ValueError(
                    "restrict: codeExecution takes {name: codeExecution, internet: false} "
                    "(an overlay can take internet access away, never grant it)"
                )
            restricted.append({"name": "codeExecution", "internet": False})
        return restricted

    @model_serializer(mode="wrap")
    def _leave_out_empty_restrict(self, handler):
        # Unused, it says nothing: an overlay that only removes keeps the
        # form (and checksum) it had before `restrict` existed.
        data = handler(self)
        if isinstance(data, dict) and not data.get("restrict"):
            data.pop("restrict", None)
        return data


class ApprovalOps(_Op):
    """Stricter only. `default` may go to "ask", never back; `rules` are
    prepended to the package's (the first matching rule wins), and may only
    ask."""

    default: Optional[str] = None
    rules: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("default")
    @classmethod
    def _default(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value != "ask":
            raise ValueError(
                f"default can only be tightened to 'ask', not {value!r}: an overlay never "
                "loosens approvals"
            )
        return value

    @field_validator("rules", mode="before")
    @classmethod
    def _rules(cls, value: Any) -> Any:
        from app.services.approval_rules import validate_tool_approvals

        rules = validate_tool_approvals({"rules": value or []})["rules"]
        loose = [r["match"] for r in rules if r["action"] != "ask"]
        if loose:
            raise ValueError(
                f"rules may only use action 'ask' (an overlay never loosens approvals): {loose}"
            )
        return rules


class OverlayTarget(_Op):
    kind: str = "agents"
    # The install name of the package that ships the target.
    package: str = Field(min_length=1, max_length=255)
    # The declared package name (package.name) the install must have. Left
    # out, the installed package's, or else the install name.
    package_name: Optional[str] = Field(default=None, max_length=255)
    # "namespace/name"; config may also say `name:`.
    key: str = Field(
        min_length=3, max_length=512, validation_alias=AliasChoices("key", "name"),
    )

    @field_validator("kind")
    @classmethod
    def _kind(cls, value: str) -> str:
        kind = TARGET_KINDS.get(value)
        if kind is None:
            raise ValueError(f"overlays can only target agents (for now), not {value!r}")
        return kind

    @field_validator("key")
    @classmethod
    def _key(cls, value: str) -> str:
        parts = value.split("/")
        if len(parts) != 2 or not all(parts) or "*" in value:
            raise ValueError(f"target must name one resource as namespace/name, not {value!r}")
        return value


ListField = Optional[ListOps]
SetField = Optional[SetOp]


class OverlaySpec(SpecModel):
    target: OverlayTarget
    description: Optional[str] = None

    enabled_functions: ListField = None
    enabled_connectors: ListField = None
    enabled_queries: ListField = None
    enabled_skills: ListField = None
    enabled_pipelines: ListField = None
    enabled_agents: ListField = None
    enabled_mcp_servers: ListField = None
    enabled_stores: ListField = None
    enabled_collections: ListField = None
    enabled_components: ListField = None
    system_prompt: Optional[AppendOp] = None
    llm_provider_name: SetField = None
    model: SetField = None
    temperature: SetField = None
    max_tokens: SetField = None
    provider_overrides: SetField = None
    system_tools: Optional[SystemToolsOp] = None
    tool_approvals: Optional[ApprovalOps] = None

    @model_validator(mode="before")
    @classmethod
    def _explain_refused_fields(cls, data: Any) -> Any:
        """A field outside the whitelist is the author's: say so rather than
        "extra inputs are not permitted"."""
        if isinstance(data, dict):
            known = {"target", "description"} | set(AGENT_OVERLAY_FIELDS) | {
                to_camel(f) for f in AGENT_OVERLAY_FIELDS
            }
            unknown = sorted(k for k in data if k not in known)
            if unknown:
                raise ValueError(
                    f"not adaptable by an overlay: {', '.join(unknown)} (adaptable: "
                    f"{', '.join(sorted(AGENT_ADAPTABLE_NAMES))})"
                )
        return data

    @property
    def key(self) -> str:
        return f"{self.target.kind}:{self.target.package}:{self.target.key}"

    def operations(self) -> dict[str, Any]:
        """The operations, canonical and without the ones left out."""
        canonical = self.canonical()
        return {field: canonical[field] for field in AGENT_OVERLAY_FIELDS if canonical.get(field) is not None}

    def fields_used(self) -> set[str]:
        return set(self.operations())

    def to_config(self) -> dict[str, Any]:
        # Not exclude_none throughout: `{set: null}` (back to the platform
        # default) is an operation. Left-out fields and empty lists say nothing.
        data = {
            k: v for k, v in self.model_dump(mode="json", by_alias=True).items() if v is not None
        }
        data["target"] = {k: v for k, v in data["target"].items() if v is not None}
        for field, value in list(data.items()):
            if isinstance(value, dict) and field != "target":
                data[field] = {
                    k: v for k, v in value.items() if v != [] and (v is not None or k == "set")
                }
        return data


def locked_fields(adaptable: Union[bool, dict, None]) -> Optional[set[str]]:
    """What a package resource's `adaptable` locks, as canonical field names.
    None: nothing (the whole whitelist is open). A set of every whitelisted
    field for `adaptable: false`."""
    if adaptable is None or adaptable is True:
        return None
    if adaptable is False:
        return set(AGENT_OVERLAY_FIELDS)
    if isinstance(adaptable, dict):
        return {AGENT_ADAPTABLE_NAMES.get(name, name) for name in adaptable.get("locked") or []}
    return None


def validate_adaptable(value: Any) -> Any:
    """`adaptable: false`, `true`, or `{locked: [<adaptable field>, ...]}`."""
    if value is None or isinstance(value, bool):
        return value
    if not isinstance(value, dict) or set(value) - {"locked"}:
        raise ValueError("adaptable must be false, true, or {locked: [field, ...]}")
    locked = value.get("locked") or []
    if not isinstance(locked, list) or not all(isinstance(n, str) for n in locked):
        raise ValueError("adaptable.locked must be a list of field names")
    unknown = sorted(n for n in locked if n not in AGENT_ADAPTABLE_NAMES and n not in AGENT_OVERLAY_FIELDS)
    if unknown:
        raise ValueError(
            f"adaptable.locked: {', '.join(unknown)} can't be adapted anyway (adaptable: "
            f"{', '.join(sorted(AGENT_ADAPTABLE_NAMES))})"
        )
    return {"locked": list(locked)}
