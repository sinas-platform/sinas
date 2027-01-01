"""Layering an overlay's operations over a package's agent.

Pure functions over specs: `layer_agent` computes the effective agent from
the package's spec and the overlay's operations, `redundancies` names the
operations that change nothing. The result goes through AgentSpec
validation like any agent write.
"""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ValidationError
from pydantic.alias_generators import to_camel

from app.schemas.spec.agent import AgentSpec, _in_default
from app.schemas.spec.overlay import (
    AGENT_APPEND_FIELDS,
    AGENT_APPROVAL_FIELDS,
    AGENT_LIST_FIELDS,
    AGENT_OVERLAY_FIELDS,
    AGENT_REMOVE_FIELDS,
    AGENT_SET_FIELDS,
)
from app.services.resources.base import ApplierError

# The key naming the referenced resource, for list entries that are objects.
_ENTRY_KEYS = {
    "enabled_connectors": "connector",
    "enabled_skills": "skill",
    "enabled_stores": "store",
    "enabled_collections": "collection",
    "enabled_mcp_servers": "server",
}
# Lists whose bare names mean the `default` namespace (AgentSpec normalizes them).
_DEFAULT_NAMESPACE = {"enabled_functions", "enabled_skills", "enabled_collections"}

ORG_INSTRUCTIONS_HEADING = "## Organization instructions"


class OverlayRefused(ApplierError):
    """An overlay that can't be layered over its target: a locked field, or
    an effective agent that wouldn't validate."""

    status_code = 400


def _plain(entry: Any) -> Any:
    return entry.model_dump() if isinstance(entry, BaseModel) else entry


def ref_of(field: str, entry: Any) -> Optional[str]:
    """The reference a list entry names ("namespace/name")."""
    entry = _plain(entry)
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        value = entry.get(_ENTRY_KEYS.get(field, ""))
        return value if isinstance(value, str) else None
    return None


def _tool_name(entry: Any) -> Optional[str]:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict) and isinstance(entry.get("name"), str):
        return entry["name"]
    return None


def _restricted(tool: Any, restrictions: list[dict[str, Any]]) -> Any:
    """A system tool entry with the overlay's restrictions for it applied
    (a bare name becomes its object form). Tools the package doesn't have
    stay absent: restricting never adds one."""
    name = _tool_name(tool)
    narrowed = [r for r in restrictions if r.get("name") == name]
    if not narrowed:
        return tool
    entry = dict(tool) if isinstance(tool, dict) else {"name": name}
    for restriction in narrowed:
        entry.update({k: v for k, v in restriction.items() if k != "name"})
    return entry


def _normalized_entries(field: str, entries: list[Any]) -> list[Any]:
    """Entries as the agent stores them (bare names in `default`, a bare
    store read-write, …): through AgentSpec's own validators."""
    if not entries:
        return []
    try:
        spec = AgentSpec.model_validate({"name": "overlay", field: entries})
    except ValidationError as e:
        raise OverlayRefused(f"{to_camel(field)}.add: {_first_error(e)}") from e
    return [_plain(e) for e in getattr(spec, field)]


def _normalized_refs(field: str, refs: list[str]) -> list[str]:
    return [_in_default(r) for r in refs] if field in _DEFAULT_NAMESPACE else list(refs)


def _first_error(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in err['loc']) or 'spec'}: {err['msg']}"
        for err in error.errors(include_url=False)
    )


def append_prompt(base: Optional[str], text: str) -> str:
    """The author's prompt, then the org's in a section of its own."""
    section = f"{ORG_INSTRUCTIONS_HEADING}\n\n{text.strip()}"
    return f"{base.rstrip()}\n\n{section}" if base and base.strip() else section


def locked_operations(operations: dict[str, Any], locked: Optional[set[str]]) -> list[str]:
    """The fields the operations use that the package locks, as config names."""
    if not locked:
        return []
    return sorted(to_camel(f) for f in operations if f in locked)


