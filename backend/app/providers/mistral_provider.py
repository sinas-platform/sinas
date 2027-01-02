"""Mistral AI LLM provider implementation."""
from collections.abc import AsyncIterator
from typing import Any, Optional

from .base import BaseLLMProvider, for_sdk_call, reasoning_text
from .clients import secret_id, shared_client
from .openai_provider import CHAT_CREATE_PARAMS, openai_client

# The caller kwargs a Mistral request passes on.
_PASSTHROUGH = ("top_p", "random_seed", "safe_prompt", "response_format")

# Models that refused a temperature (Mistral's error 3051: "temperature is
# controlled by reasoning_effort for this model"): asked again without one,
# and from then on sent without one, in this process.
_NO_TEMPERATURE: set[str] = set()


def _refuses_temperature(error: Exception) -> bool:
    body = getattr(error, "body", None)
    code = body.get("code") if isinstance(body, dict) else None
    return getattr(error, "status_code", None) == 400 and (
        str(code) == "3051" or "controlled by reasoning_effort" in str(error))


def _split_content(content: Any) -> tuple[Optional[str], Optional[str]]:
    """(text, thinking) from a delta's content.

    Usually a string. Mistral's reasoning models (Magistral) send a list of
    chunks instead, the thinking as `{"type": "thinking", "thinking": [...]}`
    and the answer as `{"type": "text", "text": ...}`.
    """
    if not content:
        return None, None
    if isinstance(content, str):
        return content, None
    text, thinking = [], []
    for part in content if isinstance(content, list) else []:
        part = part if isinstance(part, dict) else getattr(part, "model_dump", lambda: {})()
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            text.append(part["text"])
        elif part.get("type") == "thinking":
            inner = part.get("thinking")
            for item in inner if isinstance(inner, list) else [inner]:
                value = item.get("text") if isinstance(item, dict) else item
                if isinstance(value, str):
                    thinking.append(value)
    return "".join(text) or None, "".join(thinking) or None


class MistralProvider(BaseLLMProvider):
    """
    Mistral AI provider using OpenAI-compatible API.

    Mistral supports the OpenAI chat completions format with additional features:
    - Vision (image_url chunks)
    - Audio (input_audio chunks)
    - Documents (document_url chunks)
    - Function calling
    """

    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None):
        super().__init__(api_key, base_url)
        # Use OpenAI client with Mistral endpoint
        base_url = base_url or "https://api.mistral.ai/v1"
        self.client = shared_client(
            ("openai", secret_id(api_key), base_url),
            lambda: openai_client(api_key=api_key, base_url=base_url),
        )

    async def _create(self, params: dict[str, Any]):
        """The chat completions call. A model whose temperature is set by its
        reasoning effort refuses any temperature but 1.0: the agent's
        temperature is then left out (the model's own setting applies)."""
        if params.get("model") in _NO_TEMPERATURE:
            params.pop("temperature", None)
        try:
            return await self.client.chat.completions.create(**for_sdk_call(params, CHAT_CREATE_PARAMS))
        except Exception as e:
            if "temperature" not in params or not _refuses_temperature(e):
                raise
            _NO_TEMPERATURE.add(params["model"])
            params.pop("temperature")
            return await self.client.chat.completions.create(**for_sdk_call(params, CHAT_CREATE_PARAMS))

    async def complete(
        self,
        messages: list[dict[str, Any]],
        model: str,
        tools: Optional[list[dict[str, Any]]] = None,
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        **kwargs,
    ) -> dict[str, Any]:
        """Generate a completion using Mistral API."""
        params = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
        }

        if max_tokens:
            params["max_tokens"] = max_tokens

        if tools:
            params["tools"] = tools
            params["tool_choice"] = kwargs.get("tool_choice", "auto")

        # The provider's extra_params, the agent's effort (reasoning_effort),
        # then the caller's kwargs, each over the one before.
        self._with_defaults(params, {k: kwargs[k] for k in _PASSTHROUGH if k in kwargs})

        self._add_context_headers(params)
        response = await self._create(params)

        message = response.choices[0].message
        # A reasoning model's answer is a list of chunks, its thinking among
        # them: only the text is the message's content (a list there failed
        # to store, so every non-streamed run of such a model errored).
        text, _thinking = _split_content(message.content)

        result = {
            "content": text or "",
            "tool_calls": None,
            "usage": self.extract_usage(response),
            "finish_reason": response.choices[0].finish_reason,
        }

        if message.tool_calls:
            result["tool_calls"] = self.format_tool_calls(message.tool_calls)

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
        """Generate a streaming completion using Mistral API."""
        params = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }

        if max_tokens:
            params["max_tokens"] = max_tokens

        if tools:
            params["tools"] = tools
            params["tool_choice"] = kwargs.get("tool_choice", "auto")

        # The provider's extra_params, the agent's effort (reasoning_effort),
        # then the caller's kwargs, each over the one before.
        self._with_defaults(params, {k: kwargs[k] for k in _PASSTHROUGH if k in kwargs})

        self._add_context_headers(params)
        stream = await self._create(params)

        # Collect tool calls across chunks
        tool_calls_buffer = {}

        async for chunk in stream:
            # Mistral includes usage on the final stream chunk
            usage = self.extract_usage(chunk) if getattr(chunk, "usage", None) else None

            if not chunk.choices:
                if usage:
                    yield {
                        "content": None,
                        "tool_calls": None,
                        "finish_reason": None,
                        "usage": usage,
                    }
                continue

            delta = chunk.choices[0].delta
            text, thinking = _split_content(delta.content)

            chunk_data = {
                "content": text,
                "tool_calls": None,
                "finish_reason": chunk.choices[0].finish_reason,
            }

            thinking = thinking or reasoning_text(delta)
            if thinking:
                chunk_data["thinking"] = thinking

            if usage:
                chunk_data["usage"] = usage

            if delta.tool_calls:
                # Buffer tool calls
                for tool_call in delta.tool_calls:
                    idx = tool_call.index
                    if idx not in tool_calls_buffer:
                        # Generate fallback ID if not provided
                        call_id = tool_call.id if tool_call.id else f"call_{idx}"
                        tool_calls_buffer[idx] = {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        }

                    if tool_call.id:
                        tool_calls_buffer[idx]["id"] = tool_call.id

                    if tool_call.function:
                        if tool_call.function.name:
                            tool_calls_buffer[idx]["function"]["name"] = tool_call.function.name
                        if tool_call.function.arguments:
                            tool_calls_buffer[idx]["function"][
                                "arguments"
                            ] += tool_call.function.arguments

            # When streaming finishes, include complete tool calls
            if chunk_data["finish_reason"] and tool_calls_buffer:
                chunk_data["tool_calls"] = list(tool_calls_buffer.values())

            yield chunk_data

    def format_tool_calls(self, tool_calls: Any) -> list[dict[str, Any]]:
        """Convert Mistral/OpenAI tool call format to standard format."""
        result = []
        for idx, tool_call in enumerate(tool_calls):
            # Generate fallback ID if not provided
            call_id = tool_call.id if tool_call.id else f"call_{idx}"
            result.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": tool_call.function.name,
                        "arguments": tool_call.function.arguments,
                    },
                }
            )
        return result

    def extract_usage(self, response: Any) -> dict[str, int]:
        """Extract token usage from Mistral response."""
        if hasattr(response, "usage") and response.usage:
            return {
                "prompt_tokens": response.usage.prompt_tokens or 0,
                "completion_tokens": response.usage.completion_tokens or 0,
                "total_tokens": response.usage.total_tokens or 0,
            }
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
