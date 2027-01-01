"""Message service for chat processing with tool calling."""
import asyncio
import json
import uuid
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Optional

import jsonschema
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.auth import current_api_key_id, get_effective_permissions
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models import Agent, Chat, Message
from app.models.function import Function
from app.models.llm_provider import LLMProvider
from app.providers import create_provider
from app.providers.attribution import new_chat_attribution
from app.providers.errors import PROVIDER_NOT_CONFIGURED, LLMError, chat_error_content, turn_error
from app.services.collection_tools import CollectionToolConverter
from app.services.llm_retry import call_with_retry, stream_with_retry
from app.services.component_tools import ComponentToolConverter
from app.services.connector_tools import ConnectorToolConverter
from app.utils.schema import validate_with_coercion
from app.services.content_tokens import strip_base64_data, refresh_message_tokens  # noqa: F401 — re-exported
from app.services.hook_service import run_hooks, HookResult, CallVerdicts, ToolCallScreen, ToolResultScreen
from app.services.tool_result_store import save_tool_result
from app.services import workbench_refs
from app.services.deferred_completions import ROUND_SUSPENDED, SUSPENSION_EVENT_TYPES
from app.services.conversation_history import (
    build_agent_system_content,
    build_conversation_history,
)
from app.services.function_tools import FunctionToolConverter
from app.services.query_tools import QueryToolConverter
from app.services.skill_tools import SkillToolConverter
from app.services.state_tools import StateTools
from app.services.template_renderer import render_template
from app.services.user_context import load_user_context, merge_user_template_context
from app.services.tool_discovery import (
    get_available_tools,
    strip_tool_metadata,
)
from app.services.tool_execution import (
    build_tool_status,
    check_approval_requirements,
    resolve_tool_approval_actions,
    execute_single_tool,
    is_sequential_tool,
    safe_parse_arguments,
    accumulate_tool_call_delta,
    validate_tool_calls,
)
import time

from opentelemetry import trace
from app.core.telemetry import ending_on_error, get_tracer, otel_attr, record_error

logger = logging.getLogger(__name__)
_tracer = get_tracer()


def _record_llm_span(
    start_ns: int,
    attributes: dict[str, Any],
    usage: Optional[dict[str, Any]] = None,
    error: Optional[BaseException] = None,
) -> None:
    """An `llm.call` span for a streamed call, recorded once the stream has
    ended (or failed): from `start_ns`, when the request was made, to now.
    Never affects the flow."""
    try:
        span = get_tracer().start_span("llm.call", start_time=start_ns, attributes=attributes)
        if usage and usage.get("total_tokens"):
            span.set_attribute("gen_ai.usage.input_tokens", usage.get("prompt_tokens", 0))
            span.set_attribute("gen_ai.usage.output_tokens", usage.get("completion_tokens", 0))
        if error is not None:
            record_error(span, error)
        span.end()
    except Exception:
        pass

# Tool results for calls of a round that never ran: refused at the approval
# gate, or stopped by an operator interrupt before execution.
REJECTED_TOOL_RESULT = json.dumps({"error": "Rejected by user at the approval gate", "rejected": True})
INTERRUPTED_TOOL_RESULT = json.dumps({"error": "Interrupted by operator before execution"})


def _wants_deferral(meta: dict[str, Any], tool_call: dict[str, Any]) -> bool:
    """A deferred_completer tool defers unconditionally unless its metadata
    names an argument (`deferred_if_arg`) that must be truthy for it."""
    arg = meta.get("deferred_if_arg")
    if not arg:
        return True
    args = safe_parse_arguments(tool_call.get("function", {}).get("arguments", ""))
    return bool(isinstance(args, dict) and args.get(arg))


# How a synchronous (non-streaming) turn ended — TurnResult.status.
TURN_COMPLETED = "completed"
TURN_INPUT_REQUIRED = "input_required"
TURN_IN_PROGRESS = "in_progress"
TURN_INJECTED = "injected"


@dataclass
class TurnResult:
    """What a non-streaming turn ended in (MessageService.run_turn).

    - completed: `message` is the final reply.
    - input_required: a tool round is parked on ask_user question(s) (and
      possibly other deferred calls); `message` is the assistant message
      that asked. The questions are the chat's pending inputs; answering the
      last one resumes the round on a fresh channel.
    - in_progress: a tool round is parked on work that completes it without
      a human (a background run the model waits for); the conversation
      continues by itself and streams on `channel_id`. `message` is the
      assistant message that made the deferred calls.
    - injected: the chat was busy — a turn running, or a round parked — so
      the message was delivered into that run, to be read at its next
      round boundary; `message` is the stored user message, and
      `channel_id` the parked round's channel when one is parked.
    """

    status: str
    message: Message
    channel_id: Optional[str] = None


@dataclass
class _RoundEnd:
    """How a drained tool-round generator ended (see _consume_round)."""

    chunks: int = 0
    stopped: bool = False  # suspended or interrupted: no follow-through
    suspension: Optional[dict[str, Any]] = None  # the round_suspended event
    asked: bool = False  # the suspension includes ask_user questions


async def _consume_round(chunks: AsyncIterator[dict[str, Any]]) -> _RoundEnd:
    """Drain a round's events for a caller that does not stream them."""
    ended = _RoundEnd()
    async for chunk in chunks:
        ended.chunks += 1
        if not isinstance(chunk, dict):
            continue
        kind = chunk.get("type")
        if kind in ("interrupted", *SUSPENSION_EVENT_TYPES):
            ended.stopped = True
        if kind == "input_required":
            ended.asked = True
        elif kind == ROUND_SUSPENDED:
            ended.suspension = chunk
    return ended


