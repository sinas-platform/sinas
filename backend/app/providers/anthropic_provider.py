"""Anthropic LLM provider implementation."""
import copy
import inspect
import json
from collections.abc import AsyncIterator
from typing import Any, Optional

from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient
from anthropic.resources.messages import AsyncMessages

from .base import BaseLLMProvider, for_sdk_call, request_body
from .clients import guard_client, secret_id, shared_client

# The fields `messages.create` / `messages.stream` take as keywords; any other
# (from `extra_params`) goes in `extra_body` (base.for_sdk_call).
_CREATE_PARAMS = frozenset(inspect.signature(AsyncMessages.create).parameters) - {"self"}
_STREAM_PARAMS = frozenset(inspect.signature(AsyncMessages.stream).parameters) - {"self"}


def anthropic_client(
    *, api_key: Optional[str], base_url: Optional[str], http_client: Any = None, **options: Any
) -> AsyncAnthropic:
    """The SDK client an `AnthropicProvider` talks through.

    It sends trace context only when the provider asks (`propagate_context`).
    Since anthropic 1.14.0 the SDK sends its own: its call span's
    `traceparent`, and the current `baggage` with it, on every request,
    unless its `open_telemetry` option says `propagation: False`. That is set
    here, keeping the rest of the option as the SDK resolved it (its spans,
    and the `ANTHROPIC_OPEN_TELEMETRY*` variables). The HTTP client's guard
    drops whatever an SDK sends unasked, whatever the SDK version.
    """
    client = AsyncAnthropic(
        api_key=api_key,
        base_url=base_url,
        http_client=guard_client(http_client or DefaultAsyncHttpxClient()),
        **options,
    )
    telemetry = getattr(client, "open_telemetry", None)  # anthropic >= 1.14.0
    if isinstance(telemetry, dict) and telemetry.get("propagation"):
        client = client.with_options(open_telemetry={**telemetry, "propagation": False})
    return client


class UnsupportedOutputSchema(ValueError):
    """An agent output schema that Claude's native structured outputs can't
    express. Raised before any request is sent, with the offending path."""


_SUBSCHEMA_MAPS = ("properties", "$defs", "definitions")
_SUBSCHEMA_LISTS = ("anyOf", "oneOf", "allOf", "prefixItems")
_SUBSCHEMA_SINGLE = ("not", "if", "then", "else", "contains")


def _is_object_schema(schema: dict[str, Any]) -> bool:
    kind = schema.get("type")
    if kind == "object" or (isinstance(kind, list) and "object" in kind):
        return True
    # Untyped schemas still describe objects when they carry object keywords;
    # a bare `{"additionalProperties": {...}}` is a map and must be caught here,
    # not sent to the API to 400 without a path.
    return "type" not in schema and (
        "properties" in schema or "additionalProperties" in schema
    )


def close_object_schemas(schema: Any, path: str = "$") -> Any:
    """Return a copy of `schema` that native structured outputs will accept.

    The one rule the API enforces on hand-written schemas: EVERY object,
    nested ones included, must set `additionalProperties: false` (verified
    live — a top-level-only fix still 400s on a nested object). `required`
    is not needed, so optional fields stay optional and are left alone.

    Unset -> filled in. An object that explicitly allows extra keys (`true`,
    or a schema, i.e. a free-form map) can't be expressed at all, and forcing
    `false` would silently turn the map into an always-empty object — that is
    an error naming the path instead of a changed contract.

    Always a deep copy: callers pass schemas that are still attached to the
    agent's stored output_schema, and editing them in place would write
    through to the ORM object.
    """
    if isinstance(schema, list):
        return [close_object_schemas(item, f"{path}[{i}]") for i, item in enumerate(schema)]
    if not isinstance(schema, dict):
        return schema

    out = {key: copy.deepcopy(value) for key, value in schema.items()}

    if _is_object_schema(out):
        extra = out.get("additionalProperties", None)
        if extra is None:
            out["additionalProperties"] = False
        elif extra is not False:
            raise UnsupportedOutputSchema(
                f"Output schema object at {path} allows arbitrary extra keys "
                f"(additionalProperties: {json.dumps(extra)}), which Claude's "
                f"native structured outputs cannot express. Give it explicit "
                f"properties, or model the map as an array of "
                f"{{key, value}} objects."
            )

    for key in _SUBSCHEMA_MAPS:
        if isinstance(out.get(key), dict):
            out[key] = {
                name: close_object_schemas(sub, f"{path}.{key}.{name}" if key != "properties" else f"{path}.{name}")
                for name, sub in out[key].items()
            }
    for key in _SUBSCHEMA_LISTS:
        if isinstance(out.get(key), list):
            out[key] = [
                close_object_schemas(sub, f"{path}.{key}[{i}]")
                for i, sub in enumerate(out[key])
            ]
    for key in _SUBSCHEMA_SINGLE:
        if isinstance(out.get(key), dict):
            out[key] = close_object_schemas(out[key], f"{path}.{key}")
    if isinstance(out.get("items"), (dict, list)):
        out["items"] = close_object_schemas(out["items"], f"{path}[]")

    return out


