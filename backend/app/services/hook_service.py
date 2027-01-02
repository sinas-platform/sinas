"""Message lifecycle hooks — run functions before/after agent messages, and
on every tool result before the model sees it."""
import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from app.services.queue_service import queue_service

logger = logging.getLogger(__name__)


@dataclass
class HookResult:
    """Result of running hooks."""
    blocked: bool = False
    reply: Optional[str] = None
    mutated_content: Optional[str] = None
    # Tool hooks only (allow_ask): a hook asked for the person's decision.
    asked: bool = False
    ask_reasons: list[str] = field(default_factory=list)
    # on_tool_call only (mutable="arguments"): the replaced arguments.
    arguments: Optional[dict[str, Any]] = None

    @property
    def ask_reason(self) -> Optional[str]:
        return "; ".join(self.ask_reasons) or None


class _BadReplacement(ValueError):
    pass


def _replacement_arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            raise _BadReplacement("arguments must be a JSON object")
    if not isinstance(value, dict):
        raise _BadReplacement("arguments must be an object")
    return value


async def run_hooks(
    hooks: list[dict[str, Any]],
    message_content: str,
    message_role: str,
    chat_id: str,
    agent_namespace: str,
    agent_name: str,
    user_id: str,
    session_key: Optional[str] = None,
    tool: Optional[dict[str, Any]] = None,
    subject: str = "Message",
    allow_ask: bool = False,
    mutable: str = "content",
) -> HookResult:
    """Run a list of hooks in order.

    Sync hooks execute sequentially, each on what the one before left;
    async hooks fire-and-forget. A sync hook can mutate the message content
    or block the pipeline (a block stops the later hooks).

    `tool`: for tool hooks, the call ({name, tool_call_id, arguments});
    added to the payload as "tool".
    `subject`: what a block notice calls the blocked thing.
    `allow_ask`: a hook may return {"ask": true, "reason": ...} (tool hooks).
    `mutable`: what a hook may replace — "content", or "arguments" (the
    call's arguments, for on_tool_call; the message content is then their
    JSON text).
    """
    result = HookResult()
    current_content = message_content
    current_tool = dict(tool) if tool is not None else None

    for hook_config in hooks:
        func_ref = hook_config.get("function", "")
        is_async = hook_config.get("async", False)
        on_timeout = hook_config.get("on_timeout", "passthrough")

        parts = func_ref.split("/", 1)
        if len(parts) != 2:
            logger.warning(f"Invalid hook function reference: {func_ref}")
            continue

        func_namespace, func_name = parts

        # Build hook payload
        hook_input = {
            "message": {"role": message_role, "content": current_content},
            "chat_id": chat_id,
            "agent": {"namespace": agent_namespace, "name": agent_name},
            "session_key": session_key,
            "user_id": user_id,
        }
        if current_tool is not None:
            hook_input["tool"] = current_tool

        execution_id = str(uuid.uuid4())

        if is_async:
            # Fire and forget
            try:
                await queue_service.enqueue_function(
                    function_namespace=func_namespace,
                    function_name=func_name,
                    input_data=hook_input,
                    execution_id=execution_id,
                    trigger_type="HOOK",
                    trigger_id=f"hook:{agent_namespace}/{agent_name}",
                    user_id=user_id,
                    chat_id=chat_id,
                )
            except Exception as e:
                logger.warning(f"Failed to enqueue async hook {func_ref}: {e}")
            continue

        # Sync hook — wait for result
        try:
            hook_result = await queue_service.enqueue_and_wait(
                function_namespace=func_namespace,
                function_name=func_name,
                input_data=hook_input,
                execution_id=execution_id,
                trigger_type="HOOK",
                trigger_id=f"hook:{agent_namespace}/{agent_name}",
                user_id=user_id,
                chat_id=chat_id,
            )
        except asyncio.TimeoutError:
            logger.warning(f"Hook {func_ref} timed out, on_timeout={on_timeout}")
            if on_timeout == "block":
                result.blocked = True
                result.reply = f"{subject} blocked: hook '{func_ref}' timed out"
                return result
            continue
        except Exception as e:
            logger.error(f"Hook {func_ref} failed: {e}", exc_info=True)
            if on_timeout == "block":
                result.blocked = True
                result.reply = f"{subject} blocked: hook '{func_ref}' failed: {e}"
                return result
            continue

        if not hook_result or not isinstance(hook_result, dict):
            continue

        # Check for block
        if hook_result.get("block"):
            result.blocked = True
            result.reply = hook_result.get("reply") or f"{subject} blocked by hook"
            return result

        if allow_ask and hook_result.get("ask"):
            result.asked = True
            reason = hook_result.get("reason")
            if reason:
                result.ask_reasons.append(str(reason))

        if mutable == "arguments":
            if "arguments" in hook_result:
                try:
                    replaced = _replacement_arguments(hook_result["arguments"])
                except _BadReplacement as e:
                    # A replacement that can't run is a failed hook: never
                    # fall back to the arguments it meant to replace.
                    logger.warning(f"Hook {func_ref} returned unusable arguments: {e}")
                    if on_timeout == "block":
                        result.blocked = True
                        result.reply = f"{subject} blocked: hook '{func_ref}' returned unusable arguments"
                        return result
                    continue
                result.arguments = replaced
                current_content = json.dumps(replaced)
                if current_tool is not None:
                    current_tool["arguments"] = replaced
        elif "content" in hook_result:
            # Check for content mutation
            current_content = hook_result["content"]
            result.mutated_content = current_content

    return result


