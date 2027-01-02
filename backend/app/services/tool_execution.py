"""Tool execution: run individual tool calls and manage approval flow."""
import json
import logging
import time
import traceback
import uuid
from datetime import datetime
from typing import Any, Optional

from opentelemetry import trace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_effective_permissions
from app.core.permissions import check_permission
from app.core.database import AsyncSessionLocal
from app.models import Agent, Chat, Message
from app.models.function import Function
from app.models.pending_approval import PendingToolApproval
from app.core.config import settings
from app.providers.attribution import new_chat_attribution
from app.models.user import User
from app.services.code_execution import execute as execute_code
from app.services.collection_tools import CollectionToolConverter
from app.services.component_tools import ComponentToolConverter
from app.services.connector_tools import ConnectorToolConverter
from app.services.execution_engine import executor as fn_executor
from app.services.function_tools import FunctionToolConverter
from app.services.config_tools import execute_config_tool, is_config_tool
from app.services.db_introspection_tools import execute_db_introspection_tool, is_db_introspection_tool
from app.services.artifact_tools import execute_artifact_tool, is_artifact_tool
from app.services.package_tools import execute_package_tool, is_package_tool
from app.services.query_tools import QueryToolConverter
from app.services.skill_tools import SkillToolConverter
from app.services.state_tools import StateTools
from app.services.queue_service import queue_service
from app.services.stream_relay import stream_relay
from app.services.template_renderer import render_template
from app.services.tool_result_store import get_tool_result, save_tool_result

logger = logging.getLogger(__name__)

# Per-tool overrides for the truncation budget, keyed by tool name. Empty by
# default; deployments or callers can register exceptions for tools whose
# results are known-large and structurally safe.
TOOL_RESULT_SIZE_OVERRIDES: dict[str, int] = {}

_TRUNCATION_SUFFIX = "\n\n[... result truncated]"


def _clean_text_cut(content: str, max_size: int) -> str:
    """Fallback: cut plain text at a whitespace boundary and mark it."""
    budget = max_size - len(_TRUNCATION_SUFFIX)
    cut = content[:budget]
    boundary = max(cut.rfind("\n"), cut.rfind(" "))
    if boundary > budget // 2:
        cut = cut[:boundary]
    return cut + _TRUNCATION_SUFFIX


def _largest_string_slot(container):
    """Find the (parent, key) of the largest string value, looking one level
    into nested dicts (a connector response's `body`). Returns (None, None)
    when there is no string worth clipping."""
    best_parent, best_key, best_len = None, None, 0
    stack = [container]
    seen_depth = {id(container): 0}
    while stack:
        node = stack.pop()
        depth = seen_depth[id(node)]
        for key, value in node.items():
            if isinstance(value, str) and len(value) > best_len:
                best_parent, best_key, best_len = node, key, len(value)
            elif isinstance(value, dict) and depth < 1:
                seen_depth[id(value)] = depth + 1
                stack.append(value)
    return best_parent, best_key


def truncate_tool_result(result_content: str, max_size: int) -> str:
    """Cap an oversized tool result without breaking its structure.

    A blind byte-slice leaves the model with unparseable JSON and no way to
    reach the remainder, so it retries the same call forever. Instead:
      - JSON arrays (bare, or the largest list inside a dict, e.g. a
        connector response's `body`) are trimmed to whole elements and a
        marker {"_truncated": true, "returned": n, "total": N} tells the
        model there is more to page through.
      - JSON objects dominated by one string (a document body) get that
        string clipped, with the same marker shape describing the clip.
      - Anything unparseable is cut at a whitespace boundary with a visible
        text suffix, as before.
    Always returns content of at most max_size characters.
    """
    if len(result_content) <= max_size:
        return result_content
    try:
        parsed = json.loads(result_content)
    except (ValueError, TypeError):
        return _clean_text_cut(result_content, max_size)

    def _fit_list(items: list, overhead_probe) -> str | None:
        """Keep a prefix of whole elements such that the rebuilt payload
        fits. Returns the serialized payload, or None if impossible."""
        total = len(items)
        kept = list(items)
        while True:
            marker = {"_truncated": True, "returned": len(kept), "total": total}
            candidate = overhead_probe(kept, marker)
            if len(candidate) <= max_size:
                return candidate
            if not kept:
                return None
            kept.pop()

    if isinstance(parsed, list):
        fitted = _fit_list(
            parsed, lambda kept, marker: json.dumps(kept + [marker])
        )
        if fitted is not None:
            return fitted
        return _clean_text_cut(result_content, max_size)

    if isinstance(parsed, dict):
        # Prefer trimming the largest list value (one level deep covers the
        # connector envelope's `body`).
        list_slots = [
            (parent, key)
            for parent in [parsed]
            + [v for v in parsed.values() if isinstance(v, dict)]
            for key, value in parent.items()
            if isinstance(value, list) and value
        ]
        if list_slots:
            parent, key = max(
                list_slots, key=lambda slot: len(json.dumps(slot[0][slot[1]]))
            )
            original = parent[key]

            def probe(kept, marker):
                parent[key] = kept
                parsed["_truncated"] = {**marker, "field": key}
                return json.dumps(parsed)

            fitted = _fit_list(original, probe)
            if fitted is not None:
                return fitted
            parent[key] = original
            parsed.pop("_truncated", None)

        s_parent, s_key = _largest_string_slot(parsed)
        if s_parent is not None:
            original_str = s_parent[s_key]
            total_len = len(original_str)
            # JSON escaping inflates the string ("\n" -> "\\n"), so converge
            # on the clip length instead of computing it once.
            clip = min(total_len, max_size)
            while clip > 0:
                s_parent[s_key] = original_str[:clip]
                parsed["_truncated"] = {
                    "_truncated": True,
                    "field": s_key,
                    "returned": clip,
                    "total": total_len,
                }
                candidate = json.dumps(parsed)
                if len(candidate) <= max_size:
                    return candidate
                clip -= max(len(candidate) - max_size, 32)
            s_parent[s_key] = original_str
            parsed.pop("_truncated", None)

    return _clean_text_cut(result_content, max_size)


