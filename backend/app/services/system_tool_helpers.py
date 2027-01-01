"""Helpers for parsing system_tools configuration on agents.

system_tools is a mixed list of strings and dicts:
  ["codeExecution", {"name": "databaseIntrospection", "connections": ["built-in"]}]

codeExecution also takes an object form, {"name": "codeExecution",
"internet": false}, which runs the agent's code in a sandbox without any
network access. The bare string keeps the sandbox's internet access.

These helpers normalize and query the list.
"""
from typing import Any, Optional


def has_system_tool(system_tools: list, tool_name: str) -> bool:
    """Check if a system tool is enabled (by name)."""
    for entry in system_tools or []:
        if isinstance(entry, str) and entry == tool_name:
            return True
        if isinstance(entry, dict) and entry.get("name") == tool_name:
            return True
    return False


def get_system_tool_config(system_tools: list, tool_name: str) -> Optional[dict[str, Any]]:
    """Get the config dict for a system tool, or None if not enabled.

    For string entries, returns an empty dict (enabled, no config).
    For dict entries, returns the full dict.
    """
    for entry in system_tools or []:
        if isinstance(entry, str) and entry == tool_name:
            return {}
        if isinstance(entry, dict) and entry.get("name") == tool_name:
            return entry
    return None


def list_enabled_tools(system_tools: list) -> list[str]:
    """Return a list of enabled tool names."""
    names = []
    for entry in system_tools or []:
        if isinstance(entry, str):
            names.append(entry)
        elif isinstance(entry, dict) and entry.get("name"):
            names.append(entry["name"])
    return names


def code_execution_internet(system_tools: list) -> bool:
    """Whether the agent's codeExecution sandbox may reach the internet.

    True unless the codeExecution entry is an object with `internet: false`
    (the bare string, or an object without the key, keep internet access).
    """
    config = get_system_tool_config(system_tools, "codeExecution")
    return not (isinstance(config, dict) and config.get("internet") is False)


def validate_system_tool_entries(entries: Any) -> list[str]:
    """Problems with a system_tools list, as messages (empty when valid).

    Checks the `internet` switch only: a boolean, on codeExecution only. A
    misspelled tool name or a stray `internet` elsewhere would otherwise
    read as "internet on" without a word.
    """
    problems: list[str] = []
    for entry in entries or []:
        if not isinstance(entry, dict) or "internet" not in entry:
            continue
        name = entry.get("name")
        if name != "codeExecution":
            problems.append(f"{name or 'an entry without a name'}: 'internet' only applies to codeExecution")
        elif not isinstance(entry["internet"], bool):
            problems.append("codeExecution: 'internet' must be true or false")
    return problems