TOOL_CALL_HOOKS = "on_tool_call"
TOOL_RESULT_HOOKS = "on_tool_result"

# What the model sees for a held result the person declined (or left
# undecided past the deadline).
DECLINED_RESULT_NOTICE = "Tool result withheld: the user did not approve sharing it with the agent"


def _parsed_arguments(arguments: Any) -> Any:
    """A tool call's arguments as the model sent them, parsed when they're
    JSON text (the raw text when they aren't)."""
    if isinstance(arguments, str):
        if not arguments.strip():
            return {}
        try:
            return json.loads(arguments)
        except (ValueError, TypeError):
            return arguments
    return arguments if arguments is not None else {}


@dataclass
class _ToolHooks:
    """One of an agent's tool hook lists, bound to one chat. `for_chat`
    returns None when the agent has none, so a round without hooks costs
    one lookup."""

    hooks: list[dict[str, Any]]
    chat_id: str
    user_id: str
    agent_namespace: str
    agent_name: str
    session_key: Optional[str] = None

    LIST = ""

    @classmethod
    async def for_chat(cls, db, chat_id: Any, user_id: Any):
        from app.models import Agent, Chat

        try:
            chat = await db.get(Chat, uuid.UUID(str(chat_id)))
        except (ValueError, TypeError):
            return None
        if chat is None or not chat.agent_id:
            return None
        agent = await db.get(Agent, chat.agent_id)
        hooks = (agent.hooks or {}).get(cls.LIST) if agent else None
        if not hooks:
            return None
        return cls(
            hooks=list(hooks),
            chat_id=str(chat_id),
            user_id=str(user_id),
            agent_namespace=agent.namespace,
            agent_name=agent.name,
            session_key=getattr(chat, "session_key", None),
        )

    def _fails_closed(self) -> bool:
        """A sync hook that says "block" on failure: what it guards must not
        go through unscreened when screening itself breaks."""
        return any(
            h.get("on_timeout") == "block" and not h.get("async")
            for h in self.hooks if isinstance(h, dict)
        )

    async def _run(self, role: str, content: str, tool: dict[str, Any], subject: str, mutable: str) -> HookResult:
        return await run_hooks(
            hooks=self.hooks,
            message_content=content,
            message_role=role,
            chat_id=self.chat_id,
            agent_namespace=self.agent_namespace,
            agent_name=self.agent_name,
            user_id=self.user_id,
            session_key=self.session_key,
            tool=tool,
            subject=subject,
            allow_ask=True,
            mutable=mutable,
        )


