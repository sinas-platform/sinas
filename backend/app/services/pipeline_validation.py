"""Save-time validation for pipeline definitions.

Shape-level rules only: step types/fields, mapping-expression compilation,
cursor/perUser/asTool constraints. Cross-resource existence (does the connector
operation / function / agent exist?) is deliberately NOT enforced here — config
apply installs resources in order and references may not exist yet; missing
targets fail at run time with a clear error, matching the rest of config apply.
"""
import re
from typing import Any, Optional

from app.core.config import settings
from app.services.pipeline_mapping import (
    root_fields,
    template_expressions,
    validate_expression,
    validate_template,
)

STEP_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]*$")
REF_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]*/[a-zA-Z_][a-zA-Z0-9_-]*$")
TABLE_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*(\.[a-zA-Z_][a-zA-Z0-9_]*)?$")

MAX_STEPS = 32

STEP_TYPES = ("connector", "function", "agent", "query", "load")

# Allowed keys per step type. `input` / `message` / `items` / `primaryKey` also
# accept their `.$` expression variant.
_COMMON_KEYS = {"name", "type", "input", "input.$", "retry"}
_ALLOWED_KEYS: dict[str, set[str]] = {
    "connector": _COMMON_KEYS | {"connector", "operation", "cursor", "allowStatuses", "paginate", "forEach"},
    "function": _COMMON_KEYS | {"function", "cursor", "forEach"},
    "agent": _COMMON_KEYS | {"agent", "message", "message.$"},
    "query": _COMMON_KEYS | {"query"},
    "load": {"name", "type", "retry", "connection", "table", "primaryKey.$", "items.$"},
}

_BACKOFFS = ("none", "linear", "exponential")

FOREACH_STEP_TYPES = ("connector", "function")
_FOREACH_KEYS = {"items.$", "maxItems", "concurrency", "distinct", "onItemError"}
_ON_ITEM_ERROR = ("fail", "skip")
# Names a forEach step adds to the context of its per-item input.
_ITEM_NAMES = {"item", "index"}


def _validate_retry(retry: Any, where: str) -> list[str]:
    if not isinstance(retry, dict):
        return [f"{where}: retry must be an object"]
    errors = []
    unknown = set(retry) - {"maxAttempts", "backoff"}
    if unknown:
        errors.append(f"{where}: unknown retry keys: {sorted(unknown)}")
    attempts = retry.get("maxAttempts", 1)
    if not isinstance(attempts, int) or not (1 <= attempts <= 10):
        errors.append(f"{where}: retry.maxAttempts must be an integer 1–10")
    if retry.get("backoff", "none") not in _BACKOFFS:
        errors.append(f"{where}: retry.backoff must be one of {_BACKOFFS}")
    return errors


def _validate_cursor(cursor: Any, where: str) -> list[str]:
    if not isinstance(cursor, dict):
        return [f"{where}: cursor must be an object"]
    errors = []
    unknown = set(cursor) - {"param", "path", "initial", "initial.$"}
    if unknown:
        errors.append(f"{where}: unknown cursor keys: {sorted(unknown)}")
    if not isinstance(cursor.get("param"), str) or not cursor.get("param"):
        errors.append(f"{where}: cursor.param is required (string)")
    if not isinstance(cursor.get("path"), str) or not cursor.get("path"):
        errors.append(f"{where}: cursor.path is required (JMESPath expression)")
    else:
        errors.extend(validate_expression(cursor["path"], f"{where}.cursor.path"))
    if "initial" in cursor and "initial.$" in cursor:
        errors.append(f"{where}: cursor has both 'initial' and 'initial.$'")
    if "initial.$" in cursor:
        errors.extend(validate_expression(cursor["initial.$"], f"{where}.cursor.initial.$"))
    return errors


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_foreach(cfg: Any, where: str) -> list[str]:
    if not isinstance(cfg, dict):
        return [f"{where}: forEach must be an object with 'items.$' and 'maxItems'"]
    errors = []
    if "forEach" in cfg:
        errors.append(f"{where}: forEach can't be nested")
    unknown = set(cfg) - _FOREACH_KEYS - {"forEach"}
    if unknown:
        errors.append(f"{where}: unknown forEach keys: {sorted(unknown)}")

    items = cfg.get("items.$")
    if not isinstance(items, str):
        errors.append(f"{where}: forEach.items.$ is required (JMESPath expression for the list)")
    else:
        errors.extend(validate_expression(items, f"{where}.forEach.items.$"))
        used = root_fields(items) & _ITEM_NAMES
        if used:
            errors.append(
                f"{where}: forEach.items.$ can't use {sorted(used)}; they exist only "
                "while each item's input is built"
            )

    cap = settings.pipeline_foreach_max_items
    if "maxItems" not in cfg:
        errors.append(f"{where}: forEach.maxItems is required (at most {cap})")
    elif not _is_int(cfg["maxItems"]) or cfg["maxItems"] < 1:
        errors.append(f"{where}: forEach.maxItems must be a positive integer")
    elif cfg["maxItems"] > cap:
        errors.append(
            f"{where}: forEach.maxItems {cfg['maxItems']} is over the limit of {cap} "
            "(PIPELINE_FOREACH_MAX_ITEMS)"
        )

    if "concurrency" in cfg:
        conc_cap = settings.pipeline_foreach_max_concurrency
        conc = cfg["concurrency"]
        if not _is_int(conc) or conc < 1:
            errors.append(f"{where}: forEach.concurrency must be a positive integer")
        elif conc > conc_cap:
            errors.append(
                f"{where}: forEach.concurrency {conc} is over the limit of {conc_cap} "
                "(PIPELINE_FOREACH_MAX_CONCURRENCY)"
            )

    if "distinct" in cfg and not isinstance(cfg["distinct"], bool):
        errors.append(f"{where}: forEach.distinct must be true or false")

    if cfg.get("onItemError", "fail") not in _ON_ITEM_ERROR:
        errors.append(f"{where}: forEach.onItemError must be one of {_ON_ITEM_ERROR}")
    return errors