def accumulate_tool_call_delta(tool_calls_list: list[dict[str, Any]], tc: dict[str, Any]) -> None:
    """Merge one streamed tool-call delta into the per-step list, in place.

    Deltas are keyed by `index` (OpenAI-style streaming); providers that omit
    it are matched by id, else appended. The id is set ONCE per slot: only the
    first delta of a call carries it, and a later delta must never replace it
    (issue #195 — a provider-side fallback id on argument fragments used to
    overwrite every call's real id with the same literal).
    """
    tc_index = tc.get("index")

    if tc_index is None and tc.get("id"):
        for idx, existing_tc in enumerate(tool_calls_list):
            if existing_tc.get("id") == tc["id"]:
                tc_index = idx
                break
        if tc_index is None:
            tc_index = len(tool_calls_list)

    if tc_index is None:
        tc_index = 0

    while len(tool_calls_list) <= tc_index:
        tool_calls_list.append(
            {
                "id": None,
                "type": "function",
                "function": {"name": "", "arguments": ""},
            }
        )

    slot = tool_calls_list[tc_index]
    if tc.get("id") and not slot.get("id"):
        slot["id"] = tc["id"]
    if tc.get("type"):
        slot["type"] = tc["type"]
    if tc.get("function", {}).get("name"):
        slot["function"]["name"] = tc["function"]["name"]
    if tc.get("function", {}).get("arguments"):
        slot["function"]["arguments"] += tc["function"]["arguments"]
    # Preserve any extra per-call fields (e.g. Gemini's thought_signature) —
    # providers can require them round-tripped in the follow-up history.
    for key, value in tc.items():
        if key in ("id", "type", "function", "index") or value is None:
            continue
        slot[key] = value
    for key, value in (tc.get("function") or {}).items():
        if key in ("name", "arguments") or value is None:
            continue
        slot["function"][key] = value