class AnthropicProvider(BaseLLMProvider):
    """Anthropic (Claude) API provider."""

    supports_batch = True

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        enable_prompt_caching: bool = True,
    ):
        super().__init__(api_key, base_url)
        self.client = shared_client(
            ("anthropic", secret_id(api_key), base_url),
            lambda: anthropic_client(api_key=api_key, base_url=base_url),
        )
        self.enable_prompt_caching = enable_prompt_caching

    async def complete(
        self,
        messages: list[dict[str, Any]],
        model: str,
        tools: Optional[list[dict[str, Any]]] = None,
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        **kwargs,
    ) -> dict[str, Any]:
        """Generate a completion using Anthropic API."""
        # Convert OpenAI-style messages to Anthropic format
        system_message, filtered_messages = self._convert_messages_to_anthropic(messages)

        # SDK >=1.0.0 removed the sampling knobs (temperature/top_p/top_k) from
        # the Messages API entirely — passing them is a TypeError. The
        # `temperature` argument is kept for provider-interface compatibility
        # and deliberately ignored.
        params = {
            "model": model,
            "messages": filtered_messages,
            "max_tokens": max_tokens or 16384,  # Anthropic requires max_tokens
        }

        if system_message:
            params["system"] = system_message

        if tools:
            # Convert OpenAI tool format to Anthropic format
            params["tools"] = self._convert_tools_to_anthropic(tools)

        # Structured outputs: native `output_config.format`, which guarantees
        # the answer is a text block of JSON matching the schema. This
        # replaced forced tool use (`tool_choice: {type: "tool"}`), which
        # Claude Opus 5.5 / Sonnet 5.5 / Fable 5.1 reject with a 400; native
        # structured outputs work on every current model (verified live
        # across Haiku 4.5 through Opus 5.5). Only when the request carries
        # no real tools — tool-using agents keep the prompt-based instruction.
        response_format = kwargs.get("response_format")
        if response_format and not tools and response_format.get("type") == "json_schema":
            schema = (response_format.get("json_schema") or {}).get("schema")
            if schema:
                params.setdefault("output_config", {})["format"] = {
                    "type": "json_schema",
                    "schema": close_object_schemas(schema),
                }

        # The provider's extra_params under what Sinas sends, and the
        # agent's effort (output_config.effort).
        self._with_defaults(params, {})

        if self.enable_prompt_caching:
            self._apply_cache_control(params)

        self._add_context_headers(params)

        try:
            response = await self.client.messages.create(**for_sdk_call(params, _CREATE_PARAMS))
        except ValueError as e:
            # The SDK refuses non-streaming requests whose ESTIMATED duration
            # exceeds its limit (derived from max_tokens and model speed).
            # Rather than encode any threshold ourselves, catch its guard and
            # accumulate a stream into the identical Message object.
            if "streaming" not in str(e).lower():
                raise
            async with self.client.messages.stream(**for_sdk_call(params, _STREAM_PARAMS)) as s:
                response = await s.get_final_message()

        # Extract content (Anthropic returns list of content blocks)
        content = ""
        tool_calls = []

        for idx, block in enumerate(response.content):
            if block.type == "text":
                content += block.text
            elif block.type == "tool_use":
                # Generate fallback ID if not provided
                call_id = block.id if block.id else f"toolu_{idx}"
                tool_calls.append({
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": block.name,
                        "arguments": self._serialize_args(block.input),
                    },
                })

        result = {
            "content": content if content else None,
            "tool_calls": tool_calls if tool_calls else None,
            "usage": self.extract_usage(response),
            "finish_reason": response.stop_reason,
        }

        return result

    async def stream(
        self,
        messages: list[dict[str, Any]],
        model: str,
        tools: Optional[list[dict[str, Any]]] = None,
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        **kwargs,
    ) -> AsyncIterator[dict[str, Any]]:
        """Generate a streaming completion using Anthropic API."""
        # Convert OpenAI-style messages to Anthropic format
        system_message, filtered_messages = self._convert_messages_to_anthropic(messages)

        # temperature deliberately not passed — removed from the SDK >=1.0.0
        # (see complete())
        params = {
            "model": model,
            "messages": filtered_messages,
            "max_tokens": max_tokens or 16384,
        }

        if system_message:
            params["system"] = system_message

        if tools:
            params["tools"] = self._convert_tools_to_anthropic(tools)

        # The provider's extra_params under what Sinas sends, and the
        # agent's effort (output_config.effort).
        self._with_defaults(params, {})

        if self.enable_prompt_caching:
            self._apply_cache_control(params)

        self._add_context_headers(params)

        # Track tool calls being built across chunks
        current_tool_calls = {}
        current_content = ""

        # Token usage arrives in message_start (input + cache counts) and
        # message_delta (cumulative output); emitted on the final chunk.
        input_tokens = 0
        output_tokens = 0
        cache_read_tokens = 0
        cache_write_tokens = 0
        # The message's stop_reason (message_delta), repeated on the final
        # chunk so the last finish_reason a consumer sees is the real one.
        stop_reason = None

        async with self.client.messages.stream(**for_sdk_call(params, _STREAM_PARAMS)) as stream:
            async for event in stream:
                chunk_data = {
                    "content": None,
                    "tool_calls": None,
                    "finish_reason": None,
                }

                if event.type == "message_start":
                    usage = getattr(event.message, "usage", None)
                    if usage:
                        input_tokens = getattr(usage, "input_tokens", 0) or 0
                        output_tokens = getattr(usage, "output_tokens", 0) or 0
                        cache_read_tokens = getattr(usage, "cache_read_input_tokens", 0) or 0
                        cache_write_tokens = getattr(usage, "cache_creation_input_tokens", 0) or 0

                elif event.type == "content_block_start":
                    if event.content_block.type in ("thinking", "redacted_thinking"):
                        # The model is thinking. On current Claude models it
                        # thinks by default, often for seconds before any
                        # text: say so at once, so a client can show it's
                        # working (the text follows as thinking deltas when
                        # the model shows it; it may not).
                        chunk_data["thinking"] = ""
                    elif event.content_block.type == "text":
                        pass  # Text will come in content_block_delta
                    elif event.content_block.type == "tool_use":
                        # Start tracking a new tool call
                        idx = event.index
                        call_id = event.content_block.id if event.content_block.id else f"toolu_{idx}"
                        current_tool_calls[idx] = {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": event.content_block.name,
                                "arguments": "",
                            },
                            "index": idx,
                        }

                elif event.type == "content_block_delta":
                    if getattr(event.delta, "type", None) == "thinking_delta":
                        chunk_data["thinking"] = event.delta.thinking
                    elif hasattr(event.delta, "text"):
                        chunk_data["content"] = event.delta.text
                        current_content += event.delta.text
                    elif hasattr(event.delta, "partial_json"):
                        # partial_json is an incremental delta, not cumulative
                        idx = event.index
                        if idx in current_tool_calls:
                            delta = event.delta.partial_json
                            # Accumulate for content_block_stop fallback
                            current_tool_calls[idx]["function"]["arguments"] += delta

                            if delta:
                                chunk_data["tool_calls"] = [{
                                    "id": current_tool_calls[idx]["id"],
                                    "type": "function",
                                    "function": {
                                        "name": current_tool_calls[idx]["function"]["name"],
                                        "arguments": delta,
                                    },
                                    "index": idx,
                                }]

                elif event.type == "content_block_stop":
                    # Emit completed tool call ONLY for empty-input tools (no deltas sent).
                    # Tools with arguments were already streamed via partial_json deltas.
                    idx = event.index
                    if idx in current_tool_calls:
                        tc = current_tool_calls[idx]
                        if not tc["function"]["arguments"]:
                            chunk_data["tool_calls"] = [{**tc, "index": idx}]

                elif event.type == "message_delta":
                    if hasattr(event.delta, "stop_reason") and event.delta.stop_reason:
                        chunk_data["finish_reason"] = event.delta.stop_reason
                        stop_reason = event.delta.stop_reason
                    usage = getattr(event, "usage", None)
                    if usage:
                        if getattr(usage, "output_tokens", None) is not None:
                            output_tokens = usage.output_tokens
                        if getattr(usage, "input_tokens", None) is not None:
                            input_tokens = usage.input_tokens

                elif event.type == "message_stop":
                    chunk_data["finish_reason"] = stop_reason or "stop"
                    # input_tokens excludes cache reads/writes; prompt_tokens
                    # includes them (see extract_usage).
                    prompt_tokens = input_tokens + cache_read_tokens + cache_write_tokens
                    chunk_data["usage"] = {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": output_tokens,
                        "total_tokens": prompt_tokens + output_tokens,
                        "cache_read_tokens": cache_read_tokens,
                        "cache_write_tokens": cache_write_tokens,
                    }

                yield chunk_data

    def _apply_effort(self, params: dict[str, Any]) -> None:
        """The agent's effort as Anthropic's `output_config.effort`.

        On current Claude models thinking is on by default and effort is the
        only control over how much the model thinks. Merged, not assigned:
        output_config also carries the structured-output `format`, and one
        must never erase the other.
        """
        if self.effort:
            params.setdefault("output_config", {})["effort"] = self.effort

    def _apply_cache_control(self, params: dict[str, Any]) -> None:
        """Mark prompt-cache breakpoints on the request (in place).

        Anthropic caches the request prefix up to each ``cache_control``
        marker (prefix order: tools, then system, then messages). Three
        breakpoints (of max 4 allowed): the last tool and the system prompt
        cover the static per-agent part; the last message gives a rolling
        breakpoint so each call in a tool loop reuses the previous call's
        cache. Prefixes shorter than the model's cacheable minimum are
        silently not cached — the markers are harmless then.
        """
        cache_control = {"type": "ephemeral"}

        tools = params.get("tools")
        if tools:
            tools[-1]["cache_control"] = cache_control

        system = params.get("system")
        if isinstance(system, str) and system:
            params["system"] = [
                {"type": "text", "text": system, "cache_control": cache_control}
            ]

        messages = params.get("messages")
        if messages:
            last = messages[-1]
            content = last.get("content")
            if isinstance(content, str):
                if content:
                    last["content"] = [
                        {"type": "text", "text": content, "cache_control": cache_control}
                    ]
            elif isinstance(content, list) and content:
                last_block = content[-1]
                if isinstance(last_block, dict):
                    # Copy instead of mutating: the block list may be shared
                    # with the caller's message objects.
                    last["content"] = [
                        *content[:-1],
                        {**last_block, "cache_control": cache_control},
                    ]

    def _convert_messages_to_anthropic(
        self, messages: list[dict[str, Any]]
    ) -> tuple[Optional[str], list[dict[str, Any]]]:
        """Convert OpenAI-style messages to Anthropic format.

        Anthropic requires:
        - Strict user/assistant alternation
        - First message must be user
        - No consecutive same-role messages

        Returns:
            Tuple of (system_message, converted_messages)
        """
        import json

        system_message = None
        converted_messages = []

        for msg in messages:
            role = msg.get("role")

            # Extract system message
            if role == "system":
                system_message = msg["content"]
                continue

            # Convert tool role to user with tool_result content
            if role == "tool":
                tool_call_id = msg.get("tool_call_id")
                # Skip tool results without valid tool_call_id (Anthropic requirement)
                if not tool_call_id or not isinstance(tool_call_id, str):
                    continue

                new_msg = {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_call_id,
                            "content": msg.get("content", ""),
                        }
                    ],
                }
                converted_messages.append(new_msg)
                continue

            # Convert assistant messages with tool_calls
            if role == "assistant" and msg.get("tool_calls"):
                content_blocks = []

                # Add text content if present
                if msg.get("content"):
                    content_blocks.append({"type": "text", "text": msg["content"]})

                # Add tool_use blocks
                for tool_call in msg["tool_calls"]:
                    function = tool_call.get("function", {})
                    arguments = function.get("arguments", "{}")

                    # Parse arguments if string
                    if isinstance(arguments, str):
                        try:
                            arguments = json.loads(arguments)
                        except json.JSONDecodeError:
                            arguments = {}

                    content_blocks.append({
                        "type": "tool_use",
                        "id": tool_call.get("id"),
                        "name": function.get("name"),
                        "input": arguments,
                    })

                converted_messages.append({"role": "assistant", "content": content_blocks})
                continue

            # Handle regular user/assistant messages
            if role in ["user", "assistant"]:
                content = msg.get("content")

                # Skip empty messages
                if not content:
                    continue

                # Handle multimodal content (list of content blocks)
                if isinstance(content, list):
                    new_msg = {"role": role, "content": content}
                else:
                    # Plain text content
                    new_msg = {"role": role, "content": content}

                converted_messages.append(new_msg)
                continue

        # Merge consecutive messages with same role (Anthropic requires alternation)
        merged_messages = []
        for msg in converted_messages:
            if merged_messages and merged_messages[-1]["role"] == msg["role"]:
                # Merge with previous message
                prev_content = merged_messages[-1]["content"]
                curr_content = msg["content"]

                # Convert both to list format for merging
                if isinstance(prev_content, str):
                    prev_content = [{"type": "text", "text": prev_content}]
                elif not isinstance(prev_content, list):
                    prev_content = [{"type": "text", "text": str(prev_content)}]

                if isinstance(curr_content, str):
                    curr_content = [{"type": "text", "text": curr_content}]
                elif not isinstance(curr_content, list):
                    curr_content = [{"type": "text", "text": str(curr_content)}]

                # Merge content blocks
                merged_messages[-1]["content"] = prev_content + curr_content
            else:
                merged_messages.append(msg)

        # Safety net: ensure every tool_use has a matching tool_result immediately after.
        # Anthropic requires tool_result in the user message right after the assistant
        # message containing tool_use. If missing, inject a synthetic error result.
        repaired = []
        for i, msg in enumerate(merged_messages):
            repaired.append(msg)
            if msg["role"] == "assistant":
                content = msg.get("content", [])
                if isinstance(content, list):
                    tool_use_ids = [
                        block["id"] for block in content
                        if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id")
                    ]
                    if tool_use_ids:
                        # Check if next message has matching tool_results
                        next_msg = merged_messages[i + 1] if i + 1 < len(merged_messages) else None
                        existing_result_ids = set()
                        if next_msg and next_msg.get("role") == "user":
                            next_content = next_msg.get("content", [])
                            if isinstance(next_content, list):
                                existing_result_ids = {
                                    block.get("tool_use_id") for block in next_content
                                    if isinstance(block, dict) and block.get("type") == "tool_result"
                                }

                        missing_ids = [tid for tid in tool_use_ids if tid not in existing_result_ids]
                        if missing_ids:
                            # Inject synthetic tool_result in a user message
                            synthetic_results = [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": tid,
                                    "content": "[Error: tool call was interrupted]",
                                }
                                for tid in missing_ids
                            ]
                            if next_msg and next_msg.get("role") == "user":
                                # Prepend to existing user message content
                                next_content = next_msg.get("content", [])
                                if isinstance(next_content, str):
                                    next_content = [{"type": "text", "text": next_content}]
                                next_msg["content"] = synthetic_results + next_content
                            else:
                                # Insert a new user message with just the tool_results
                                repaired.append({"role": "user", "content": synthetic_results})

        merged_messages = repaired

        # Ensure first message is user (Anthropic requirement)
        if merged_messages and merged_messages[0]["role"] != "user":
            merged_messages.insert(0, {"role": "user", "content": "Continue the conversation."})

        # Ensure last message is user (required by models that don't support prefill)
        if merged_messages and merged_messages[-1]["role"] != "user":
            merged_messages.append({"role": "user", "content": "Continue."})

        return system_message, merged_messages

    def _convert_tools_to_anthropic(self, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Convert OpenAI tool format to Anthropic format."""
        anthropic_tools = []
        for tool in tools:
            if tool.get("type") == "function":
                func = tool["function"]
                anthropic_tools.append({
                    "name": func["name"],
                    "description": func.get("description", ""),
                    "input_schema": func.get("parameters", {"type": "object", "properties": {}}),
                })
        return anthropic_tools

    def _serialize_args(self, args: Any) -> str:
        """Serialize tool arguments to JSON string."""
        import json
        if isinstance(args, str):
            return args
        return json.dumps(args)

    def format_tool_calls(self, tool_calls: Any) -> list[dict[str, Any]]:
        """Format tool calls (already in correct format from complete/stream)."""
        return tool_calls

    def extract_usage(self, response: Any) -> dict[str, int]:
        """Extract token usage from Anthropic response.

        Anthropic's input_tokens EXCLUDES tokens read from or written to the
        prompt cache; prompt_tokens here includes them (matching OpenAI
        semantics), with the cache portions also reported separately.
        """
        if hasattr(response, "usage") and response.usage:
            usage = response.usage
            cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
            cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
            prompt_tokens = (usage.input_tokens or 0) + cache_read + cache_write
            completion_tokens = usage.output_tokens or 0
            return {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
                "cache_read_tokens": cache_read,
                "cache_write_tokens": cache_write,
            }
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
        }

    # ── Message Batches API ───────────────────────────────────────────────

    def _build_batch_params(self, request: dict[str, Any]) -> dict[str, Any]:
        """Build per-request params for a batch item — same conversion and
        cache-control path as complete()/stream(), minus tools (batch mode
        is tool-less by contract)."""
        system_message, filtered_messages = self._convert_messages_to_anthropic(
            request["messages"]
        )
        # temperature deliberately not passed — removed from the SDK >=1.0.0
        # (see complete()); batch items use the same params schema
        params: dict[str, Any] = {
            "model": request["model"],
            "messages": filtered_messages,
            "max_tokens": request.get("max_tokens") or 16384,
        }
        if system_message:
            params["system"] = system_message
        # The provider's extra_params under what Sinas sends, and the
        # agent's effort (output_config.effort).
        self._with_defaults(params, {})
        if self.enable_prompt_caching:
            # Batch requests sharing an agent's system prompt can still land
            # opportunistic cache hits — the discounts stack.
            self._apply_cache_control(params)
        return request_body(params)

    async def submit_batch(self, requests: list[dict[str, Any]]) -> str:
        batch = await self.client.messages.batches.create(
            requests=[
                {"custom_id": req["custom_id"], "params": self._build_batch_params(req)}
                for req in requests
            ],
            extra_headers=self._sdk_request_headers() or None,
        )
        return batch.id

    async def get_batch_status(self, provider_batch_id: str) -> dict[str, Any]:
        batch = await self.client.messages.batches.retrieve(provider_batch_id)
        return {
            "status": batch.processing_status,
            "ended": batch.processing_status == "ended",
        }

    async def fetch_batch_results(self, provider_batch_id: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        # SDK-normalized statuses: succeeded | errored | canceled | expired
        status_map = {"canceled": "cancelled"}
        async for entry in await self.client.messages.batches.results(provider_batch_id):
            result_type = entry.result.type
            item: dict[str, Any] = {
                "custom_id": entry.custom_id,
                "status": status_map.get(result_type, result_type),
                "content": None,
                "usage": None,
                "error": None,
            }
            if result_type == "succeeded":
                message = entry.result.message
                item["content"] = "".join(
                    block.text for block in message.content if block.type == "text"
                )
                item["usage"] = self.extract_usage(message)
                item["finish_reason"] = getattr(message, "stop_reason", None)
            elif result_type == "errored":
                item["error"] = str(entry.result.error)
            elif result_type == "expired":
                item["error"] = "provider_batch_expired"
            results.append(item)
        return results

    async def cancel_batch(self, provider_batch_id: str) -> None:
        await self.client.messages.batches.cancel(provider_batch_id)