def _step_expressions(step: dict[str, Any]) -> list[str]:
    """Expressions evaluated against the run context when the step's input
    (or agent message) is built."""
    exprs: list[str] = []
    if isinstance(step.get("input.$"), str):
        exprs.append(step["input.$"])
    if isinstance(step.get("input"), dict):
        exprs.extend(template_expressions(step["input"]))
    if isinstance(step.get("message.$"), str):
        exprs.append(step["message.$"])
    cursor = step.get("cursor")
    if isinstance(cursor, dict):
        for key in ("initial.$", "path"):
            if isinstance(cursor.get(key), str):
                exprs.append(cursor[key])
    # A load step's items.$ reads the run context; its primaryKey.$ is
    # evaluated per loaded item, with `item` bound, so it isn't listed.
    if step.get("type") == "load" and isinstance(step.get("items.$"), str):
        exprs.append(step["items.$"])
    return exprs


def _item_names_used(exprs: list[str]) -> set[str]:
    used: set[str] = set()
    for expr in exprs:
        used |= root_fields(expr) & _ITEM_NAMES
    return used


def _validate_step(step: Any, index: int) -> list[str]:
    where = f"steps[{index}]"
    if not isinstance(step, dict):
        return [f"{where}: step must be an object"]
    errors: list[str] = []

    name = step.get("name")
    if not isinstance(name, str) or not STEP_NAME_RE.match(name or ""):
        errors.append(f"{where}: invalid or missing step name")
    else:
        where = f"steps[{index}] ({name})"

    step_type = step.get("type")
    if step_type not in STEP_TYPES:
        errors.append(f"{where}: type must be one of {STEP_TYPES}")
        return errors

    unknown = set(step) - _ALLOWED_KEYS[step_type]
    if "forEach" in unknown:
        unknown.discard("forEach")
        errors.append(
            f"{where}: forEach is only supported on {' and '.join(FOREACH_STEP_TYPES)} steps"
        )
    if "forEach.$" in unknown:
        unknown.discard("forEach.$")
        errors.append(f"{where}: use 'forEach: {{items.$: <expression>, maxItems: N}}', not 'forEach.$'")
    if unknown:
        errors.append(f"{where}: unknown keys for type '{step_type}': {sorted(unknown)}")

    # Resource reference per type
    ref_field = {"connector": "connector", "function": "function", "agent": "agent", "query": "query"}.get(step_type)
    if ref_field:
        ref = step.get(ref_field)
        if not isinstance(ref, str) or not REF_RE.match(ref or ""):
            errors.append(f"{where}: '{ref_field}' must be a 'namespace/name' reference")

    if step_type == "connector" and (not isinstance(step.get("operation"), str) or not step.get("operation")):
        errors.append(f"{where}: 'operation' is required")

    if step_type == "connector" and "allowStatuses" in step:
        statuses = step["allowStatuses"]
        if not isinstance(statuses, list) or not all(isinstance(s, int) for s in statuses):
            errors.append(f"{where}: allowStatuses must be a list of integers")

    if step_type == "connector" and "paginate" in step:
        # Reserved for v1.1; reject now rather than silently ignoring.
        errors.append(f"{where}: 'paginate' is not supported yet")

    if step_type == "load":
        if not isinstance(step.get("connection"), str) or not step.get("connection"):
            errors.append(f"{where}: 'connection' is required")
        table = step.get("table")
        if not isinstance(table, str) or not TABLE_RE.match(table or ""):
            errors.append(f"{where}: 'table' must be a (schema-qualified) identifier")
        if not isinstance(step.get("primaryKey.$"), str):
            errors.append(f"{where}: 'primaryKey.$' is required (JMESPath over each item)")
        else:
            errors.extend(validate_expression(step["primaryKey.$"], f"{where}.primaryKey.$"))
        if not isinstance(step.get("items.$"), str):
            errors.append(f"{where}: 'items.$' is required (JMESPath expression)")
        else:
            errors.extend(validate_expression(step["items.$"], f"{where}.items.$"))

    # Mapping fields
    if "input" in step and "input.$" in step:
        errors.append(f"{where}: step has both 'input' and 'input.$'")
    if "input.$" in step:
        errors.extend(validate_expression(step["input.$"], f"{where}.input.$"))
    if "input" in step:
        if not isinstance(step["input"], dict):
            errors.append(f"{where}: 'input' must be an object (use 'input.$' for an expression)")
        else:
            errors.extend(validate_template(step["input"], f"{where}.input"))

    if step_type == "agent":
        if "message" in step and "message.$" in step:
            errors.append(f"{where}: step has both 'message' and 'message.$'")
        if "message.$" in step:
            errors.extend(validate_expression(step["message.$"], f"{where}.message.$"))
        if "message" in step and not isinstance(step["message"], str):
            errors.append(f"{where}: 'message' must be a string")

    if "cursor" in step:
        errors.extend(_validate_cursor(step["cursor"], where))

    if step_type in FOREACH_STEP_TYPES and "forEach" in step:
        errors.extend(_validate_foreach(step["forEach"], where))
        if "cursor" in step:
            errors.append(
                f"{where}: a forEach step can't declare cursor; put the cursor on the "
                "list step before it"
            )
    else:
        used = _item_names_used(_step_expressions(step))
        if used:
            errors.append(
                f"{where}: uses {sorted(used)}, which exist only inside a forEach step"
            )

    if "retry" in step:
        errors.extend(_validate_retry(step["retry"], where))

    return errors