def validate_tool_calls(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate tool calls and filter out corrupted ones.

    Returns only valid tool calls. Ids are made present and unique within the
    step: a call that streamed without one (some OpenAI-compatible gateways
    never send ids) gets `call_<position>`, and a duplicate gets a positional
    suffix. Every tool result is matched to its call by this id, so two calls
    sharing one would make the second result unanswerable at the provider
    (issue #195) and overwrite the first in the results cache.
    """
    if not tool_calls:
        return []

    seen_ids: set[str] = set()
    valid_tool_calls = []
    for position, tc in enumerate(tool_calls):
        try:
            if not tc.get("function", {}).get("name"):
                print(f"\u26a0\ufe0f Skipping tool call without name: {tc}")
                continue
            if not tc.get("id"):
                tc["id"] = f"call_{position}"
            if tc["id"] in seen_ids:
                original = tc["id"]
                renamed = f"{original}_{position}"
                while renamed in seen_ids:  # the suffixed form can itself be taken
                    renamed += "_"
                print(f"\u26a0\ufe0f Duplicate tool call id {original!r} in one step; renamed to {renamed!r}")
                tc["id"] = renamed
            seen_ids.add(tc["id"])

            # Validate arguments is valid JSON
            args_str = tc.get("function", {}).get("arguments", "")
            if args_str:
                json.loads(args_str)  # This will raise if invalid

            valid_tool_calls.append(tc)
        except json.JSONDecodeError as e:
            print(f"\u26a0\ufe0f Invalid tool call arguments JSON: {e}")
            print(f"   Tool call: {tc.get('function', {}).get('name')}")
            print(f"   Arguments: {repr(args_str[:200])}")
            # Skip this tool call - don't add to valid list
            continue
        except Exception as e:
            print(f"\u26a0\ufe0f Error validating tool call: {e}")
            continue

    return valid_tool_calls


def is_sequential_tool(tool_name: str) -> bool:
    """Check if a tool must be executed sequentially (not parallelizable)."""
    if tool_name in ("continue_execution", "execute_code"):
        return True
    # Package management tools mutate global state — always sequential
    if is_package_tool(tool_name):
        return True
    # Two calls changing one artifact must not interleave
    if is_artifact_tool(tool_name):
        return True
    return False


def safe_parse_arguments(arguments: Any) -> dict:
    """Safely parse tool call arguments to a dict."""
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str) and arguments.strip():
        try:
            return json.loads(arguments)
        except (json.JSONDecodeError, ValueError):
            pass
    return {}


def tool_name_to_status_key(tool_name: str) -> str:
    """Convert LLM tool name to status_templates lookup key.

    LLM tool names -> prefixed keys:
      "default__search_web"                -> "function:default/search_web"
      "call_agent_support__helper"         -> "agent:support/helper"
      "query_analytics__daily_report"      -> "query:analytics/daily_report"
      "search_collection_docs__manuals"    -> "collection:docs/manuals"
      "get_file_docs__manuals"             -> "collection:docs/manuals"
      "get_skill_default__tone"            -> "skill:default/tone"
      "show_component_ui__chart"           -> "component:ui/chart"
      "mcp_tools__github__create_issue"    -> "mcp:tools/github/create_issue"
      "save_state"                         -> "state:save_state"
    """
    if tool_name.startswith("mcp_"):
        return "mcp:" + tool_name[len("mcp_"):].replace("__", "/", 2)
    if tool_name.startswith("call_agent_"):
        return "agent:" + tool_name[len("call_agent_"):].replace("__", "/", 1)
    if tool_name.startswith("get_skill_"):
        return "skill:" + tool_name[len("get_skill_"):].replace("__", "/", 1)
    if tool_name.startswith("query_"):
        return "query:" + tool_name[len("query_"):].replace("__", "/", 1)
    if tool_name.startswith("pipeline_"):
        return "pipeline:" + tool_name[len("pipeline_"):].replace("__", "/", 1)
    if tool_name.startswith("search_collection_"):
        return "collection:" + tool_name[len("search_collection_"):].replace("__", "/", 1)
    if tool_name.startswith("get_file_"):
        return "collection:" + tool_name[len("get_file_"):].replace("__", "/", 1)
    if tool_name.startswith("write_file_"):
        return "collection:" + tool_name[len("write_file_"):].replace("__", "/", 1)
    if tool_name.startswith("edit_file_"):
        return "collection:" + tool_name[len("edit_file_"):].replace("__", "/", 1)
    if tool_name.startswith("delete_file_"):
        return "collection:" + tool_name[len("delete_file_"):].replace("__", "/", 1)
    if tool_name.startswith("show_component_"):
        return "component:" + tool_name[len("show_component_"):].replace("__", "/", 1)
    if tool_name in ("save_state", "retrieve_state", "update_state", "delete_state", "list_state_keys"):
        return f"state:{tool_name}"
    # Default: function
    return "function:" + tool_name.replace("__", "/", 1)


def build_tool_status(tool_name: str, arguments: dict, status_templates: dict[str, str]) -> str:
    """Build human-readable status for a tool call.

    Looks up status_templates by type-prefixed key (e.g. "function:web/search").
    Falls back to humanized tool name.
    """
    key = tool_name_to_status_key(tool_name)
    template = status_templates.get(key)
    if not template and key.startswith("mcp:"):
        # MCP tools are discovered at chat time, so a template is also
        # accepted per server: "mcp:<ns>/<server>/*".
        template = status_templates.get(key.rsplit("/", 1)[0] + "/*")
    if template:
        try:
            return render_template(template, arguments)
        except Exception:
            pass

    # Fallback: humanize by tool type
    if key.startswith("agent:"):
        return f"Calling {key[6:]}"
    if key.startswith("skill:"):
        return f"Loading skill {key[6:]}"
    if key.startswith("query:"):
        ref = key[6:]
        return f"Running query {ref.split('/')[-1].replace('_', ' ')}"
    if key.startswith("pipeline:"):
        ref = key[9:]
        return f"Running pipeline {ref.split('/')[-1].replace('_', ' ')}"
    if key.startswith("collection:"):
        if tool_name.startswith("write_file_"):
            return "Writing file"
        if tool_name.startswith("edit_file_"):
            return "Editing file"
        if tool_name.startswith("delete_file_"):
            return "Deleting file"
        if tool_name.startswith("get_file_"):
            return "Reading file"
        return "Searching files"
    if key.startswith("component:"):
        return f"Rendering {key[10:]}"
    if key.startswith("mcp:"):
        return f"Calling {key[4:].split('/')[-1].replace('_', ' ')}"
    if key.startswith("state:"):
        verb = tool_name.split("_")[0].capitalize()
        return f"{verb} state"
    # function:ns/name
    ref = key[9:]  # strip "function:"
    return f"Running {ref.split('/')[-1].replace('_', ' ')}"


async def resolve_tool_approval_actions(
    db: AsyncSession,
    tool_calls: list[dict[str, Any]],
    chat_id: str,
    tools: Optional[list[dict[str, Any]]] = None,
    call_verdicts: Optional[Any] = None,
) -> dict[str, str]:
    """{tool_call_id: "auto" | "ask"} for one round, by the same rule as
    check_approval_requirements (agent rules and session grants over the
    intrinsic requires_approval flags) — without creating approval rows.
    The non-streaming send uses it: it cannot park on an approval, so it
    refuses a call the rules would ask about and runs one they allow."""
    from app.services import approval_rules

    tool_approvals = None
    chat = await db.get(Chat, chat_id)
    if chat and chat.agent_id:
        agent = await db.get(Agent, chat.agent_id)
        tool_approvals = agent.tool_approvals if agent else None
    session_grants = await approval_rules.get_session_grants(chat_id)
    tool_meta_map = {
        t["function"]["name"]: t["function"].get("_metadata", {})
        for t in tools or []
        if t.get("function", {}).get("name")
    }
    actions: dict[str, str] = {}
    for tool_call in tool_calls:
        tool_name = tool_call["function"]["name"]
        meta = tool_meta_map.get(tool_name, {})
        if meta.get("system_tool"):
            intrinsic_ask = bool(meta.get("requires_approval"))
        elif meta.get("namespace") and meta.get("name"):
            function = await Function.get_by_name(db, meta["namespace"], meta["name"])
            intrinsic_ask = bool(function and function.requires_approval)
        else:
            intrinsic_ask = False
        action = approval_rules.resolve_action(
            tool_approvals, tool_name, intrinsic_ask, session_grants
        )
        if call_verdicts is not None:
            # on_tool_call hooks: a blocked call doesn't run (nothing to
            # ask); one a hook asks about is asked, whatever the rules say.
            if tool_call["id"] in call_verdicts.blocked:
                action = approval_rules.AUTO
            elif tool_call["id"] in call_verdicts.asked:
                action = approval_rules.ASK
        actions[tool_call["id"]] = action
    return actions


async def check_approval_requirements(
    db: AsyncSession,
    tool_calls: list[dict[str, Any]],
    chat_id: str,
    user_id: str,
    message_id: str,
    messages: list[dict[str, Any]],
    provider: Optional[str],
    model: Optional[str],
    temperature: float,
    max_tokens: Optional[int],
    tools: Optional[list[dict[str, Any]]] = None,
    call_verdicts: Optional[Any] = None,
) -> list[dict[str, Any]]:
    """Check which tool calls require user approval before execution.

    Applies the agent's tool-approval rules and the chat's session grants on
    top of the intrinsic requires_approval flags; creates a
    PendingToolApproval record per asked call.

    `call_verdicts` (hook_service.CallVerdicts): what the agent's
    on_tool_call hooks decided, before this. A blocked call is never asked
    about (it doesn't run); a call a hook asks about is asked even where
    the rules say auto (never the other way round), with the hook's reason.
    Both travel with the round's context, so the resume answers a blocked
    call with its notice.

    Returns:
        One {tool_call_id, function_namespace, function_name, arguments}
        entry per call that needs approval (empty list: run everything).
    """
    from app.core.auth import current_api_key_id as _current_api_key_id
    from app.services import approval_rules

    asked: list[dict[str, Any]] = []

    # Agent tool-approval rules (permission modes) + the user's per-chat
    # "always allow" grants — both consulted per call below, layered over
    # the intrinsic requires_approval flags.
    tool_approvals = None
    chat = await db.get(Chat, chat_id)
    if chat and chat.agent_id:
        agent = await db.get(Agent, chat.agent_id)
        tool_approvals = agent.tool_approvals if agent else None
    session_grants = await approval_rules.get_session_grants(chat_id)

    # Build tool name → metadata lookup from tools list
    tool_meta_map = {}
    if tools:
        for t in tools:
            fn = t.get("function", {})
            if fn.get("name") and fn.get("_metadata"):
                tool_meta_map[fn["name"]] = fn["_metadata"]

    blocked = dict(call_verdicts.blocked) if call_verdicts is not None else {}
    hook_asks = dict(call_verdicts.asked) if call_verdicts is not None else {}

    for tool_call in tool_calls:
        tool_name = tool_call["function"]["name"]
        arguments_str = tool_call["function"]["arguments"]
        if tool_call.get("id") in blocked:
            continue

        meta = tool_meta_map.get(tool_name, {})
        namespace: Optional[str] = None
        name: Optional[str] = None
        intrinsic_ask = False

        if meta.get("system_tool"):
            # Sinas built-in system tool (e.g. package management).
            # Approval requirement comes directly from the tool definition's
            # _metadata.requires_approval flag.
            intrinsic_ask = bool(meta.get("requires_approval"))
            namespace = "sinas"
            name = tool_name
        elif meta.get("namespace") and meta.get("name"):
            # Regular user-defined function tool
            namespace = meta["namespace"]
            name = meta["name"]
            function = await Function.get_by_name(db, namespace, name)
            intrinsic_ask = bool(function and function.requires_approval)
        else:
            # Any other tool kind (collections, workbench, connectors,
            # pipelines, delegation…): no intrinsic flag, but agent rules
            # can still gate it.
            namespace = "tool"
            name = tool_name

        if (
            approval_rules.resolve_action(
                tool_approvals, tool_name, intrinsic_ask, session_grants
            )
            != approval_rules.ASK
            and tool_call.get("id") not in hook_asks
        ):
            continue

        # This tool requires approval
        # Parse arguments safely - handle empty strings
        parsed_args = arguments_str
        if isinstance(arguments_str, str):
            parsed_args = json.loads(arguments_str) if arguments_str.strip() else {}
        asked.append({
            "tool_call_id": tool_call["id"],
            "function_namespace": namespace,
            "function_name": name,
            "arguments": parsed_args,
            "reason": hook_asks.get(tool_call["id"]),
        })

        # Create PendingToolApproval record
        from app.services.deferred_completions import deadline_from_now

        approval_deadline = deadline_from_now(settings.tool_approval_timeout_seconds)
        pending_approval = PendingToolApproval(
            chat_id=chat_id,
            message_id=message_id,
            user_id=user_id,
            tool_call_id=tool_call["id"],
            function_namespace=namespace,
            function_name=name,
            arguments=parsed_args,
            expires_at=(
                datetime.fromisoformat(approval_deadline) if approval_deadline else None
            ),
            all_tool_calls=tool_calls,
            conversation_context={
                "provider": provider,
                "model": model,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "messages": messages,
                "tools": tools,
                # The key the round ran under: a resume the expiry sweep
                # queues acts through it, never through the owner's wider
                # access (the endpoint's resume acts through the approver's).
                "api_key_id": _current_api_key_id(),
                # on_tool_call verdicts: why a hook asked (shown with the
                # approval), and the calls it blocked (answered with their
                # notice when the round resumes, never run).
                "ask_reasons": {k: v for k, v in hook_asks.items() if v},
                "blocked_tool_calls": blocked,
            },
        )
        db.add(pending_approval)

    if asked:
        await db.commit()

    return asked


async def prepare_agent_delegation(
    db: AsyncSession,
    user_id: str,
    agent_id_str: str,
    arguments: dict[str, Any],
    parent_chat_id: Optional[Any] = None,
) -> dict[str, Any]:
    """Resolve a `call_agent_*` target and create (or load) its sub-chat.

    A new sub-chat inherits the parent chat's attribution snapshot, so the
    sub-agent's calls are attributed as the parent's are, and the parent's
    run provider credentials (new or resumed sub-chat alike).

    Everything `execute_agent_tool` does before enqueueing — shared with the
    suspend-on-delegate path in message_service (issue #90), which enqueues
    the child itself and ends the parent job instead of blocking.

    Returns {"error": ...} on failure, else
    {"agent": Agent, "sub_chat": Chat, "content": str, "depth": int}.
    """
    if not agent_id_str:
        return {"error": "Agent ID not provided"}

    result = await db.execute(select(Agent).where(Agent.id == agent_id_str))
    agent = result.scalar_one_or_none()

    if not agent:
        return {"error": f"Agent not found: {agent_id_str}"}

    # Bound delegation chains (issue #90) — reject before spending a sub-chat.
    from app.services.delegation import child_depth_or_error

    child_depth, depth_error = child_depth_or_error()
    if depth_error:
        return {"error": depth_error}

    # A request-only provider credential can't follow the work to a worker.
    from app.services.provider_credentials import refuse_request_credential_handoff

    handoff_problem = await refuse_request_credential_handoff(db, agent)
    if handoff_problem:
        return {"error": "Provider credential can't be delegated", "message": handoff_problem}

    # Check user has permission to use this sub-agent
    user_permissions = await get_effective_permissions(db, user_id)
    agent_perm = f"sinas.agents/{agent.namespace}/{agent.name}.chat:all"
    if not check_permission(user_permissions, agent_perm):
        return {
            "error": "Permission denied",
            "message": f"You don't have permission to use agent '{agent.namespace}/{agent.name}'.",
        }

    # Prepare input data for the agent
    # Filter out internal _* parameters and extract prompt
    user_arguments = {k: v for k, v in arguments.items() if not k.startswith("_")}
    content = user_arguments.pop("prompt", "")
    input_data = user_arguments  # Remaining args become input variables

    # Resume existing chat or create a new one
    resume_chat_id = arguments.get("_chat_id")
    if resume_chat_id:
        # Verify the chat exists, belongs to this user and agent
        result = await db.execute(
            select(Chat).where(
                Chat.id == resume_chat_id,
                Chat.user_id == user_id,
                Chat.agent_id == agent_id_str,
            )
        )
        sub_chat = result.scalar_one_or_none()
        if not sub_chat:
            return {"error": f"Chat {resume_chat_id} not found or does not belong to this agent"}
        logger.info(f"Resuming sub-agent chat {sub_chat.id} with {agent.namespace}/{agent.name}")
    else:
        # Create sub-chat using our own db session (not the parent's)
        # to avoid cross-session issues with the parent MessageService.
        sub_chat = Chat(
            user_id=user_id,
            agent_id=str(agent.id),
            agent_namespace=agent.namespace,
            agent_name=agent.name,
            title=f"Sub-chat: {agent.name}",
            chat_metadata={"agent_input": input_data} if input_data else None,
            attribution=await new_chat_attribution(db, user_id, parent_chat_id=parent_chat_id),
        )
        db.add(sub_chat)
        await db.flush()

    # The parent's run credentials go with the work it delegates: the
    # sub-agent's calls present what the parent's do, also on a resumed
    # sub-chat (the parent's current ones, replacing older copies).
    if parent_chat_id:
        from app.services.provider_credentials import inherit

        await inherit(db, parent_chat_id, sub_chat.id)
    await db.commit()
    await db.refresh(sub_chat)

    return {"agent": agent, "sub_chat": sub_chat, "content": content, "depth": child_depth}


async def execute_agent_tool(
    db: AsyncSession,
    chat: Chat,
    user_id: str,
    user_token: str,
    agent_id_str: str,
    arguments: dict[str, Any],
    create_chat_with_agent_fn,
) -> dict[str, Any]:
    """Execute an agent tool call by creating or resuming a chat."""
    from app.core.telemetry import get_tracer, mark_error, otel_attr, record_error
    _agent_tracer = get_tracer()

    try:
        prep = await prepare_agent_delegation(
            db, user_id, agent_id_str, arguments, parent_chat_id=chat.id if chat else None
        )
        if "error" in prep:
            return prep
        agent = prep["agent"]
        sub_chat = prep["sub_chat"]
        content = prep["content"]
        child_depth = prep["depth"]

        # Route agent-to-agent calls through the queue so each sub-agent
        # runs in its own worker — enables agent swarms without recursive blocking.
        channel_id = str(uuid.uuid4())
        _delegate_span = _agent_tracer.start_span("agent.delegate", attributes={
            "agent.target": f"{agent.namespace}/{agent.name}",
            "agent.chat_id": str(sub_chat.id),
            otel_attr("span_type"): "tool",
            otel_attr("input"): content if isinstance(content, str) else json.dumps(content, default=str),
            otel_attr("thread_id"): str(chat.id),
            otel_attr("user_id"): user_id,
            otel_attr("labels"): json.dumps([f"agent:{agent.namespace}/{agent.name}"]),
        })

        # Enqueued from inside the delegate span, so the sub-agent's job (in
        # its worker) is recorded as a child of this call.
        with trace.use_span(
            _delegate_span, end_on_exit=False, record_exception=False, set_status_on_exception=False
        ):
            await queue_service.enqueue_agent_message(
                chat_id=str(sub_chat.id),
                user_id=user_id,
                user_token=user_token,
                content=content,
                channel_id=channel_id,
                agent=f"{agent.namespace}/{agent.name}",
                depth=child_depth,
            )

        # Wait for the sub-agent to finish by reading the Redis stream.
        # Use a longer timeout than the default SUBSCRIBE_WAIT_TIMEOUT since
        # agent-to-agent calls can take minutes (the sub-agent may itself be
        # making tool calls, calling other agents, etc.). NOTE: this "block"
        # mode holds the parent's worker slot for the whole wait; see
        # settings.agent_delegate_mode and issue #90.
        final_content = ""
        got_terminal = False
        async for event in stream_relay.subscribe(
            channel_id, timeout=settings.agent_delegate_timeout
        ):
            if event.get("content"):
                final_content += event["content"]
            if event.get("type") in ("done", "error"):
                got_terminal = True
                if event.get("type") == "error":
                    mark_error(_delegate_span, str(event.get("error") or "Sub-agent failed"), "sub_agent_error")
                    _delegate_span.end()
                    failure = {
                        "agent_name": agent.name,
                        "error": event.get("error", "Sub-agent failed"),
                        "chat_id": str(sub_chat.id),
                    }
                    if event.get("code"):
                        # The error envelope (budget_exceeded, rate_limited,
                        # provider_unavailable, ...): lets the parent model
                        # tell a retryable failure from a final one.
                        failure["error_code"] = event["code"]
                        for key in ("retryable", "upstream_status"):
                            if event.get(key) is not None:
                                failure[key] = event[key]
                    return failure
                break

        if not got_terminal:
            logger.error(
                f"Agent-to-agent stream timed out: {agent.namespace}/{agent.name} "
                f"(channel={channel_id}, chat={sub_chat.id})"
            )
            mark_error(_delegate_span, "Sub-agent did not respond in time", "timeout")
            _delegate_span.end()
            return {
                "agent_name": agent.name,
                "error": "Sub-agent did not respond in time",
                "chat_id": str(sub_chat.id),
            }

        _delegate_span.set_attribute(otel_attr("output"), final_content or "")
        _delegate_span.end()
        return {
            "agent_name": agent.name,
            "response": final_content,
            "chat_id": str(sub_chat.id),
        }

    except Exception as e:
        # agent_id_str, not tool_name: tool_name is not in scope here, and the
        # NameError it raised replaced the real exception in the returned
        # error, hiding every delegation failure cause from the caller.
        logger.error(f"Failed to execute agent tool {agent_id_str}: {e}")
        logger.debug("Delegation failure traceback:\n%s", traceback.format_exc())
        try:
            if _delegate_span.is_recording():
                record_error(_delegate_span, e)
                _delegate_span.end()
        except (NameError, Exception):
            pass
        return {"error": str(e)}


def _tool_error(result_content: Any) -> Optional[str]:
    """The error a tool returned (`{"error": ...}`), if it returned one."""
    if not isinstance(result_content, str) or '"error"' not in result_content:
        return None
    try:
        parsed = json.loads(result_content)
    except ValueError:
        return None
    if isinstance(parsed, dict) and parsed.get("error"):
        return str(parsed["error"])
    return None


async def _chat_agent_list(db: AsyncSession, chat: Optional[Chat], field: str) -> list[Any]:
    """One of the chat agent's enabled_* lists as of now ([] without an
    agent: nothing is enabled), to check a call against."""
    if chat is None or not chat.agent_id:
        return []
    agent = await db.get(Agent, chat.agent_id)
    return list(getattr(agent, field, None) or []) if agent else []


async def execute_single_tool(
    tool_call: dict[str, Any],
    chat_id: str,
    user_id: str,
    user_token: str,
    tools: list[dict[str, Any]],
    *args: Any,
    **kwargs: Any,
) -> tuple[str, str, str]:
    """Execute a single tool call (`_execute_single_tool`) as a `tool.call`
    span: a tool that raises, or returns an error, marks it failed."""
    from app.core.telemetry import get_tracer, mark_error, otel_attr

    function = tool_call.get("function") or {}
    tool_name = function.get("name", "")
    arguments = function.get("arguments", "")
    with get_tracer().start_as_current_span(
        "tool.call",
        attributes={
            "gen_ai.tool.name": tool_name,
            "gen_ai.tool.call.id": str(tool_call.get("id", "")),
            otel_attr("span_type"): "tool",
            otel_attr("input"): arguments if isinstance(arguments, str) else json.dumps(arguments, default=str),
            otel_attr("thread_id"): str(chat_id),
            otel_attr("user_id"): str(user_id),
        },
    ) as span:
        result = await _execute_single_tool(tool_call, chat_id, user_id, user_token, tools, *args, **kwargs)
        if span.is_recording():
            content = result[2]
            span.set_attribute(otel_attr("output"), content[:10000] if isinstance(content, str) else "")
            error = _tool_error(content)
            status = getattr(span, "status", None)
            if error and not (status is not None and status.status_code == trace.StatusCode.ERROR):
                mark_error(span, error, "tool_error")
        return result


async def _execute_single_tool(
    tool_call: dict[str, Any],
    chat_id: str,
    user_id: str,
    user_token: str,
    tools: list[dict[str, Any]],
    function_converter: FunctionToolConverter,
    query_converter: QueryToolConverter,
    skill_converter: SkillToolConverter,
    component_converter: ComponentToolConverter,
    collection_converter: CollectionToolConverter,
    create_chat_with_agent_fn,
) -> tuple[str, str, str]:
    """Execute a single tool call. Uses its own DB session for parallel safety.

    Returns:
        Tuple of (tool_call_id, tool_name, result_content)
    """
    tool_name = tool_call["function"]["name"]
    print(f"🔧 execute_single_tool called: {tool_name}")
    arguments_str = tool_call["function"]["arguments"]

    # Handle arguments parsing
    try:
        if isinstance(arguments_str, str):
            arguments = json.loads(arguments_str) if arguments_str.strip() else {}
        else:
            arguments = arguments_str
    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse tool arguments for {tool_name}: {e}")
        result_content = json.dumps({
            "error": f"Invalid JSON arguments: {str(e)}",
            "raw_arguments": arguments_str[:200] if isinstance(arguments_str, str) else str(arguments_str)[:200]
        })
        return (tool_call["id"], tool_name, result_content)

    # Execute tool with its own session
    try:
        async with AsyncSessionLocal() as db:
            # Get chat for context
            result_chat = await db.execute(select(Chat).where(Chat.id == chat_id))
            chat = result_chat.scalar_one_or_none()

            # Workbench file references: {"$workbench": "path"} parameter
            # values are replaced by the file's content before dispatch, so
            # content never has to travel through the model. A failed
            # reference fails the whole call — the sentinel must not leak
            # through to the tool as literal arguments.
            from app.services import workbench_refs

            if workbench_refs.contains_reference(arguments):
                try:
                    arguments = await workbench_refs.resolve_references(
                        db, chat, user_id, arguments
                    )
                except workbench_refs.ReferenceError_ as e:
                    return (tool_call["id"], tool_name, json.dumps({"error": str(e)}))

            # Look up tool metadata from the tools list (set during tool discovery)
            tool_metadata = {}
            tool_found_in_list = False
            for tool in tools:
                if tool.get("function", {}).get("name") == tool_name:
                    tool_metadata = tool.get("function", {}).get("_metadata", {})
                    tool_found_in_list = True
                    break

            # Metering (§2a leaf-only rule): branches that recurse into a leaf
            # chokepoint — code-exec, sub-agent, pipeline, query, function —
            # are counted there; every other branch counts as one TOOL op
            # after dispatch. This keeps "agent turn calling 3 functions" =
            # 1 agent + 3 function, never double-counted.
            counted_at_leaf = False

            # Built-in tools (no metadata needed)
            if tool_name in ("save_state", "retrieve_state", "update_state", "delete_state", "list_state_keys"):
                result = await StateTools.execute_tool(
                    db=db,
                    tool_name=tool_name,
                    arguments=arguments,
                    user_id=user_id,
                    chat_id=str(chat_id),
                    agent_id=str(chat.agent_id) if chat and chat.agent_id else None,
                )
            elif tool_name == "retrieve_tool_result":
                from app.services.tool_result_store import list_chat_tool_call_ids

                requested_id = arguments.get("tool_call_id", "")
                stored = await get_tool_result(
                    db=db,
                    tool_call_id=requested_id,
                    user_id=user_id,
                    chat_id=chat_id,
                )
                if stored:
                    result = stored
                    # The messages row holds the clipped inline copy. If the
                    # excess was spilled to the workbench (#180), serve the
                    # full copy — that is what the agent came back for.
                    retrieve_limit = TOOL_RESULT_SIZE_OVERRIDES.get(
                        "retrieve_tool_result", settings.tool_result_context_max_size
                    )
                    # Follow the pointer in the chat that produced the result
                    # (a cross-chat lookup through the cache): the spill is in
                    # that chat's workbench. Ownership is checked there.
                    source_chat = chat
                    source_chat_id = stored.get("chat_id")
                    if source_chat_id and (chat is None or source_chat_id != str(chat.id)):
                        try:
                            source_chat = await db.get(Chat, uuid.UUID(source_chat_id))
                        except (ValueError, TypeError):
                            source_chat = None
                    full = await workbench_refs.load_spilled_result(
                        db, source_chat, user_id, stored.get("result"), retrieve_limit
                    )
                    if full and "result" in full:
                        result = {
                            **stored,
                            "result": full["result"],
                            "source": "workbench",
                            "workbench_file": full["path"],
                        }
                    elif full:
                        readable_path = full["path"]
                        if source_chat is not chat and chat is not None:
                            # The caller can only read its own workbench: give
                            # it a copy there, or the pointer is useless.
                            readable_path = await workbench_refs.copy_spilled_result(
                                db, source_chat, chat, user_id, full["path"]
                            )
                        if readable_path:
                            result = {
                                **stored,
                                "workbench_file": readable_path,
                                "note": (
                                    f"The full result is larger than this tool can "
                                    f"return inline; read '{readable_path}' with "
                                    "workbench_read (offset/limit) or process it "
                                    "with code execution."
                                ),
                            }
                        else:
                            result = {
                                **stored,
                                "note": (
                                    "The full result lives in another chat's workbench "
                                    "and is too large to return inline or copy here; "
                                    "only its clipped copy is available."
                                ),
                            }
                else:
                    # Help the agent self-correct instead of giving up. Most
                    # "not found" hits are hallucinated ids — surface the
                    # actual ids available so it picks a real one (or stops).
                    available = (
                        await list_chat_tool_call_ids(db, str(chat_id))
                        if chat_id else []
                    )
                    result = {
                        "error": (
                            f"No tool result found for tool_call_id "
                            f"'{requested_id}' in this chat. Do not invent "
                            "tool_call_ids — only use values you saw in a "
                            "prior compacted reference like "
                            "'[Result from X (tool_call_id: Y). Use "
                            "retrieve_tool_result(\"Y\")…]'. If you don't "
                            "see such a reference, the result is still inline "
                            "in the conversation; just re-read it from there."
                        ),
                        "requested_tool_call_id": requested_id,
                        "available_tool_call_ids": available,
                    }

            elif tool_name == "ask_user":
                # Deferred tool: every chat tool round splits it off and
                # suspends on it before execution (message_service), queued
                # or inline. Only a caller outside a chat tool round gets
                # here, and it has no conversation to pause.
                result = {
                    "error": (
                        "ask_user can only be used in a chat turn, where the "
                        "conversation can wait for the answer. Answer with "
                        "the information you have."
                    )
                }
            elif tool_name == "continue_execution":
                result = await fn_executor.resume_execution(
                    execution_id=arguments["execution_id"],
                    resume_value=arguments["input"],
                )
            elif tool_name == "execute_code":
                counted_at_leaf = True  # metered in code_execution.execute()
                start_time = time.time()
                result = await execute_code(
                    code=arguments.get("code", ""),
                    user_id=user_id,
                    chat_id=str(chat_id),
                )
                logger.debug(f"Code execution completed in {time.time() - start_time:.3f}s")

            elif is_artifact_tool(tool_name):
                start_time = time.time()
                chat_agent = None
                if chat and chat.agent_id:
                    chat_agent = (
                        await db.execute(select(Agent).where(Agent.id == chat.agent_id))
                    ).scalar_one_or_none()
                result = await execute_artifact_tool(
                    db=db,
                    tool_name=tool_name,
                    arguments=arguments,
                    user_id=user_id,
                    permissions=await get_effective_permissions(db, user_id),
                    agent=chat_agent,
                )
                logger.debug(f"Artifact tool completed in {time.time() - start_time:.3f}s: {tool_name}")
            elif is_package_tool(tool_name):
                start_time = time.time()
                # Load the calling agent's system_tools and the user's permissions
                agent_system_tools: list[str] = []
                if chat and chat.agent_id:
                    result_agent = await db.execute(
                        select(Agent).where(Agent.id == chat.agent_id)
                    )
                    chat_agent = result_agent.scalar_one_or_none()
                    if chat_agent:
                        agent_system_tools = chat_agent.system_tools or []

                user_permissions = await get_effective_permissions(db, user_id)

                result = await execute_package_tool(
                    db=db,
                    tool_name=tool_name,
                    arguments=arguments,
                    user_id=user_id,
                    permissions=user_permissions,
                    agent_system_tools=agent_system_tools,
                )
                logger.debug(f"Package tool completed in {time.time() - start_time:.3f}s: {tool_name}")

            elif is_config_tool(tool_name):
                start_time = time.time()
                agent_system_tools: list[str] = []
                if chat and chat.agent_id:
                    result_agent = await db.execute(
                        select(Agent).where(Agent.id == chat.agent_id)
                    )
                    chat_agent = result_agent.scalar_one_or_none()
                    if chat_agent:
                        agent_system_tools = chat_agent.system_tools or []

                result = await execute_config_tool(
                    db=db,
                    tool_name=tool_name,
                    arguments=arguments,
                    agent_system_tools=agent_system_tools,
                )
                logger.debug(f"Config tool completed in {time.time() - start_time:.3f}s: {tool_name}")

            elif is_db_introspection_tool(tool_name):
                start_time = time.time()
                agent_system_tools: list = []
                if chat and chat.agent_id:
                    result_agent = await db.execute(
                        select(Agent).where(Agent.id == chat.agent_id)
                    )
                    chat_agent = result_agent.scalar_one_or_none()
                    if chat_agent:
                        agent_system_tools = chat_agent.system_tools or []

                result = await execute_db_introspection_tool(
                    db=db,
                    tool_name=tool_name,
                    arguments=arguments,
                    agent_system_tools=agent_system_tools,
                )
                logger.debug(f"DB introspection tool completed in {time.time() - start_time:.3f}s: {tool_name}")

            # Metadata-driven tools — identity comes from _metadata, not tool name parsing
            elif tool_metadata.get("agent_id"):
                counted_at_leaf = True  # sub-agent metered in message_service
                result = await execute_agent_tool(
                    db=db,
                    chat=chat,
                    user_id=user_id,
                    user_token=user_token,
                    agent_id_str=tool_metadata["agent_id"],
                    arguments=arguments,
                    create_chat_with_agent_fn=create_chat_with_agent_fn,
                )
            elif tool_metadata.get("tool_type") == "mcp_task":
                from app.services.mcp_tasks import execute_tool as execute_mcp_task_tool

                result = await execute_mcp_task_tool(
                    db=db, chat=chat, user_id=user_id, tool_name=tool_name, arguments=arguments,
                )
            elif tool_metadata.get("tool_type") == "background":
                from app.services.chat_wakeups import execute_background_tool

                result = await execute_background_tool(
                    db=db, chat=chat, user_id=user_id, tool_name=tool_name, arguments=arguments,
                )
            elif tool_metadata.get("tool_type", "").startswith("workbench_"):
                start_time = time.time()
                from app.services.workbench import WorkbenchTools

                result = await WorkbenchTools().execute_tool(
                    db=db,
                    chat=chat,
                    user_id=user_id,
                    tool_name=tool_name,
                    arguments=arguments,
                )
                logger.debug(f"Workbench tool completed in {time.time() - start_time:.3f}s: {tool_name}")
            elif tool_metadata.get("tool_type", "").startswith("collection_"):
                start_time = time.time()
                result = await collection_converter.execute_tool(
                    db=db,
                    tool_name=tool_name,
                    arguments=arguments,
                    user_id=user_id,
                    metadata=tool_metadata,
                    agent_id=str(chat.agent_id) if chat and chat.agent_id else None,
                )
                logger.debug(f"Collection tool completed in {time.time() - start_time:.3f}s: {tool_name}")
            elif tool_metadata.get("type") == "pipeline":
                counted_at_leaf = True  # pipeline steps meter at their leaves
                start_time = time.time()
                from app.services.pipeline_tools import PipelineToolConverter

                enabled_pipeline_list = []
                if chat and chat.agent_id:
                    result_agent = await db.execute(
                        select(Agent).where(Agent.id == chat.agent_id)
                    )
                    chat_agent = result_agent.scalar_one_or_none()
                    if chat_agent:
                        enabled_pipeline_list = chat_agent.enabled_pipelines or []

                result = await PipelineToolConverter().execute_pipeline_tool(
                    db=db,
                    tool_name=tool_name,
                    arguments=arguments,
                    user_id=user_id,
                    user_token=user_token,
                    enabled_pipelines=enabled_pipeline_list,
                )
                logger.debug(f"Pipeline tool completed in {time.time() - start_time:.3f}s: {tool_name}")
            elif tool_metadata.get("tool_type") == "mcp":
                start_time = time.time()
                from app.services.mcp_tools import McpToolConverter

                result = await McpToolConverter().execute_tool(
                    db=db,
                    tool_name=tool_name,
                    arguments=arguments,
                    user_id=user_id,
                    metadata=tool_metadata,
                    chat=chat,
                    tool_call_id=tool_call["id"],
                )
                logger.debug(f"MCP tool completed in {time.time() - start_time:.3f}s: {tool_name}")
            elif tool_metadata.get("type") == "connector":
                start_time = time.time()
                connector_tool_converter = ConnectorToolConverter()
                result = await connector_tool_converter.execute_connector_tool(
                    db=db,
                    tool_name=tool_name,
                    arguments=arguments,
                    user_token=user_token,
                    locked_params=tool_metadata.get("locked_params", {}),
                    user_id=user_id,
                    # The agent's CURRENT list decides, wildcards as discovery
                    # resolves them (not the tool list a resumed round saved).
                    enabled_connectors=await _chat_agent_list(db, chat, "enabled_connectors"),
                )
                logger.debug(f"Connector tool completed in {time.time() - start_time:.3f}s: {tool_name}")
            elif tool_name.startswith("show_component_"):
                start_time = time.time()
                result = await component_converter.handle_component_tool_call(
                    db=db, tool_name=tool_name, arguments=arguments, user_id=user_id,
                    enabled_components=await _chat_agent_list(db, chat, "enabled_components"),
                )
                if result is None:
                    result = {"error": f"Component not found for tool: {tool_name}"}
                logger.debug(f"Component tool completed in {time.time() - start_time:.3f}s: {tool_name}")
            elif tool_name.startswith("get_skill_"):
                start_time = time.time()
                result = await skill_converter.handle_skill_tool_call(
                    db=db, tool_name=tool_name, arguments=arguments,
                    enabled_skills=await _chat_agent_list(db, chat, "enabled_skills"),
                )
                if result is None:
                    result = {"error": f"Skill not found for tool: {tool_name}"}
                logger.debug(f"Skill retrieval completed in {time.time() - start_time:.3f}s: {tool_name}")
            elif tool_name.startswith("query_"):
                counted_at_leaf = True  # metered in DatabasePoolManager.execute_query
                start_time = time.time()
                # Get enabled queries list from agent
                enabled_query_list = []
                if chat and chat.agent_id:
                    result_agent = await db.execute(
                        select(Agent).where(Agent.id == chat.agent_id)
                    )
                    chat_agent = result_agent.scalar_one_or_none()
                    if chat_agent:
                        enabled_query_list = chat_agent.enabled_queries or []

                user_email = None
                user_result = await db.execute(select(User).where(User.id == user_id))
                user_obj = user_result.scalar_one_or_none()
                if user_obj:
                    user_email = user_obj.email

                result = await query_converter.execute_query_tool(
                    db=db,
                    tool_name=tool_name,
                    arguments=arguments,
                    user_id=user_id,
                    user_email=user_email,
                    locked_params=tool_metadata.get("locked_params", {}),
                    overridable_params=tool_metadata.get("overridable_params", {}),
                    enabled_queries=enabled_query_list,
                )
                logger.debug(f"Query execution completed in {time.time() - start_time:.3f}s: {tool_name}")
            elif tool_found_in_list:
                # Function tool — metadata has namespace/name
                counted_at_leaf = True  # metered in execute_function
                start_time = time.time()
                enabled_function_list = []
                if chat and chat.agent_id:
                    result_agent = await db.execute(
                        select(Agent).where(Agent.id == chat.agent_id)
                    )
                    chat_agent = result_agent.scalar_one_or_none()
                    if chat_agent:
                        enabled_function_list = chat_agent.enabled_functions or []

                result = await function_converter.execute_function_tool(
                    db=db,
                    tool_name=tool_name,
                    arguments=arguments,
                    user_id=user_id,
                    user_token=user_token,
                    chat_id=str(chat_id),
                    locked_params=tool_metadata.get("locked_params", {}),
                    overridable_params=tool_metadata.get("overridable_params", {}),
                    enabled_functions=enabled_function_list,
                    tool_call_id=tool_call.get("id"),
                )
                logger.debug(f"Function execution completed in {time.time() - start_time:.3f}s: {tool_name}")
            else:
                logger.warning(
                    f"Security: Tool '{tool_name}' was not in approved tools list. "
                    f"Available tools: {[t.get('function', {}).get('name') for t in tools]}"
                )
                result = {
                    "error": "Unauthorized tool call",
                    "message": f"Tool '{tool_name}' was not in the approved tools list for this agent.",
                }
                counted_at_leaf = True  # rejected — no work done, not billable

            if not counted_at_leaf:
                from app.services import metering

                await metering.record(metering.OperationKind.TOOL)

            result_content = json.dumps(result) if not isinstance(result, str) else result

            # Truncate oversized results (structure-aware) so a single tool
            # call can't crowd the LLM context, without emitting broken JSON.
            max_result_size = TOOL_RESULT_SIZE_OVERRIDES.get(
                tool_name, settings.tool_result_context_max_size
            )
            if len(result_content) > max_result_size:
                print(f"⚠️ Truncating tool result for {tool_name}: {len(result_content)} -> {max_result_size} bytes", flush=True)
                # Spill the FULL result to the workbench before truncating —
                # otherwise the excess is gone for good (truncation runs
                # before any persistence). The inline copy then carries a
                # pointer the model can follow with workbench_read or code
                # execution. No workbench → today's truncate-only behavior.
                spill_path = await workbench_refs.spill_result(
                    db, chat, user_id, tool_name, tool_call["id"], result_content
                )
                if spill_path:
                    # Leave room for the pointer: the persisted copy is capped
                    # at the same size, and a clipped copy loses the pointer.
                    budget = max(1024, max_result_size - workbench_refs.spill_pointer_reserve(spill_path))
                    result_content = workbench_refs.attach_spill_pointer(
                        truncate_tool_result(result_content, budget), spill_path, max_size=max_result_size
                    )
                else:
                    result_content = truncate_tool_result(result_content, max_result_size)

    except Exception as e:
        from app.core.telemetry import record_error

        record_error(trace.get_current_span(), e)
        print(f"❌ Tool execution failed: {tool_name}: {e}", flush=True)
        logger.error(f"Tool execution failed: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        result_content = json.dumps({"error": str(e)})

    return (tool_call["id"], tool_name, result_content)