@dataclass
class ResultVerdict:
    """What the model should see of one tool result. `held`: a hook asked
    the person to decide first; `content` is then what the model sees on
    approval, `notice` what it sees otherwise."""

    content: str
    held: bool = False
    reason: Optional[str] = None
    notice: str = DECLINED_RESULT_NOTICE
    # Set by callers that resolve the call themselves (deferred results).
    tool_name: Optional[str] = None
    arguments: Any = None


@dataclass
class ToolResultScreen(_ToolHooks):
    """The agent's on_tool_result hooks: the content the model should see
    is the tool's result, a hook's replacement, or — when a hook blocks it —
    a short notice in its place. Blocking a result never stops the chat:
    the model gets the notice and goes on. A hook may also hold the result
    for the person's decision (`held`)."""

    LIST = TOOL_RESULT_HOOKS

    async def screen(
        self, tool_call_id: str, tool_name: str, arguments: Any, content: Any
    ) -> ResultVerdict:
        text = content if isinstance(content, str) else json.dumps(content, default=str)
        tool = {"name": tool_name, "tool_call_id": tool_call_id, "arguments": _parsed_arguments(arguments)}
        try:
            result = await self._run("tool", text, tool, "Tool result", "content")
        except Exception:
            # run_hooks handles each hook's own failure by its on_timeout;
            # anything else is ours.
            logger.exception("on_tool_result hooks failed for %s (%s)", tool_name, tool_call_id)
            if self._fails_closed():
                return ResultVerdict("Tool result blocked: screening failed")
            return ResultVerdict(text)
        if result.blocked:
            return ResultVerdict(result.reply or "Tool result blocked by hook")
        if result.mutated_content is not None:
            mutated = result.mutated_content
            text = mutated if isinstance(mutated, str) else json.dumps(mutated, default=str)
        return ResultVerdict(text, held=result.asked, reason=result.ask_reason)


@dataclass
class CallVerdicts:
    """What the on_tool_call hooks decided for one round: calls not to run
    ({id: the notice the model gets as its result}) and calls that need the
    person's approval ({id: the hooks' reason, or None}). Replaced
    arguments are written into the calls themselves."""

    blocked: dict[str, str] = field(default_factory=dict)
    asked: dict[str, Optional[str]] = field(default_factory=dict)
    replaced: set[str] = field(default_factory=set)


@dataclass
class ToolCallScreen(_ToolHooks):
    """The agent's on_tool_call hooks: run on each call before anything
    decides how it runs (approval rules included)."""

    LIST = TOOL_CALL_HOOKS

    async def screen_calls(self, tool_calls: list[dict[str, Any]]) -> CallVerdicts:
        verdicts = CallVerdicts()
        calls = [tc for tc in tool_calls if tc.get("id")]
        results = await asyncio.gather(*(self._screen_one(tc) for tc in calls))
        for tc, (kind, value) in zip(calls, results):
            if kind == "block":
                verdicts.blocked[tc["id"]] = value
                continue
            if kind == "replace":
                tc.setdefault("function", {})["arguments"] = json.dumps(value["arguments"])
                verdicts.replaced.add(tc["id"])
            if value.get("asked"):
                verdicts.asked[tc["id"]] = value.get("reason")
        return verdicts

    async def _screen_one(self, tc: dict[str, Any]) -> tuple[str, Any]:
        function = tc.get("function") or {}
        name, raw = function.get("name", ""), function.get("arguments", "")
        arguments = _parsed_arguments(raw)
        tool = {"name": name, "tool_call_id": tc["id"], "arguments": arguments}
        text = raw if isinstance(raw, str) else json.dumps(raw, default=str)
        try:
            result = await self._run("tool_call", text, tool, "Tool call", "arguments")
        except Exception:
            logger.exception("on_tool_call hooks failed for %s (%s)", name, tc["id"])
            if self._fails_closed():
                return "block", "Tool call blocked: screening failed"
            return "run", {}
        if result.blocked:
            return "block", result.reply or "Tool call blocked by hook"
        outcome = {"asked": result.asked, "reason": result.ask_reason}
        if result.arguments is not None:
            return "replace", {**outcome, "arguments": result.arguments}
        return "run", outcome