def validate_pipeline_definition(
    steps: Any,
    *,
    per_user: Optional[dict[str, Any]] = None,
    as_tool: bool = False,
    input_schema: Optional[dict[str, Any]] = None,
    description: Optional[str] = None,
    tool_description: Optional[str] = None,
    concurrency: Optional[str] = None,
    output_mapping: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Validate a full pipeline definition. Returns a list of error strings."""
    errors: list[str] = []

    if not isinstance(steps, list) or not steps:
        return ["steps must be a non-empty list"]
    if len(steps) > MAX_STEPS:
        errors.append(f"too many steps ({len(steps)} > {MAX_STEPS})")

    names = [s.get("name") for s in steps if isinstance(s, dict)]
    dupes = {n for n in names if n and names.count(n) > 1}
    if dupes:
        errors.append(f"duplicate step names: {sorted(dupes)}")

    cursor_steps = [
        s.get("name") for s in steps
        if isinstance(s, dict) and s.get("cursor")
    ]
    if len(cursor_steps) > 1:
        errors.append(f"at most one step may declare cursor config (found: {cursor_steps})")

    for i, step in enumerate(steps):
        errors.extend(_validate_step(step, i))

    if per_user is not None:
        if not isinstance(per_user, dict):
            errors.append("perUser must be an object")
        else:
            unknown = set(per_user) - {"connector", "disableAfterFailures"}
            if unknown:
                errors.append(f"unknown perUser keys: {sorted(unknown)}")
            ref = per_user.get("connector")
            if not isinstance(ref, str) or not REF_RE.match(ref or ""):
                errors.append("perUser.connector must be a 'namespace/name' reference")
            daf = per_user.get("disableAfterFailures")
            if daf is not None and (not isinstance(daf, int) or daf < 1):
                errors.append("perUser.disableAfterFailures must be a positive integer")

    if as_tool:
        if not isinstance(input_schema, dict) or not input_schema.get("properties"):
            errors.append("asTool pipelines require an inputSchema with properties")
        if not (tool_description or description):
            errors.append("asTool pipelines require a description (or toolDescription)")

    if concurrency is not None and concurrency not in ("single", "parallel"):
        errors.append("concurrency must be 'single' or 'parallel'")

    if output_mapping is not None:
        if not isinstance(output_mapping, dict) or set(output_mapping) - {"output", "output.$"}:
            errors.append("output mapping must contain only 'output' or 'output.$'")
        elif "output" in output_mapping and "output.$" in output_mapping:
            errors.append("output mapping has both 'output' and 'output.$'")
        elif "output.$" in output_mapping:
            errors.extend(validate_expression(output_mapping["output.$"], "output.$"))
        elif "output" in output_mapping:
            errors.extend(validate_template(output_mapping["output"], "output"))
        if isinstance(output_mapping, dict):
            exprs = template_expressions(output_mapping)
            used = _item_names_used(exprs)
            if used:
                errors.append(
                    f"output uses {sorted(used)}, which exist only inside a forEach step"
                )

    return errors