def layer_agent(
    base: AgentSpec, operations: dict[str, Any], locked: Optional[set[str]] = None,
    *, label: str = "overlay",
) -> AgentSpec:
    """The effective agent: `base` (the package's spec) with the overlay's
    operations (canonical, as OverlaySpec.operations() gives them) layered on.

    Raises OverlayRefused for an operation on a field the package locks, or
    an effective agent that doesn't validate."""
    refused = locked_operations(operations, locked)
    if refused:
        raise OverlayRefused(
            f"{label}: the package doesn't let {', '.join(refused)} be adapted on agent "
            f"'{base.key}'"
        )
    data = base.model_dump()
    for field, op in operations.items():
        if field not in AGENT_OVERLAY_FIELDS or op is None:
            continue
        if field in AGENT_LIST_FIELDS:
            remove = set(_normalized_refs(field, op.get("remove") or []))
            entries = [_plain(e) for e in data.get(field) or [] if ref_of(field, e) not in remove]
            for added in _normalized_entries(field, op.get("add") or []):
                ref = ref_of(field, added)
                at = next((i for i, e in enumerate(entries) if ref_of(field, e) == ref), None)
                if at is None:
                    entries.append(added)
                else:
                    entries[at] = added  # the org's entry for that reference
            data[field] = entries
        elif field in AGENT_APPEND_FIELDS:
            data[field] = append_prompt(data.get(field), op["append"])
        elif field in AGENT_SET_FIELDS:
            data[field] = op["set"]
        elif field in AGENT_REMOVE_FIELDS:
            remove = set(op.get("remove") or [])
            tools = [t for t in data.get(field) or [] if _tool_name(t) not in remove]
            data[field] = [_restricted(t, op.get("restrict") or []) for t in tools]
        elif field in AGENT_APPROVAL_FIELDS:
            data[field] = stricter_approvals(data.get(field), op)
    try:
        return AgentSpec.model_validate(data)
    except ValidationError as e:
        raise OverlayRefused(
            f"{label}: the adapted agent '{base.key}' isn't valid: {_first_error(e)}"
        ) from e


def stricter_approvals(base: Optional[dict[str, Any]], op: dict[str, Any]) -> dict[str, Any]:
    """The org's rules first (first match wins, and they only ask), then the
    package's; the default goes to "ask" when the org says so, else stays."""
    base = base or {}
    default = "ask" if op.get("default") == "ask" else base.get("default", "auto")
    return {
        "default": default,
        "rules": list(op.get("rules") or []) + list(base.get("rules") or []),
    }


def redundancies(base: AgentSpec, operations: dict[str, Any]) -> list[str]:
    """Operations that change nothing: an `add` the package ships itself,
    a `remove` of something it doesn't have."""
    found: list[str] = []
    data = base.model_dump()
    for field, op in operations.items():
        name = to_camel(field)
        if field in AGENT_LIST_FIELDS:
            entries = [_plain(e) for e in data.get(field) or []]
            refs = {ref_of(field, e) for e in entries}
            try:
                added = _normalized_entries(field, op.get("add") or [])
            except OverlayRefused:
                added = []
            for entry in added:
                if entry in entries:
                    found.append(f"{name}: the package already has '{ref_of(field, entry)}'")
            for ref in _normalized_refs(field, op.get("remove") or []):
                if ref not in refs:
                    found.append(f"{name}: the package has no '{ref}' to remove")
        elif field in AGENT_REMOVE_FIELDS:
            tools = data.get(field) or []
            names = {_tool_name(t) for t in tools}
            for ref in op.get("remove") or []:
                if ref not in names:
                    found.append(f"{name}: the package has no '{ref}' to remove")
            for restriction in op.get("restrict") or []:
                ref = restriction.get("name")
                if ref not in names or ref in (op.get("remove") or []):
                    found.append(f"{name}: the package has no '{ref}' to restrict")
                elif all(_restricted(t, [restriction]) == t for t in tools if _tool_name(t) == ref):
                    found.append(f"{name}: the package already restricts '{ref}' that way")
    return found


def conflicts(old_base: AgentSpec, new_base: AgentSpec, operations: dict[str, Any]) -> list[str]:
    """`set` fields the package changed between two versions (the three-way
    check of a package upgrade): the org's value keeps winning, but it is
    reported, naming both package values and the org's."""
    found: list[str] = []
    for field in AGENT_SET_FIELDS:
        op = operations.get(field)
        if op is None:
            continue
        before, after = getattr(old_base, field), getattr(new_base, field)
        if before != after:
            found.append(
                f"{to_camel(field)}: the package changed it from {before!r} to {after!r}; "
                f"the overlay's {op.get('set')!r} keeps winning"
            )
    return found