class MessageService:
    """Service for processing chat messages with LLM and tool calling."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.function_converter = FunctionToolConverter()
        self.query_converter = QueryToolConverter()
        self.skill_converter = SkillToolConverter()
        self.component_converter = ComponentToolConverter()
        self.collection_converter = CollectionToolConverter()
        self.connector_converter = ConnectorToolConverter()
        self.context_tools = StateTools()

    async def create_chat_with_agent(
        self, agent_id: str, user_id: str, input_data: dict[str, Any], name: Optional[str] = None
    ) -> Chat:
        """Create a chat with an agent using input validation and template rendering.

        Args:
            agent_id: Agent to use
            user_id: User ID
            input_data: Input data to validate and use for template rendering
            name: Optional chat name

        Returns:
            Created chat

        Raises:
            ValueError: If input validation fails
        """
        # Get agent
        result = await self.db.execute(select(Agent).where(Agent.id == agent_id))
        agent = result.scalar_one_or_none()
        if not agent:
            raise ValueError("Agent not found")

        # Validate input against agent's input_schema
        if agent.input_schema:
            try:
                input_data = validate_with_coercion(input_data, agent.input_schema)
            except jsonschema.ValidationError as e:
                raise ValueError(f"Input validation failed: {e.message}")

        # Create chat
        chat = Chat(
            user_id=user_id,
            agent_id=agent_id,
            agent_namespace=agent.namespace,
            agent_name=agent.name,
            title=name or f"Chat with {agent.name}",
            chat_metadata={"agent_input": input_data} if input_data else None,
            attribution=await new_chat_attribution(self.db, user_id),
        )
        self.db.add(chat)
        await self.db.commit()
        await self.db.refresh(chat)

        # Pre-populate with initial_messages if present
        if agent.initial_messages:
            for msg_data in agent.initial_messages:
                content = msg_data["content"]
                if isinstance(content, str) and input_data:
                    try:
                        content = render_template(content, input_data)
                    except Exception as e:
                        logger.error(f"Failed to render initial message template: {e}")

                message = Message(chat_id=chat.id, role=msg_data["role"], content=content)
                self.db.add(message)
            await self.db.commit()

        return chat

    async def _prepare_message_context(
        self,
        chat_id: str,
        user_id: str,
        content: str,
        provider: Optional[str],
        model: Optional[str],
        temperature: float,
        inject_context: bool,
        context_limit: int,
        template_variables: Optional[dict[str, Any]],
    ) -> dict[str, Any]:
        """Prepare message context (shared logic for streaming and non-streaming).

        Returns dict with: chat, user_message, messages, tools, llm_provider,
        provider_name, final_model, final_temperature, final_max_tokens, response_format
        """
        # Get chat
        result = await self.db.execute(
            select(Chat).where(Chat.id == chat_id, Chat.user_id == user_id)
        )
        chat = result.scalar_one_or_none()
        if not chat:
            raise ValueError("Chat not found")

        # Get agent settings if chat has an agent
        agent = None
        if chat.agent_id:
            result = await self.db.execute(
                select(Agent)
                .options(joinedload(Agent.llm_provider))
                .where(Agent.id == chat.agent_id)
            )
            agent = result.scalar_one_or_none()

        # Determine final provider/model/temperature
        # Priority: message params > agent settings > database default
        provider_name = None
        # Why the turn can't run (provider_not_configured), raised once the
        # user's message is stored, so the chat shows the message and why it
        # got no answer (issue #202).
        not_runnable: Optional[LLMError] = None
        if provider:
            provider_name = provider
        elif agent and agent.llm_provider_id:
            if not agent.llm_provider:
                result = await self.db.execute(
                    select(LLMProvider).where(
                        LLMProvider.id == agent.llm_provider_id,
                        LLMProvider.is_active == True
                    )
                )
                agent.llm_provider = result.scalar_one_or_none()

            if agent.llm_provider:
                provider_name = agent.llm_provider.name
            else:
                result = await self.db.execute(
                    select(LLMProvider).where(LLMProvider.id == agent.llm_provider_id)
                )
                inactive_provider = result.scalar_one_or_none()
                if inactive_provider:
                    not_runnable = LLMError(
                        PROVIDER_NOT_CONFIGURED,
                        f"Agent '{agent.namespace}/{agent.name}' uses LLM provider "
                        f"'{inactive_provider.name}', which is inactive. An admin can activate it "
                        "under LLM Providers, or set another provider for this agent.",
                        provider=inactive_provider.name,
                    )

        final_model = model or (agent.model if agent else None)
        if not final_model and agent and agent.llm_provider:
            final_model = agent.llm_provider.default_model

        final_temperature = (
            temperature if temperature != 0.7 else (agent.temperature if agent else 0.7)
        )
        final_max_tokens = agent.max_tokens if agent else None

        # Get provider type for content conversion
        provider_type = None
        provider_config = None
        if provider_name:
            if agent and agent.llm_provider and agent.llm_provider.name == provider_name:
                provider_config = agent.llm_provider  # loaded with the agent
            else:
                result = await self.db.execute(
                    select(LLMProvider).where(LLMProvider.name == provider_name)
                )
                provider_config = result.scalar_one_or_none()
            if provider_config:
                provider_type = provider_config.provider_type

        if not provider_type and final_model:
            if final_model.startswith("gpt-") or final_model.startswith("o1-"):
                provider_type = "openai"
            elif final_model.startswith("mistral-") or final_model.startswith("pixtral-"):
                provider_type = "mistral"
            else:
                provider_type = "ollama"

        if not provider_type:
            result = await self.db.execute(
                select(LLMProvider).where(
                    LLMProvider.is_default == True, LLMProvider.is_active == True
                )
            )
            provider_config = result.scalar_one_or_none()
            if provider_config:
                provider_type = provider_config.provider_type
                if not final_model:
                    final_model = provider_config.default_model

        # Save user message (strip inline base64 before persisting)
        user_message = Message(chat_id=chat_id, role="user", content=strip_base64_data(content))
        self.db.add(user_message)
        await self.db.commit()
        await self.db.refresh(user_message)
        if not_runnable is not None:
            raise not_runnable

        # Run user message hooks (before LLM call)
        hook_result = None
        if agent and agent.hooks and agent.hooks.get("on_user_message"):
            hook_result = await run_hooks(
                hooks=agent.hooks["on_user_message"],
                message_content=content,
                message_role="user",
                chat_id=chat_id,
                agent_namespace=agent.namespace,
                agent_name=agent.name,
                user_id=user_id,
                session_key=getattr(chat, "session_key", None),
            )
            if hook_result.blocked:
                # Save the block reply as assistant message
                block_message = Message(
                    chat_id=chat_id, role="assistant",
                    content=hook_result.reply or "Message blocked by hook",
                )
                self.db.add(block_message)
                await self.db.commit()
                await self.db.refresh(block_message)
                return {"blocked": True, "block_message": block_message}

            if hook_result.mutated_content:
                content = hook_result.mutated_content
                # Update the saved user message with mutated content
                user_message.content = strip_base64_data(content)
                await self.db.commit()

        # Extract template variables from chat metadata if not provided
        final_template_variables = template_variables
        if final_template_variables is None and chat.chat_metadata:
            final_template_variables = chat.chat_metadata.get("agent_input")

        # Always expose the platform-provided user context as {{user.*}}
        # (overrides any caller-supplied "user" variable — not spoofable)
        user_ctx = await load_user_context(self.db, user_id)
        final_template_variables = merge_user_template_context(
            final_template_variables, user_ctx
        )

        # Build conversation history
        messages = await build_conversation_history(
            db=self.db,
            chat=chat,
            skill_converter=self.skill_converter,
            inject_context=inject_context,
            user_id=user_id,
            context_limit=context_limit,
            template_variables=final_template_variables,
            provider_type=provider_type,
            current_user_content=content,
        )

        # Get available tools
        tools = await get_available_tools(
            db=self.db,
            user_id=user_id,
            chat=chat,
            function_converter=self.function_converter,
            query_converter=self.query_converter,
            skill_converter=self.skill_converter,
            component_converter=self.component_converter,
            collection_converter=self.collection_converter,
            connector_converter=self.connector_converter,
        )

        # Create LLM provider
        llm_provider = await create_provider(
            provider_name,
            final_model,
            self.db,
            usage_context={
                "user_id": user_id,
                "chat_id": chat_id,
                "message_id": user_message.id,
                "agent": f"{agent.namespace}/{agent.name}" if agent else None,
                "source": "chat",
            },
            overrides=agent.provider_overrides if agent else None,
            config=provider_config,
        )

        # If no model specified, use the provider's default model
        if not final_model:
            if provider_name:
                result = await self.db.execute(
                    select(LLMProvider).where(
                        LLMProvider.name == provider_name, LLMProvider.is_active == True
                    )
                )
            else:
                result = await self.db.execute(
                    select(LLMProvider).where(
                        LLMProvider.is_default == True, LLMProvider.is_active == True
                    )
                )
            provider_config = result.scalar_one_or_none()
            if provider_config:
                final_model = provider_config.default_model
        if not final_model:
            raise LLMError(
                PROVIDER_NOT_CONFIGURED,
                "No model is set for this agent, and its LLM provider has no default model. "
                "An admin can set the provider's default model under LLM Providers, or set "
                "this agent's model.",
                provider=provider_name,
            )

        # Build response_format from agent's output_schema if present
        response_format = None
        if agent and agent.output_schema and agent.output_schema.get("properties"):
            schema = dict(agent.output_schema)
            if "additionalProperties" not in schema:
                schema["additionalProperties"] = False

            response_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": f"{agent.name.lower().replace(' ', '_')}_response",
                    "strict": True,
                    "schema": schema,
                },
            }

        return {
            "chat": chat,
            "user_message": user_message,
            "messages": messages,
            "tools": tools,
            "llm_provider": llm_provider,
            "provider_name": provider_name,
            "final_model": final_model,
            "final_temperature": final_temperature,
            "final_max_tokens": final_max_tokens,
            "response_format": response_format,
            "status_templates": agent.status_templates if agent else {},
            "agent_label": f"{agent.namespace}/{agent.name}" if agent else None,
            # Held for the turn: the session only keeps loaded rows while
            # something references them, and later steps get the agent from
            # the session (no query) instead of loading it again.
            "agent": agent,
        }

    async def inject_user_message(
        self, chat_id: str, user_id: str, content: str, *, guard=None
    ) -> Optional[Message]:
        """Steer a running agent loop: persist the user message so the loop's
        next round boundary picks it up (the conversation is rebuilt from the
        DB every round). Runs on_user_message hooks first — a blocked message
        is not persisted and None is returned.

        `guard(db)`, when given, runs in this session right before the message
        is written, and commits with it: returning False withdraws the
        message (None is returned). A sender uses it to take the message off
        its own outbox in the same transaction as writing it."""
        result = await self.db.execute(
            select(Chat).where(Chat.id == chat_id, Chat.user_id == user_id)
        )
        chat = result.scalar_one_or_none()
        if not chat:
            raise ValueError("Chat not found")

        agent = None
        if chat.agent_id:
            agent = (
                await self.db.execute(select(Agent).where(Agent.id == chat.agent_id))
            ).scalar_one_or_none()

        final_content = content
        if agent and agent.hooks and agent.hooks.get("on_user_message"):
            hook_result = await run_hooks(
                hooks=agent.hooks["on_user_message"],
                message_content=content,
                message_role="user",
                chat_id=chat_id,
                agent_namespace=agent.namespace,
                agent_name=agent.name,
                user_id=user_id,
                session_key=getattr(chat, "session_key", None),
            )
            if hook_result.blocked:
                return None
            if hook_result.mutated_content:
                final_content = hook_result.mutated_content

        if guard is not None and not await guard(self.db):
            await self.db.rollback()
            return None
        message = Message(
            chat_id=chat_id, role="user", content=strip_base64_data(final_content)
        )
        self.db.add(message)
        await self.db.commit()
        await self.db.refresh(message)
        from app.services import chat_steering

        await chat_steering.note_injection(chat_id)
        return message

    async def answer_pending_injections(
        self,
        *,
        chat_id: str,
        user_id: str,
        user_token: str,
        provider: Optional[str],
        model: Optional[str],
        temperature: float,
        max_tokens: Optional[int],
        tools: list[dict[str, Any]],
        status_templates: dict[str, str] = {},
        agent_label: Optional[str] = None,
        max_rounds: int = 3,
    ) -> AsyncIterator[dict[str, Any]]:
        """A turn that ends in plain text has no round boundary left to pick
        up a message injected while it ran. Before the lock is released, run
        one more follow-up per batch of injections (bounded) so nothing a
        user said mid-turn goes unanswered. Caller holds the chat lock and
        knows the turn did not suspend."""
        from app.services import chat_steering

        for _ in range(max_rounds):
            if not await chat_steering.take_injections(chat_id):
                return
            yield {"type": "injection_followup"}
            async for chunk in self._stream_followup_after_tools(
                chat_id=chat_id,
                user_id=user_id,
                user_token=user_token,
                provider=provider,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=tools,
                status_templates=status_templates,
                agent_label=agent_label,
                tool_summary="messages injected during the turn",
            ):
                yield chunk
                if chunk.get("type") in ("interrupted", *SUSPENSION_EVENT_TYPES):
                    return

    async def send_message(
        self, chat_id: str, user_id: str, user_token: str, content: str
    ) -> Message:
        """Send a message and get LLM response (non-streaming).

        The message `run_turn` ended on; see there for what it is when the
        turn did not complete.
        """
        return (await self.run_turn(chat_id, user_id, user_token, content)).message

    async def run_turn(
        self, chat_id: str, user_id: str, user_token: str, content: str
    ) -> TurnResult:
        """Send a message and run the turn it starts (non-streaming).

        One loop per chat: if another loop is already running this chat, or
        a round is parked on it, the message is injected (picked up at the
        next tool-round boundary) instead of starting a concurrent loop —
        status "injected". A turn whose tool round suspends on deferred
        calls (ask_user, a background run it waits for) ends here with the
        round parked — status "input_required" or "in_progress"; see
        TurnResult.
        """
        from app.services import chat_steering

        from app.services.chat_wakeups import parked_round_channel

        parked_channel = None
        lock_token = await chat_steering.acquire_chat_lock(chat_id)
        if lock_token is not None:
            try:
                parked_channel = await parked_round_channel(self.db, chat_id)
            except BaseException:
                await chat_steering.release_chat_lock(chat_id, lock_token)
                raise
            if parked_channel is not None:
                # A round is parked (on ask_user, a background run, a
                # sub-agent, an approval): it holds no lock but owns the
                # chat. The message waits for it like for a running loop.
                await chat_steering.release_chat_lock(chat_id, lock_token)
                lock_token = None
        if lock_token is None:
            injected = await self.inject_user_message(chat_id, user_id, content)
            if injected is None:
                raise ValueError("Message blocked by hook")
            return TurnResult(TURN_INJECTED, injected, channel_id=parked_channel)
        try:
            await chat_steering.clear_interrupt(chat_id)
            return await self._send_message_locked(chat_id, user_id, user_token, content)
        finally:
            await chat_steering.release_chat_lock(chat_id, lock_token)

    async def _parked_turn(self, chat_id: str, ended: _RoundEnd) -> TurnResult:
        """The result of a turn whose round suspended: its reply comes later
        (on the answer, or when the awaited work lands). What it has so far
        is the assistant message that made the deferred calls."""
        asking_msg = (
            await self.db.execute(
                select(Message)
                .where(Message.chat_id == chat_id, Message.role == "assistant")
                .order_by(Message.created_at.desc())
                .limit(1)
            )
        ).scalar_one()
        return TurnResult(
            TURN_INPUT_REQUIRED if ended.asked else TURN_IN_PROGRESS,
            asking_msg,
            channel_id=(ended.suspension or {}).get("channel_id"),
        )

    async def _send_message_locked(
        self, chat_id: str, user_id: str, user_token: str, content: str
    ) -> TurnResult:
        try:
            return await self._run_turn_locked(chat_id, user_id, user_token, content)
        except LLMError as e:
            # A failed LLM call (or no provider to make it with): the API
            # answers it with its envelope; the chat keeps why, as a
            # streamed turn's does (issue #202).
            await self._record_turn_error(chat_id, e)
            raise

    async def _run_turn_locked(
        self, chat_id: str, user_id: str, user_token: str, content: str
    ) -> TurnResult:
        prep = await self._prepare_message_context(
            chat_id=chat_id,
            user_id=user_id,
            content=content,
            provider=None,
            model=None,
            temperature=None,
            inject_context=True,
            context_limit=5,
            template_variables=None,
        )

        # User hook blocked the pipeline
        if prep.get("blocked"):
            return TurnResult(TURN_COMPLETED, prep["block_message"])

        # Metering leaf: one agent invocation per (unblocked) user message
        from app.services import metering

        await metering.record(metering.OperationKind.AGENT)

        agent_label = prep.get("agent_label")
        _labels = json.dumps([f"agent:{agent_label}"]) if agent_label else "[]"
        _llm_span = _tracer.start_span("llm.call", attributes={
            "gen_ai.request.model": prep["final_model"] or "",
            "gen_ai.system": prep["provider_name"] or "",
            otel_attr("span_type"): "llm",
            otel_attr("input"): content[:10000] if isinstance(content, str) else json.dumps(content, default=str)[:10000],
            otel_attr("thread_id"): chat_id,
            otel_attr("user_id"): user_id,
            otel_attr("labels"): _labels,
        })
        # Current for the turn (the provider call, tools and queries made for it
        # are recorded under it); a failure records the exception and ends it.
        with ending_on_error(_llm_span), trace.use_span(
            _llm_span, end_on_exit=False, record_exception=False, set_status_on_exception=False
        ):
            start_time = datetime.now(UTC)

            llm_kwargs = {}
            if prep["response_format"]:
                llm_kwargs["response_format"] = prep["response_format"]

            clean_tools = strip_tool_metadata(prep["tools"])

            response = await call_with_retry(
                lambda: prep["llm_provider"].complete(
                    messages=prep["messages"],
                    model=prep["final_model"],
                    tools=clean_tools,
                    temperature=prep["final_temperature"],
                    max_tokens=prep["final_max_tokens"],
                    **llm_kwargs,
                ),
                chat_id=chat_id,
            )
            end_time = datetime.now(UTC)

            _usage = response.get("usage") or {}
            if _usage.get("total_tokens"):
                _llm_span.set_attribute("gen_ai.usage.input_tokens", _usage.get("prompt_tokens", 0))
                _llm_span.set_attribute("gen_ai.usage.output_tokens", _usage.get("completion_tokens", 0))

            await self._log_request(
                user_id=user_id,
                chat_id=str(chat_id),
                message_id=str(prep["user_message"].id),
                provider=prep["provider_name"],
                model=prep["final_model"],
                messages=prep["messages"],
                response=response,
                latency_ms=int((end_time - start_time).total_seconds() * 1000),
            )

            if response.get("tool_calls"):
                # The same decision the streaming path makes (agent rules and
                # session grants over the intrinsic flags): a call the rules
                # would ask about cannot be parked here, so it is refused; one
                # they allow runs, even if its function is flagged.
                call_verdicts = await self._screen_tool_calls(chat_id, user_id, response["tool_calls"])
                actions = await resolve_tool_approval_actions(
                    self.db, response["tool_calls"], chat_id, prep.get("tools"),
                    call_verdicts=call_verdicts,
                )
                for tool_call in response["tool_calls"]:
                    if actions.get(tool_call["id"]) == "ask":
                        _llm_span.end()
                        raise ValueError(
                            f"Tool {tool_call['function']['name']} requires user approval. "
                            "Please use streaming mode to handle approval flow."
                        )

                ended = await _consume_round(self._handle_tool_calls(
                    chat_id=chat_id,
                    user_id=user_id,
                    user_token=user_token,
                    messages=prep["messages"],
                    tool_calls=response["tool_calls"],
                    provider=prep["provider_name"],
                    model=prep["final_model"],
                    temperature=prep["final_temperature"],
                    max_tokens=prep["final_max_tokens"],
                    tools=prep["tools"],
                    agent_label=agent_label,
                    blocked_tool_calls=call_verdicts.blocked if call_verdicts else None,
                ))
                if not ended.stopped:
                    ended = await _consume_round(self.answer_pending_injections(
                        chat_id=chat_id, user_id=user_id, user_token=user_token,
                        provider=prep["provider_name"], model=prep["final_model"],
                        temperature=prep["final_temperature"], max_tokens=prep["final_max_tokens"],
                        tools=prep["tools"], agent_label=agent_label,
                    ))
                if ended.suspension is not None:
                    parked = await self._parked_turn(chat_id, ended)
                    _llm_span.set_attribute(otel_attr("output"), (parked.message.content or "")[:10000])
                    _llm_span.end()
                    return parked

                result = await self.db.execute(
                    select(Message)
                    .where(Message.chat_id == chat_id)
                    .order_by(Message.created_at.desc())
                    .limit(1)
                )
                final_msg = result.scalar_one()
                _llm_span.set_attribute(otel_attr("output"), (final_msg.content or "")[:10000])
                _llm_span.end()
                return TurnResult(TURN_COMPLETED, final_msg)

            assistant_content = response.get("content", "")

            # Run assistant message hooks
            agent = None
            if prep["chat"].agent_id:
                agent = await self.db.get(Agent, prep["chat"].agent_id)

            if agent and agent.hooks and agent.hooks.get("on_assistant_message"):
                hook_result = await run_hooks(
                    hooks=agent.hooks["on_assistant_message"],
                    message_content=assistant_content,
                    message_role="assistant",
                    chat_id=chat_id,
                    agent_namespace=agent.namespace,
                    agent_name=agent.name,
                    user_id=user_id,
                    session_key=getattr(prep["chat"], "session_key", None),
                )
                if hook_result.blocked:
                    assistant_content = hook_result.reply or "Response blocked by hook"
                elif hook_result.mutated_content:
                    assistant_content = hook_result.mutated_content

            assistant_message = Message(
                chat_id=chat_id, role="assistant", content=assistant_content
            )
            self.db.add(assistant_message)
            await self.db.commit()
            await self.db.refresh(assistant_message)

            _llm_span.set_attribute(otel_attr("output"), (assistant_content or "")[:10000])
            _llm_span.end()

            # A message injected while this reply streamed has no boundary left
            # to be read at: answer it now, still under the lock.
            ended = await _consume_round(self.answer_pending_injections(
                chat_id=chat_id, user_id=user_id, user_token=user_token,
                provider=prep["provider_name"], model=prep["final_model"],
                temperature=prep["final_temperature"], max_tokens=prep["final_max_tokens"],
                tools=prep["tools"], agent_label=agent_label,
            ))
            if ended.suspension is not None:
                return await self._parked_turn(chat_id, ended)
            if ended.chunks:
                result = await self.db.execute(
                    select(Message).where(Message.chat_id == chat_id).order_by(Message.created_at.desc()).limit(1)
                )
                return TurnResult(TURN_COMPLETED, result.scalar_one())
            return TurnResult(TURN_COMPLETED, assistant_message)

    async def send_message_stream(
        self,
        chat_id: str,
        user_id: str,
        user_token: str,
        content: str,
    ) -> AsyncIterator[dict[str, Any]]:
        """Send a message and stream LLM response.

        One loop per chat: if a loop is already running this chat, the
        message is injected into it (the running loop drains it at its next
        tool-round boundary) and a single "injected" event is emitted
        instead of starting a concurrent loop.
        """
        from app.services import chat_steering

        from app.services.chat_wakeups import parked_round_channel

        lock_token = await chat_steering.acquire_chat_lock(chat_id)
        if lock_token is not None:
            try:
                parked_channel = await parked_round_channel(self.db, chat_id)
            except BaseException:
                await chat_steering.release_chat_lock(chat_id, lock_token)
                raise
            if parked_channel is not None:
                # A parked round owns the chat though it holds no lock (see
                # send_message): inject, don't start a turn beside it. The
                # round resumes on its own channel, so a reconnecting client
                # belongs there, not on this message's (ending) channel.
                await chat_steering.release_chat_lock(chat_id, lock_token)
                lock_token = None
                await self._hand_back_active_channel(chat_id, parked_channel)
        if lock_token is None:
            injected = await self.inject_user_message(chat_id, user_id, content)
            if injected is None:
                yield {"type": "error", "error": "Message blocked by hook"}
            else:
                yield {
                    "type": "injected",
                    "message_id": str(injected.id),
                    "content": (
                        "Message delivered into the running turn — the agent "
                        "will see it at its next step."
                    ),
                }
            yield {"type": "done", "status": "injected"}
            return
        try:
            await chat_steering.clear_interrupt(chat_id)
            await self._claim_active_channel(chat_id)
            async for chunk in self._send_message_stream_locked(
                chat_id=chat_id, user_id=user_id, user_token=user_token, content=content
            ):
                yield chunk
        finally:
            await chat_steering.release_chat_lock(chat_id, lock_token)

    async def _hand_back_active_channel(self, chat_id: str, owner_channel: str) -> None:
        """This message was injected into a parked round, not run: if its
        channel was recorded as the chat's reconnect channel when it was
        queued, point that back at the channel the round resumes on."""
        from app.services.delegation import current_channel_id

        channel_id = current_channel_id.get()
        if not channel_id or channel_id == owner_channel:
            return
        await self.db.execute(
            update(Chat)
            .where(Chat.id == uuid.UUID(chat_id), Chat.active_channel_id == channel_id)
            .values(active_channel_id=owner_channel)
        )
        await self.db.commit()

    async def _claim_active_channel(self, chat_id: str) -> None:
        """The job that owns the turn owns the chat's reconnect channel.

        Two queued messages for an idle chat each recorded their own channel
        as `active_channel_id` when enqueued; only one of them runs the turn,
        the other just injects and closes its channel. Whichever wrote last
        would otherwise send a reconnecting client to a finished stream."""
        from app.services.delegation import current_channel_id

        channel_id = current_channel_id.get()
        if not channel_id:
            return
        await self.db.execute(
            update(Chat)
            .where(Chat.id == uuid.UUID(chat_id), Chat.active_channel_id != channel_id)
            .values(active_channel_id=channel_id)
        )
        await self.db.commit()

    async def _record_turn_error(self, chat_id: str, error: LLMError) -> str:
        """Leave a failed turn's error in its chat as an assistant reply (its
        code first), so the chat stays valid and shows why the turn got no
        answer. Best-effort: never masks the failure it records. Returns the
        reply's text."""
        content = chat_error_content(error)
        for attempt in range(2):
            try:
                self.db.add(Message(chat_id=chat_id, role="assistant", content=content))
                await self.db.commit()
                break
            except Exception as persist_error:
                # The session may be in a failed transaction (the error came
                # from the database): start over once on a clean one.
                try:
                    await self.db.rollback()
                except Exception:
                    pass
                if attempt:
                    logger.error(f"Could not persist turn error for chat {chat_id}: {persist_error}")
        return content

    def _error_event(self, error: LLMError, content: str) -> dict[str, Any]:
        """A failed turn's terminal stream event: the error envelope, with the
        reply it left in the chat as `content`."""
        return {"content": content, "type": "error", **error.event_fields()}

    async def _send_message_stream_locked(
        self,
        chat_id: str,
        user_id: str,
        user_token: str,
        content: str,
    ) -> AsyncIterator[dict[str, Any]]:
        try:
            prep = await self._prepare_message_context(
                chat_id=chat_id,
                user_id=user_id,
                content=content,
                provider=None,
                model=None,
                temperature=None,
                inject_context=True,
                context_limit=5,
                template_variables=None,
            )
        except Exception as e:
            # The turn can't start (no provider or model, the agent's provider
            # inactive, ...): it ends here like any failed turn, its reason in
            # the chat and on the stream (issue #202), not just in a log.
            logger.warning(f"Turn for chat {chat_id} could not start: {e}")
            error = turn_error(e)
            yield self._error_event(error, await self._record_turn_error(chat_id, error))
            return

        # User hook blocked the pipeline
        if prep.get("blocked"):
            yield {"type": "message", "content": prep["block_message"].content}
            yield {"type": "done", "status": "blocked"}
            return

        # Metering leaf: one agent invocation per (unblocked) user message
        from app.services import metering

        await metering.record(metering.OperationKind.AGENT)

        agent_label = prep.get("agent_label")
        _labels = json.dumps([f"agent:{agent_label}"]) if agent_label else "[]"

        turn_span = _tracer.start_span("conversation.turn", attributes={
            "chat.id": chat_id, "user.id": user_id,
            otel_attr("span_type"): "chain",
            otel_attr("input"): content if isinstance(content, str) else json.dumps(content, default=str),
            otel_attr("thread_id"): chat_id,
            otel_attr("user_id"): user_id,
            otel_attr("labels"): _labels,
        })
        _turn_ctx = trace.set_span_in_context(turn_span)

        _turn_output_parts: list[str] = []
        _ended_early = False  # suspended or interrupted: no follow-through
        try:
            async for chunk in self._stream_response(
                llm_provider=prep["llm_provider"],
                messages=prep["messages"],
                final_model=prep["final_model"],
                tools=prep["tools"],
                final_temperature=prep["final_temperature"],
                max_tokens=prep["final_max_tokens"],
                chat_id=chat_id,
                user_id=user_id,
                user_token=user_token,
                provider_name=prep["provider_name"],
                status_templates=prep["status_templates"],
                agent_label=agent_label,
            ):
                if chunk.get("content"):
                    _turn_output_parts.append(chunk["content"])
                if chunk.get("type") in ("interrupted", *SUSPENSION_EVENT_TYPES):
                    _ended_early = True
                yield chunk
            if not _ended_early:
                # Anything injected while the final reply streamed would
                # otherwise sit unanswered until the user speaks again.
                async for chunk in self.answer_pending_injections(
                    chat_id=chat_id, user_id=user_id, user_token=user_token,
                    provider=prep["provider_name"], model=prep["final_model"],
                    temperature=prep["final_temperature"], max_tokens=prep["final_max_tokens"],
                    tools=prep["tools"], status_templates=prep["status_templates"],
                    agent_label=agent_label,
                ):
                    if chunk.get("content"):
                        _turn_output_parts.append(chunk["content"])
                    yield chunk
        except Exception as e:
            logger.error(f"Error during message streaming for chat {chat_id}: {e}")
            record_error(turn_span, e)
            # The error envelope (code, retryable, upstream_status), for API
            # clients, job records and pipeline steps to tell failures apart;
            # saved as an assistant message so chat history stays valid.
            error = turn_error(e)
            yield self._error_event(error, await self._record_turn_error(chat_id, error))
        finally:
            _turn_output = "".join(_turn_output_parts)
            if _turn_output:
                turn_span.set_attribute(otel_attr("output"), _turn_output)
            turn_span.end()

    async def _stream_response(
        self,
        llm_provider,
        messages: list[dict[str, Any]],
        final_model: Optional[str],
        tools: Optional[list[dict[str, Any]]],
        final_temperature: float,
        max_tokens: Optional[int],
        chat_id: str,
        user_id: str,
        user_token: str,
        provider_name: Optional[str],
        status_templates: dict[str, str] = {},
        agent_label: Optional[str] = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream LLM response."""
        full_content = ""
        tool_calls_list = []
        stream_usage = None

        clean_tools = strip_tool_metadata(tools)

        def _llm_attributes() -> dict[str, Any]:
            # Input: the last user message (up to 10k for NER/extraction use cases)
            _last_user = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
            _input_summary = _last_user[:10000] if isinstance(_last_user, str) else json.dumps(_last_user, default=str)[:10000]
            return {
                "gen_ai.request.model": final_model or "",
                "gen_ai.system": provider_name or "",
                otel_attr("span_type"): "llm",
                otel_attr("input"): _input_summary,
                otel_attr("output"): full_content if full_content else "",
                otel_attr("thread_id"): chat_id,
                otel_attr("user_id"): user_id,
                otel_attr("labels"): json.dumps([f"agent:{agent_label}"]) if agent_label else "[]",
            }

        _llm_start = time.time_ns()
        try:
            async for chunk in stream_with_retry(
                lambda: llm_provider.stream(
                    messages=messages,
                    model=final_model,
                    tools=clean_tools,
                    temperature=final_temperature,
                    max_tokens=max_tokens,
                ),
                chat_id=chat_id,
            ):
                if chunk.get("usage"):
                    stream_usage = chunk["usage"]

                if chunk.get("content"):
                    if isinstance(chunk["content"], str):
                        full_content += chunk["content"]
                    else:
                        chunk["content"] = None

                if chunk.get("tool_calls"):
                    for tc in chunk["tool_calls"]:
                        accumulate_tool_call_delta(tool_calls_list, tc)

                yield chunk
        except Exception as exc:
            _record_llm_span(_llm_start, _llm_attributes(), stream_usage, error=exc)
            raise

        # Record the LLM call as a span (after streaming completes, never affects the flow)
        _record_llm_span(_llm_start, _llm_attributes(), stream_usage)

        tool_calls = tool_calls_list if tool_calls_list else []

        call_verdicts = None
        if tool_calls:
            tool_calls = validate_tool_calls(tool_calls)
            # on_tool_call hooks first: replaced arguments are what's
            # stored, asked about and run.
            call_verdicts = await self._screen_tool_calls(chat_id, user_id, tool_calls)
            for tc in tool_calls:
                args = safe_parse_arguments(tc["function"].get("arguments", ""))
                tc["description"] = build_tool_status(tc["function"]["name"], args, status_templates)

        # Run assistant message hooks (post-stream, retroactive update)
        final_content = full_content
        if final_content and not tool_calls:
            chat = await self.db.get(Chat, uuid.UUID(str(chat_id)))
            agent = None
            if chat and chat.agent_id:
                agent = await self.db.get(Agent, chat.agent_id)

            if agent and agent.hooks and agent.hooks.get("on_assistant_message"):
                hook_result = await run_hooks(
                    hooks=agent.hooks["on_assistant_message"],
                    message_content=final_content,
                    message_role="assistant",
                    chat_id=chat_id,
                    agent_namespace=agent.namespace,
                    agent_name=agent.name,
                    user_id=user_id,
                    session_key=getattr(chat, "session_key", None),
                )
                if hook_result.blocked:
                    final_content = hook_result.reply or "Response blocked by hook"
                elif hook_result.mutated_content:
                    final_content = hook_result.mutated_content

        assistant_message = Message(
            chat_id=chat_id,
            role="assistant",
            content=final_content if final_content else None,
            tool_calls=tool_calls if tool_calls else None,
        )
        self.db.add(assistant_message)
        await self.db.commit()
        await self.db.refresh(assistant_message)

        if tool_calls:
            approval_needed = await check_approval_requirements(
                db=self.db,
                tool_calls=tool_calls,
                chat_id=chat_id,
                user_id=user_id,
                message_id=str(assistant_message.id),
                messages=messages,
                provider=provider_name,
                model=final_model,
                temperature=final_temperature,
                max_tokens=max_tokens,
                tools=tools,
                call_verdicts=call_verdicts,
            )

            if approval_needed:
                # check_approval_requirements already resolved rules and
                # created the PendingToolApproval rows — announce each.
                for entry in approval_needed:
                    yield {"type": "approval_required", **entry}
                return

            async for chunk in self._handle_tool_calls(
                chat_id=chat_id,
                user_id=user_id,
                user_token=user_token,
                messages=messages,
                tool_calls=tool_calls,
                provider=provider_name,
                model=final_model,
                temperature=final_temperature,
                max_tokens=max_tokens,
                tools=tools,
                status_templates=status_templates,
                agent_label=agent_label,
                blocked_tool_calls=call_verdicts.blocked if call_verdicts else None,
            ):
                yield chunk

    async def _screen_tool_calls(
        self, chat_id: str, user_id: str, tool_calls: list[dict[str, Any]]
    ) -> Optional[CallVerdicts]:
        """Run the agent's on_tool_call hooks over a round's calls, before
        anything decides how they run (approval rules included). Replaced
        arguments are written into the calls, so what's stored, asked about
        and run is what the hooks left. None: the agent has no such hooks.
        A resumed round (after an approval) isn't screened again."""
        screen = await ToolCallScreen.for_chat(self.db, chat_id, user_id)
        if screen is None:
            return None
        return await screen.screen_calls(tool_calls)

    async def _handle_tool_calls(
        self,
        chat_id: str,
        user_id: str,
        user_token: str,
        messages: list[dict[str, Any]],
        tool_calls: list[dict[str, Any]],
        provider: Optional[str],
        model: Optional[str],
        temperature: float,
        max_tokens: Optional[int],
        tools: list[dict[str, Any]],
        permissions: Optional[dict[str, bool]] = None,
        status_templates: dict[str, str] = {},
        depth: int = 0,
        agent_label: Optional[str] = None,
        rejected_tool_call_ids: Optional[list[str]] = None,
        blocked_tool_calls: Optional[dict[str, str]] = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Execute tool calls, stream LLM follow-up response, and save final message.

        `rejected_tool_call_ids`: calls of this round the user refused at
        the approval gate — answered with a rejection result, never run.
        `blocked_tool_calls`: calls an on_tool_call hook blocked ({id:
        notice}) — answered with the notice, never run."""
        import sys
        print(f"🔧 _handle_tool_calls: {len(tool_calls)} calls: {[tc['function']['name'] for tc in tool_calls]}", flush=True, file=sys.stderr)
        if permissions is None:
            permissions = await get_effective_permissions(self.db, user_id)

        # Check if assistant message with these tool calls already exists
        first_tool_call_id = tool_calls[0]["id"] if tool_calls else None
        existing_message = None

        if first_tool_call_id:
            result = await self.db.execute(
                select(Message)
                .where(
                    Message.chat_id == chat_id,
                    Message.role == "assistant",
                    Message.tool_calls.isnot(None),
                )
                .order_by(Message.created_at.desc())
                .limit(10)
            )
            for msg in result.scalars().all():
                if msg.tool_calls and any(
                    tc.get("id") == first_tool_call_id for tc in msg.tool_calls
                ):
                    existing_message = msg
                    break

        if not existing_message:
            for tc in tool_calls:
                if "description" not in tc:
                    args = safe_parse_arguments(tc["function"].get("arguments", ""))
                    tc["description"] = build_tool_status(tc["function"]["name"], args, status_templates)
            assistant_message = Message(
                chat_id=chat_id, role="assistant", content=None, tool_calls=tool_calls
            )
            self.db.add(assistant_message)
            await self.db.commit()

        # Separate tool calls into parallel and sequential groups
        valid_tool_calls = [tc for tc in tool_calls if tc.get("id")]

        rejected_ids = set(rejected_tool_call_ids or [])
        if rejected_ids:
            # The user said no to these at the approval gate: the model gets
            # a rejection result (so the transcript stays valid and it can
            # react), and nothing of them executes.
            rejected_content = REJECTED_TOOL_RESULT
            for tc in valid_tool_calls:
                if tc["id"] in rejected_ids:
                    self.db.add(
                        Message(chat_id=chat_id, role="tool", content=rejected_content,
                                tool_call_id=tc["id"], name=tc["function"]["name"])
                    )
                    yield {"type": "tool_end", "tool_call_id": tc["id"], "name": tc["function"]["name"], "result": rejected_content}
            await self.db.commit()
            valid_tool_calls = [tc for tc in valid_tool_calls if tc["id"] not in rejected_ids]

        blocked = {k: v for k, v in (blocked_tool_calls or {}).items() if k not in rejected_ids}
        if blocked:
            # An on_tool_call hook said no: the notice is the call's result
            # (the model reacts to it), and the call never runs.
            for tc in valid_tool_calls:
                if tc["id"] in blocked:
                    self.db.add(
                        Message(chat_id=chat_id, role="tool", content=blocked[tc["id"]],
                                tool_call_id=tc["id"], name=tc["function"]["name"])
                    )
                    yield {"type": "tool_end", "tool_call_id": tc["id"], "name": tc["function"]["name"], "result": blocked[tc["id"]]}
            await self.db.commit()
            valid_tool_calls = [tc for tc in valid_tool_calls if tc["id"] not in blocked]

        # Cooperative interrupt (issue #142): boundary check before executing
        # this round's tools. Synthetic tool results keep the transcript
        # provider-valid — an assistant message with tool_calls must never be
        # left without matching tool results.
        from app.services import chat_steering

        await chat_steering.refresh_chat_lock(chat_id)  # heartbeat at the round boundary
        if await chat_steering.consume_interrupt(chat_id):
            interrupted_result = INTERRUPTED_TOOL_RESULT
            for tc in valid_tool_calls:
                self.db.add(
                    Message(
                        chat_id=chat_id,
                        role="tool",
                        content=interrupted_result,
                        tool_call_id=tc["id"],
                        name=tc["function"]["name"],
                    )
                )
            self.db.add(
                Message(chat_id=chat_id, role="system", content=chat_steering.INTERRUPT_MARKER)
            )
            await self.db.commit()
            yield {"type": "interrupted", "content": chat_steering.INTERRUPT_MARKER}
            return

        # Deferred calls are split off — they don't execute (and block) here.
        # After the regular tools finish, this generator suspends the round
        # (deferred_completions checkpoint) and ends; a resume job continues
        # the conversation when the last completion lands. Three kinds:
        # - ask_user (human_input) — completed by the user's answer over
        #   the API;
        # - run_in_background with wait=true (background_job) — completed
        #   by the background run;
        # - agent delegation in "suspend" mode (issue #90) — completed by
        #   the child job's terminal handler.
        # The first two always defer, in a queued turn (a job channel) and
        # in an inline one (a request running the turn itself) alike: their
        # result arrives from outside the turn, so there is nothing to wait
        # for here. The inline round's continuation gets a channel of its
        # own (see the suspend block below). Delegations defer only in a
        # queued turn: suspend mode exists to free the worker slot a waiting
        # parent would hold, and an inline turn holds none — it keeps
        # waiting for the child's reply, so a synchronous caller still gets
        # one (ADR 2026-10-20-deferred-rounds-in-inline-turns).
        from app.services.delegation import current_channel_id

        job_channel = current_channel_id.get()
        delegate_calls: list[dict[str, Any]] = []
        ask_user_calls: list[dict[str, Any]] = []
        background_calls: list[dict[str, Any]] = []
        _meta_by_name: dict[str, dict[str, Any]] = (
            {t["function"]["name"]: t["function"].get("_metadata", {}) for t in tools}
            if tools
            else {}
        )
        suspend_delegates = job_channel is not None and settings.agent_delegate_mode == "suspend"
        executable_calls = []
        for tc in valid_tool_calls:
            meta = _meta_by_name.get(tc["function"]["name"], {})
            if suspend_delegates and meta.get("agent_id"):
                delegate_calls.append(tc)
            elif meta.get("deferred_completer") == "human_input":
                ask_user_calls.append(tc)
            elif meta.get("deferred_completer") == "background_job" and _wants_deferral(meta, tc):
                background_calls.append(tc)
            else:
                executable_calls.append(tc)
        valid_tool_calls = executable_calls

        parallel_calls = []
        sequential_calls = []

        for tc in valid_tool_calls:
            tool_name = tc["function"]["name"]
            if is_sequential_tool(tool_name):
                sequential_calls.append(tc)
            else:
                parallel_calls.append(tc)

        tool_results: dict[str, tuple[str, str, str]] = {}

        # The agent's on_tool_result hooks see every result a tool run
        # produced before it is stored — the stored row is what the model
        # reads back, so a replaced or blocked result never reaches it.
        # Sinas' own notices (rejected, interrupted, timed out) aren't
        # screened: no outside text comes in through them.
        # A result a hook holds for the person's decision isn't stored yet:
        # the round suspends on it below, like an ask_user question.
        result_screen = await ToolResultScreen.for_chat(self.db, chat_id, user_id)
        held_results: list[tuple[dict[str, Any], Any]] = []  # (tool call, verdict)

        async def _screened(res: tuple[str, str, str], tc: dict[str, Any]):
            if result_screen is None:
                return res
            verdict = await result_screen.screen(
                res[0], res[1], tc["function"].get("arguments", ""), res[2]
            )
            if verdict.held:
                held_results.append((tc, verdict))
                return None
            return (res[0], res[1], verdict.content)

        # Execute parallel tools concurrently
        if parallel_calls:
            for tc in parallel_calls:
                args = safe_parse_arguments(tc["function"].get("arguments", ""))
                yield {
                    "type": "tool_start",
                    "tool_call_id": tc["id"],
                    "name": tc["function"]["name"],
                    "arguments": tc["function"].get("arguments", "{}"),
                    "description": build_tool_status(tc["function"]["name"], args, status_templates),
                }

            # Execute parallel tools and stream results as they complete
            tool_timeout = settings.function_timeout
            pending_tasks = {}
            for tc in parallel_calls:
                task = asyncio.create_task(execute_single_tool(
                    tc, chat_id, user_id, user_token, tools,
                    self.function_converter, self.query_converter,
                    self.skill_converter, self.component_converter,
                    self.collection_converter, self.create_chat_with_agent,
                ))
                pending_tasks[task] = tc

            deadline = asyncio.get_event_loop().time() + tool_timeout
            while pending_tasks:
                remaining = max(0.1, deadline - asyncio.get_event_loop().time())
                done, _ = await asyncio.wait(
                    pending_tasks.keys(),
                    timeout=min(remaining, 5.0),  # Check every 5s for partial results
                    return_when=asyncio.FIRST_COMPLETED,
                )

                finished = []
                for task in done:
                    tc = pending_tasks.pop(task)
                    try:
                        res = task.result()
                    except Exception as e:
                        print(f"❌ Tool {tc['function']['name']} failed: {e}", flush=True)
                        res = (tc["id"], tc["function"]["name"], json.dumps({"error": str(e)}))
                    finished.append((tc, res))
                # Results that finished together are screened together; the
                # tools still running go on meanwhile.
                screened = await asyncio.gather(*(_screened(res, tc) for tc, res in finished))
                for (tc, _), res in zip(finished, screened):
                    if res is None:
                        continue  # held for the person's decision
                    tool_results[tc["id"]] = res
                    # Save immediately before yielding
                    self.db.add(Message(chat_id=chat_id, role="tool", content=res[2], tool_call_id=res[0], name=res[1]))
                    await self.db.commit()
                    yield {"type": "tool_end", "tool_call_id": tc["id"], "name": tc["function"]["name"], "result": res[2]}

                # Check if we've exceeded the deadline
                if asyncio.get_event_loop().time() >= deadline and pending_tasks:
                    for task, tc in pending_tasks.items():
                        task.cancel()
                        print(f"❌ Tool {tc['function']['name']} timed out", flush=True)
                        error_content = json.dumps({"error": f"Tool timed out after {tool_timeout}s"})
                        tool_results[tc["id"]] = (tc["id"], tc["function"]["name"], error_content)
                        self.db.add(Message(chat_id=chat_id, role="tool", content=error_content, tool_call_id=tc["id"], name=tc["function"]["name"]))
                    await self.db.commit()
                    for task, tc in list(pending_tasks.items()):
                        yield {"type": "tool_end", "tool_call_id": tc["id"], "name": tc["function"]["name"], "result": json.dumps({"error": f"Tool timed out after {tool_timeout}s"})}
                    break

        # Execute sequential tools one by one
        for tc in sequential_calls:
            args = safe_parse_arguments(tc["function"].get("arguments", ""))
            yield {
                "type": "tool_start",
                "tool_call_id": tc["id"],
                "name": tc["function"]["name"],
                "arguments": tc["function"].get("arguments", "{}"),
                "description": build_tool_status(tc["function"]["name"], args, status_templates),
            }
            res = await execute_single_tool(
                tc, chat_id, user_id, user_token, tools,
                self.function_converter, self.query_converter,
                self.skill_converter, self.component_converter,
                self.collection_converter, self.create_chat_with_agent,
            )
            res = await _screened(res, tc)
            if res is None:
                continue  # held for the person's decision
            # Save immediately before yielding
            self.db.add(Message(chat_id=chat_id, role="tool", content=res[2], tool_call_id=res[0], name=res[1]))
            await self.db.commit()
            yield {"type": "tool_end", "tool_call_id": tc["id"], "name": tc["function"]["name"], "result": res[2]}
            tool_results[tc["id"]] = res

        # Persist tool results to tool_call_results store (background,
        # fire-and-forget). This store is an indexed cache for fast lookup
        # — the source of truth is the tool-role rows in the `messages`
        # table, which were committed synchronously above. `get_tool_result`
        # falls back to reading the message row when the store hasn't
        # caught up yet, so correctness doesn't depend on this task
        # completing before the next LLM turn.
        async def _persist_results():
            try:
                async with AsyncSessionLocal() as store_db:
                    for tc_id, (res_id, res_name, res_content) in tool_results.items():
                        try:
                            result_parsed = json.loads(res_content) if isinstance(res_content, str) else res_content
                        except (json.JSONDecodeError, TypeError):
                            result_parsed = {"raw": res_content}
                        await save_tool_result(
                            db=store_db, tool_call_id=res_id, tool_name=res_name,
                            arguments={}, result=result_parsed, user_id=user_id,
                            chat_id=chat_id, source="agent",
                        )
            except Exception:
                pass
        asyncio.create_task(_persist_results())

        # Suspend the round on the deferred calls: checkpoint them as pending
        # completions and end this generator instead of blocking a worker
        # slot; the resume job continues once the last completion lands.
        if delegate_calls or ask_user_calls or background_calls or held_results:
            from app.services import deferred_completions
            from app.services.delegation import (
                current_delegation_depth,
                current_job_meta,
                delegation_entry,
                enqueue_delegation_children,
            )
            from app.services.tool_execution import prepare_agent_delegation

            entries: dict[str, dict[str, Any]] = {}

            # Delegations (issue #90): resolve targets and create sub-chats
            # before suspending; a failed prepare (unknown agent, permissions,
            # depth bound) records an immediate error result instead.
            prepared: list[dict[str, Any]] = []
            _ref_chat_for_delegates = None
            for tc in delegate_calls:
                args = safe_parse_arguments(tc["function"].get("arguments", ""))
                yield {
                    "type": "tool_start",
                    "tool_call_id": tc["id"],
                    "name": tc["function"]["name"],
                    "arguments": tc["function"].get("arguments", "{}"),
                    "description": build_tool_status(tc["function"]["name"], args, status_templates),
                }
                # Suspended delegations bypass execute_single_tool, so
                # {"$workbench": path} references resolve here — the child
                # must receive the parent's file content, not the sentinel.
                if workbench_refs.contains_reference(args):
                    if _ref_chat_for_delegates is None:
                        _ref_chat_for_delegates = (
                            await self.db.execute(select(Chat).where(Chat.id == chat_id))
                        ).scalar_one_or_none()
                    try:
                        args = await workbench_refs.resolve_references(
                            self.db, _ref_chat_for_delegates, user_id, args
                        )
                    except workbench_refs.ReferenceError_ as e:
                        error_content = json.dumps({"error": str(e)})
                        tool_results[tc["id"]] = (tc["id"], tc["function"]["name"], error_content)
                        self.db.add(Message(chat_id=chat_id, role="tool", content=error_content, tool_call_id=tc["id"], name=tc["function"]["name"]))
                        await self.db.commit()
                        yield {"type": "tool_end", "tool_call_id": tc["id"], "name": tc["function"]["name"], "result": error_content}
                        continue
                meta = _meta_by_name.get(tc["function"]["name"], {})
                prep = await prepare_agent_delegation(
                    self.db, user_id, meta.get("agent_id"), args, parent_chat_id=chat_id
                )
                if "error" in prep:
                    error_content = json.dumps(prep)
                    tool_results[tc["id"]] = (tc["id"], tc["function"]["name"], error_content)
                    self.db.add(Message(chat_id=chat_id, role="tool", content=error_content, tool_call_id=tc["id"], name=tc["function"]["name"]))
                    await self.db.commit()
                    yield {"type": "tool_end", "tool_call_id": tc["id"], "name": tc["function"]["name"], "result": error_content}
                else:
                    delegation = {
                        "tool_call_id": tc["id"],
                        "sub_chat_id": str(prep["sub_chat"].id),
                        "agent": f"{prep['agent'].namespace}/{prep['agent'].name}",
                        "content": prep["content"],
                    }
                    prepared.append(delegation)
                    entries[tc["id"]] = delegation_entry(delegation)

            # ask_user questions: a malformed call (no question) fails
            # immediately — never park the round on a question nobody can see.
            ask_events: list[dict[str, Any]] = []
            for tc in ask_user_calls:
                args = safe_parse_arguments(tc["function"].get("arguments", ""))
                if not isinstance(args, dict):
                    args = {}  # valid JSON but not an object (null, []): no question
                yield {
                    "type": "tool_start",
                    "tool_call_id": tc["id"],
                    "name": tc["function"]["name"],
                    "arguments": tc["function"].get("arguments", "{}"),
                    "description": build_tool_status(tc["function"]["name"], args, status_templates),
                }
                # Deferred like delegations, so {"$workbench": path} references
                # (a saved question, saved options) resolve here too.
                if workbench_refs.contains_reference(args):
                    if _ref_chat_for_delegates is None:
                        _ref_chat_for_delegates = (
                            await self.db.execute(select(Chat).where(Chat.id == chat_id))
                        ).scalar_one_or_none()
                    try:
                        args = await workbench_refs.resolve_references(
                            self.db, _ref_chat_for_delegates, user_id, args
                        )
                    except workbench_refs.ReferenceError_ as e:
                        error_content = json.dumps({"error": str(e)})
                        tool_results[tc["id"]] = (tc["id"], tc["function"]["name"], error_content)
                        self.db.add(Message(chat_id=chat_id, role="tool", content=error_content, tool_call_id=tc["id"], name=tc["function"]["name"]))
                        await self.db.commit()
                        yield {"type": "tool_end", "tool_call_id": tc["id"], "name": tc["function"]["name"], "result": error_content}
                        continue
                question = args.get("question")
                if not question or not isinstance(question, str):
                    error_content = json.dumps({"error": "ask_user requires a non-empty 'question' string"})
                    tool_results[tc["id"]] = (tc["id"], tc["function"]["name"], error_content)
                    self.db.add(Message(chat_id=chat_id, role="tool", content=error_content, tool_call_id=tc["id"], name=tc["function"]["name"]))
                    await self.db.commit()
                    yield {"type": "tool_end", "tool_call_id": tc["id"], "name": tc["function"]["name"], "result": error_content}
                    continue
                options = args.get("options")
                if isinstance(options, str):
                    # A saved options file resolves to its text: a JSON list.
                    try:
                        options = json.loads(options)
                    except (ValueError, TypeError):
                        options = None
                if not (isinstance(options, list) and all(isinstance(o, str) for o in options)):
                    options = None
                entry: dict[str, Any] = {
                    "completer": deferred_completions.HUMAN_INPUT,
                    "question": question,
                    "options": options,
                }
                deadline = deferred_completions.deadline_from_now(
                    settings.ask_user_timeout_seconds
                )
                if deadline:
                    entry["expires_at"] = deadline
                entries[tc["id"]] = entry
                ask_events.append({
                    "type": "input_required",
                    "tool_call_id": tc["id"],
                    "question": question,
                    "options": options,
                    "expires_at": deadline,
                })

            # Background runs the model waits on (run_in_background wait=true):
            # the job is queued only after the checkpoint exists, like
            # delegation children. A malformed call fails immediately.
            background_jobs: list[tuple[str, str, str, str]] = []  # (tool_call_id, job_id, code, description)
            _ref_chat = None
            for tc in background_calls:
                args = safe_parse_arguments(tc["function"].get("arguments", ""))
                if not isinstance(args, dict):
                    args = {}
                yield {
                    "type": "tool_start",
                    "tool_call_id": tc["id"],
                    "name": tc["function"]["name"],
                    "arguments": tc["function"].get("arguments", "{}"),
                    "description": build_tool_status(tc["function"]["name"], args, status_templates),
                }
                # {"$workbench": path} references resolve here exactly as the
                # inline path (execute_single_tool) resolves them, so a saved
                # script runs the same whether or not the model waits on it.
                if workbench_refs.contains_reference(tc["function"].get("arguments", "")):
                    if _ref_chat is None:
                        _ref_chat = (await self.db.execute(select(Chat).where(Chat.id == chat_id))).scalar_one_or_none()
                    try:
                        args = await workbench_refs.resolve_references(self.db, _ref_chat, user_id, args)
                    except workbench_refs.ReferenceError_ as e:
                        error_content = json.dumps({"error": str(e)})
                        tool_results[tc["id"]] = (tc["id"], tc["function"]["name"], error_content)
                        self.db.add(Message(chat_id=chat_id, role="tool", content=error_content, tool_call_id=tc["id"], name=tc["function"]["name"]))
                        await self.db.commit()
                        yield {"type": "tool_end", "tool_call_id": tc["id"], "name": tc["function"]["name"], "result": error_content}
                        continue
                code = args.get("code")
                description = str(args.get("description") or "background run")
                if not code or not isinstance(code, str) or not code.strip() or not settings.code_execution_enabled:
                    error_content = json.dumps({"error": (
                        "Code execution is disabled on this deployment." if not settings.code_execution_enabled
                        else "run_in_background requires non-empty 'code'"
                    )})
                    tool_results[tc["id"]] = (tc["id"], tc["function"]["name"], error_content)
                    self.db.add(Message(chat_id=chat_id, role="tool", content=error_content, tool_call_id=tc["id"], name=tc["function"]["name"]))
                    await self.db.commit()
                    yield {"type": "tool_end", "tool_call_id": tc["id"], "name": tc["function"]["name"], "result": error_content}
                    continue
                job_id = str(uuid.uuid4())
                entry = {
                    "completer": deferred_completions.BACKGROUND_JOB,
                    "job_id": job_id,
                    "description": description,
                }
                deadline = deferred_completions.deadline_from_now(
                    settings.code_execution_timeout + settings.background_job_grace_seconds
                )
                if deadline:
                    entry["expires_at"] = deadline
                entries[tc["id"]] = entry
                background_jobs.append((tc["id"], job_id, code, description))

            # Results an on_tool_result hook holds for the person: asked like
            # an ask_user question (approve / decline), answered over the
            # same API (or the tool approval endpoint).
            for tc, verdict in held_results:
                entry = deferred_completions.result_review_entry(
                    tool_name=tc["function"]["name"],
                    arguments=tc["function"].get("arguments", ""),
                    content=verdict.content,
                    reason=verdict.reason,
                    notice=verdict.notice,
                )
                entries[tc["id"]] = entry
                ask_events.append(deferred_completions.review_event(tc["id"], entry))

            if entries:
                # The channel the round's continuation streams on when it
                # resumes on its own (a background run finishing, a question
                # expiring, a sub-agent reporting): a queued turn's own job
                # channel; for an inline turn, which has none, a fresh one —
                # recorded as the chat's reconnect channel below.
                round_channel = job_channel or str(uuid.uuid4())
                row = await deferred_completions.suspend_round(
                    self.db,
                    chat_id=chat_id,
                    user_id=user_id,
                    channel_id=round_channel,
                    entries=entries,
                    conversation_context={
                        "provider": provider,
                        "model": model,
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                        "tools": tools,
                        "status_templates": status_templates,
                        "agent_label": agent_label,
                        "tool_iteration_depth": depth,
                        "delegation_depth": current_delegation_depth.get(),
                        # The API key the run acts through (if any): the
                        # resume keeps acting through it, whoever or
                        # whatever (an expiry sweep) completes the round.
                        "api_key_id": current_api_key_id(),
                        # Job-level fields the resume job must inherit:
                        # batch Execution row, stream TTL, and (when this
                        # conversation is itself a delegated child) the
                        # parent checkpoint to report to on completion.
                        **current_job_meta.get(),
                    },
                )
                if job_channel is None:
                    await self.db.execute(
                        update(Chat)
                        .where(Chat.id == uuid.UUID(str(chat_id)))
                        .values(active_channel_id=round_channel)
                    )
                    await self.db.commit()
                # Children only after the checkpoint exists — a fast child
                # must never report against a row that isn't there yet.
                if prepared:
                    await enqueue_delegation_children(
                        pending_completion_id=str(row.id),
                        delegations=prepared,
                        user_id=user_id,
                        user_token=user_token,
                        delegation_depth=current_delegation_depth.get(),
                    )
                if background_jobs:
                    from app.services import chat_wakeups

                    for tool_call_id, job_id, code, description in background_jobs:
                        try:
                            started = await chat_wakeups.start_background_job(
                                chat_id, user_id, code, description,
                                tool_call_id=tool_call_id, pending_completion_id=str(row.id),
                                job_id=job_id,
                            )
                        except Exception as e:
                            # The round is already parked on this entry: a run
                            # that never started completes it with the queue
                            # error now, rather than leaving the chat waiting
                            # for the deadline and a misleading timeout.
                            logger.exception("Background run %s could not be queued", job_id)
                            await deferred_completions.complete(
                                str(row.id), tool_call_id,
                                json.dumps({"job_id": job_id, "error": f"Background run could not be queued: {e}"}),
                                user_token=user_token,
                                screen=False,  # Sinas' own notice
                            )
                            yield {
                                "type": "background_job_failed",
                                "tool_call_id": tool_call_id,
                                "job_id": job_id,
                                "error": f"Background run could not be queued: {e}",
                            }
                            continue
                        yield {
                            "type": "background_job_started",
                            "tool_call_id": tool_call_id,
                            "job_id": started.get("job_id", job_id),
                            "description": description,
                            "pending_completion_id": str(row.id),
                        }
                for event in ask_events:
                    yield {**event, "pending_completion_id": str(row.id)}
                if prepared:
                    # Kept for stream consumers that predate the unification.
                    yield {
                        "type": "delegation_pending",
                        "tool_call_ids": [d["tool_call_id"] for d in prepared],
                    }
                yield {
                    "type": deferred_completions.ROUND_SUSPENDED,
                    "pending_completion_id": str(row.id),
                    "tool_call_ids": list(entries),
                    "channel_id": round_channel,
                }
                return
            # Every deferred call failed before suspending — fall through to
            # the regular follow-up turn with their error results.

        # Follow-up LLM turn — extracted so the delegate-resume job (issue
        # #90) can re-enter the tool round from persisted state.
        tool_summary = (
            ", ".join(f"{r[1]}" for r in tool_results.values())[:500]
            if tool_results
            else "tool results"
        )
        async for chunk in self._stream_followup_after_tools(
            chat_id=chat_id,
            user_id=user_id,
            user_token=user_token,
            provider=provider,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            permissions=permissions,
            status_templates=status_templates,
            depth=depth,
            agent_label=agent_label,
            tool_summary=tool_summary,
        ):
            yield chunk

    async def _stream_followup_after_tools(
        self,
        *,
        chat_id: str,
        user_id: str,
        user_token: str,
        provider: Optional[str],
        model: Optional[str],
        temperature: float,
        max_tokens: Optional[int],
        tools: list[dict[str, Any]],
        permissions: Optional[dict[str, bool]] = None,
        status_templates: dict[str, str] = {},
        depth: int = 0,
        agent_label: Optional[str] = None,
        tool_summary: str = "tool results",
    ) -> AsyncIterator[dict[str, Any]]:
        """Rebuild the conversation from the DB and stream the next LLM turn.

        The second half of a tool round — everything after the tool results
        are persisted as Message rows. Called inline by _handle_tool_calls,
        and re-entered by execute_agent_delegate_resume_job once suspended
        sub-agents have reported back (issue #90).

        This is the tool-round boundary: the conversation is rebuilt from
        the DB here, which is also what makes mid-turn injection work — a
        user message persisted while the round ran is picked up now. The
        cooperative interrupt is checked at the same point.
        """
        from app.services import chat_steering

        await chat_steering.refresh_chat_lock(chat_id)  # heartbeat at the round boundary
        if await chat_steering.consume_interrupt(chat_id):
            self.db.add(
                Message(chat_id=chat_id, role="system", content=chat_steering.INTERRUPT_MARKER)
            )
            await self.db.commit()
            yield {"type": "interrupted", "content": chat_steering.INTERRUPT_MARKER}
            return

        result_chat = await self.db.execute(select(Chat).where(Chat.id == chat_id))
        chat = result_chat.scalar_one_or_none()

        agent = None
        if chat and chat.agent_id:
            agent = await self.db.get(Agent, chat.agent_id)

        # Same builder as a fresh send (issue #225): the window, the rolling
        # compaction summary and older-tool-result compaction apply at every
        # round boundary, so a long autonomous turn can't outgrow the context
        # the way a fresh send on the same chat never would.
        template_vars = None
        if chat and chat.chat_metadata and "agent_input" in chat.chat_metadata:
            template_vars = chat.chat_metadata["agent_input"]
        template_vars = merge_user_template_context(
            template_vars, await load_user_context(self.db, user_id)
        )
        # The rebuild below reads everything injected so far: those are
        # answered by this turn, not by the end-of-turn drain.
        await chat_steering.take_injections(chat_id)
        updated_messages = (
            await build_conversation_history(
                db=self.db,
                chat=chat,
                skill_converter=self.skill_converter,
                inject_context=False,
                user_id=user_id,
                template_variables=template_vars,
                provider_type=None,
            )
            if chat
            else []
        )

        _agent_label = (
            f"{chat.agent_namespace}/{chat.agent_name}"
            if chat and chat.agent_namespace and chat.agent_name
            else None
        )
        llm_provider = await create_provider(
            provider,
            model,
            self.db,
            usage_context={
                "user_id": user_id,
                "chat_id": chat_id,
                "agent": _agent_label,
                "source": "chat",
            },
            overrides=agent.provider_overrides if agent else None,
        )

        clean_tools = strip_tool_metadata(tools)

        # Stream the response after tool execution
        full_content = ""
        tool_calls_list = []

        def _followup_attributes() -> dict[str, Any]:
            # Input: a summary of the tool results fed back to the LLM
            return {
                "gen_ai.request.model": model or "",
                "gen_ai.system": provider or "",
                otel_attr("span_type"): "llm",
                otel_attr("input"): f"Follow-up after tools: {tool_summary}",
                otel_attr("output"): full_content if full_content else "",
                otel_attr("thread_id"): chat_id,
                otel_attr("user_id"): user_id,
                otel_attr("labels"): json.dumps([f"agent:{agent_label}"]) if agent_label else "[]",
            }

        _llm_start = time.time_ns()
        _followup_usage = None
        try:
            # A rate limit (or an unavailable model API) here would throw
            # away every tool call of the turn so far: retried within bounds,
            # before anything streamed (app/services/llm_retry.py, #131).
            async for chunk in stream_with_retry(
                lambda: llm_provider.stream(
                    messages=updated_messages,
                    model=model,
                    tools=clean_tools,
                    temperature=temperature,
                    max_tokens=max_tokens,
                ),
                chat_id=chat_id,
            ):
                if chunk.get("usage"):
                    _followup_usage = chunk["usage"]

                if chunk.get("content"):
                    if isinstance(chunk["content"], str):
                        full_content += chunk["content"]
                    else:
                        chunk["content"] = None

                if chunk.get("tool_calls"):
                    for tc in chunk["tool_calls"]:
                        accumulate_tool_call_delta(tool_calls_list, tc)

                yield chunk
        except Exception as exc:
            _record_llm_span(_llm_start, _followup_attributes(), _followup_usage, error=exc)
            raise

        # Record the follow-up LLM call as a span
        _record_llm_span(_llm_start, _followup_attributes(), _followup_usage)

        final_tool_calls = tool_calls_list if tool_calls_list else None

        call_verdicts = None
        if final_tool_calls:
            final_tool_calls = validate_tool_calls(final_tool_calls)
            call_verdicts = await self._screen_tool_calls(chat_id, user_id, final_tool_calls)
            for tc in final_tool_calls:
                args = safe_parse_arguments(tc["function"].get("arguments", ""))
                tc["description"] = build_tool_status(tc["function"]["name"], args, status_templates)

            # Persist intermediate assistant message (content + tool_calls) so
            # reasoning tokens visible during streaming survive the server refresh.
            intermediate_msg = Message(
                chat_id=chat_id,
                role="assistant",
                content=full_content if full_content else None,
                tool_calls=final_tool_calls,
            )
            self.db.add(intermediate_msg)
            await self.db.commit()

            if depth >= settings.max_tool_iterations:
                logger.warning(
                    "Tool iteration limit (%d) reached for chat %s — stopping",
                    settings.max_tool_iterations,
                    chat_id,
                )
                yield {
                    "type": "error",
                    "error": f"Tool iteration limit ({settings.max_tool_iterations}) reached. Stopping to prevent runaway loops.",
                }
                return

            # Check approval requirements for recursive tool calls too
            approval_needed = await check_approval_requirements(
                db=self.db,
                tool_calls=final_tool_calls,
                chat_id=chat_id,
                user_id=user_id,
                message_id=str(intermediate_msg.id),
                messages=updated_messages,
                provider=provider,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=tools,
                call_verdicts=call_verdicts,
            )

            if approval_needed:
                # check_approval_requirements already resolved rules and
                # created the PendingToolApproval rows — announce each.
                for entry in approval_needed:
                    yield {"type": "approval_required", **entry}
                return

            async for result_chunk in self._handle_tool_calls(
                chat_id=chat_id,
                user_id=user_id,
                user_token=user_token,
                messages=updated_messages,
                tool_calls=final_tool_calls,
                provider=provider,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=tools,
                status_templates=status_templates,
                depth=depth + 1,
                agent_label=agent_label,
                blocked_tool_calls=call_verdicts.blocked if call_verdicts else None,
            ):
                yield result_chunk
            return

        # Run assistant hooks on the final response (after all tool calls complete)
        final_content = full_content
        if final_content:
            chat = await self.db.get(Chat, uuid.UUID(str(chat_id)))
            agent = None
            if chat and chat.agent_id:
                agent = await self.db.get(Agent, chat.agent_id)

            if agent and agent.hooks and agent.hooks.get("on_assistant_message"):
                hook_result = await run_hooks(
                    hooks=agent.hooks["on_assistant_message"],
                    message_content=final_content,
                    message_role="assistant",
                    chat_id=chat_id,
                    agent_namespace=agent.namespace,
                    agent_name=agent.name,
                    user_id=user_id,
                    session_key=getattr(chat, "session_key", None),
                )
                if hook_result.blocked:
                    final_content = hook_result.reply or "Response blocked by hook"
                elif hook_result.mutated_content:
                    final_content = hook_result.mutated_content

        # Only save if there's actual content (avoid empty assistant messages)
        if final_content:
            final_message = Message(
                chat_id=chat_id, role="assistant", content=final_content
            )
            self.db.add(final_message)
            await self.db.commit()
            await self.db.refresh(final_message)

    async def _log_request(
        self,
        user_id: str,
        chat_id: str,
        message_id: str,
        provider: str,
        model: str,
        messages: list[dict[str, Any]],
        response: dict[str, Any],
        latency_ms: int,
    ):
        """Log LLM request for analytics (no-op, handled by middleware)."""
        pass
