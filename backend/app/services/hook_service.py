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
) -> HookResult:
    """Run a list of hooks in order.

    Sync hooks execute sequentially; async hooks fire-and-forget.
    A sync hook can mutate the message content or block the pipeline.

    `tool`: for on_tool_result hooks, the call the result answers
    ({name, tool_call_id, arguments}); added to the payload as "tool".
    `subject`: what a block notice calls the blocked thing.
    """
    result = HookResult()
    current_content = message_content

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
        if tool is not None:
            hook_input["tool"] = tool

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

        # Check for content mutation
        if "content" in hook_result:
            current_content = hook_result["content"]
            result.mutated_content = current_content

    return result


TOOL_RESULT_HOOKS = "on_tool_result"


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
class ToolResultScreen:
    """The agent's on_tool_result hooks, bound to one chat.

    Built once per tool round (`for_chat` returns None when the agent has
    none, so a round without hooks costs one lookup). `screen` returns the
    content the model should see: the tool's result, a hook's replacement,
    or — when a hook blocks it — a short notice in its place. Blocking a
    result never stops the chat: the model gets the notice and goes on."""

    hooks: list[dict[str, Any]]
    chat_id: str
    user_id: str
    agent_namespace: str
    agent_name: str
    session_key: Optional[str] = None

    @classmethod
    async def for_chat(cls, db, chat_id: Any, user_id: Any) -> Optional["ToolResultScreen"]:
        from app.models import Agent, Chat

        try:
            chat = await db.get(Chat, uuid.UUID(str(chat_id)))
        except (ValueError, TypeError):
            return None
        if chat is None or not chat.agent_id:
            return None
        agent = await db.get(Agent, chat.agent_id)
        hooks = (agent.hooks or {}).get(TOOL_RESULT_HOOKS) if agent else None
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

    async def screen(
        self, tool_call_id: str, tool_name: str, arguments: Any, content: Any
    ) -> str:
        text = content if isinstance(content, str) else json.dumps(content, default=str)
        try:
            result = await run_hooks(
                hooks=self.hooks,
                message_content=text,
                message_role="tool",
                chat_id=self.chat_id,
                agent_namespace=self.agent_namespace,
                agent_name=self.agent_name,
                user_id=self.user_id,
                session_key=self.session_key,
                tool={
                    "name": tool_name,
                    "tool_call_id": tool_call_id,
                    "arguments": _parsed_arguments(arguments),
                },
                subject="Tool result",
            )
        except Exception:
            # run_hooks handles each hook's own failure by its on_timeout;
            # anything else is ours. A sync hook that says "block" on
            # failure means the result must not reach the model unscreened.
            logger.exception("on_tool_result hooks failed for %s (%s)", tool_name, tool_call_id)
            if any(
                h.get("on_timeout") == "block" and not h.get("async")
                for h in self.hooks if isinstance(h, dict)
            ):
                return "Tool result blocked: screening failed"
            return text
        if result.blocked:
            return result.reply or "Tool result blocked by hook"
        if result.mutated_content is not None:
            mutated = result.mutated_content
            return mutated if isinstance(mutated, str) else json.dumps(mutated, default=str)
        return text
