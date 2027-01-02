"""The agent's effort and the provider's `extra_params`, on every provider type.

Before: `provider_overrides.effort` was validated for every agent but only
Anthropic had the setting, so on Gemini, OpenAI, Mistral or Ollama it was
silently dropped; and `config.extra_params` was read for Azure only. A Gemini
agent spent ~29k of its 32k max_tokens thinking on every call, with no way to
turn that down.

These check the request each provider actually sends: through the real SDK
client (or Ollama's HTTP client) into a mock transport, so a field that the
SDK would refuse, or drop, fails here.
"""

import json
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncAzureOpenAI, AsyncOpenAI

from app.providers import (
    AnthropicProvider,
    AzureOpenAIProvider,
    GeminiProvider,
    MistralProvider,
    OllamaProvider,
    OpenAIProvider,
)
from app.providers.base import fill_missing, for_sdk_call, request_body
from app.providers.factory import _apply_overrides, _build_provider
from app.providers.openai_provider import openai_client

MESSAGES = [{"role": "user", "content": "hi"}]

_CHAT_COMPLETION = {
    "id": "c1",
    "object": "chat.completion",
    "created": 0,
    "model": "m",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}

_STREAM = (
    'data: {"id":"c1","object":"chat.completion.chunk","created":0,"model":"m",'
    '"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
    "data: [DONE]\n\n"
)


class _Recorder:
    """A mock transport that records each request body and answers it."""

    def __init__(self, answer):
        self.bodies: list[dict] = []
        self.headers: list[httpx.Headers] = []
        self._answer = answer

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content or b"{}"))
        self.headers.append(request.headers)
        return self._answer(request)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def _openai_answer(request: httpx.Request) -> httpx.Response:
    if json.loads(request.content).get("stream"):
        return httpx.Response(200, text=_STREAM, headers={"content-type": "text/event-stream"})
    return httpx.Response(200, json=_CHAT_COMPLETION)


def _with_recorder(provider, client_class=AsyncOpenAI, **options):
    recorder = _Recorder(_openai_answer)
    provider.client = openai_client(
        client_class, api_key="k", http_client=recorder.client(), max_retries=0, **options
    )
    return recorder


def _openai_style_providers():
    return [
        ("openai", lambda: OpenAIProvider(api_key="k", base_url="https://api.test/v1")),
        ("gemini", lambda: GeminiProvider(api_key="k", base_url="https://gemini.test/v1beta/openai/")),
        ("mistral", lambda: MistralProvider(api_key="k", base_url="https://mistral.test/v1")),
    ]


OPENAI_STYLE = _openai_style_providers()
IDS = [name for name, _ in OPENAI_STYLE]


def _make(factory):
    provider = factory()
    recorder = _with_recorder(provider, base_url=provider.client.base_url)
    return provider, recorder


async def _stream(provider, **kwargs):
    async for _ in provider.stream(messages=MESSAGES, model="m", **kwargs):
        pass


# ------------------------------------------------ OpenAI-style: effort


class TestOpenAIStyleEffort:
    @pytest.mark.parametrize("name,factory", OPENAI_STYLE, ids=IDS)
    async def test_effort_reaches_the_request_as_reasoning_effort(self, name, factory):
        provider, recorder = _make(factory)
        _apply_overrides(provider, {"effort": "low"})
        await provider.complete(messages=MESSAGES, model="m")
        await _stream(provider)
        assert [b["reasoning_effort"] for b in recorder.bodies] == ["low", "low"]

    @pytest.mark.parametrize("name,factory", OPENAI_STYLE, ids=IDS)
    async def test_no_effort_sends_none(self, name, factory):
        provider, recorder = _make(factory)
        await provider.complete(messages=MESSAGES, model="m")
        assert "reasoning_effort" not in recorder.bodies[0]

    @pytest.mark.parametrize("level", ["none", "minimal", "max"])
    async def test_a_level_goes_as_set_for_the_api_to_judge(self, level):
        """Not mapped or dropped here: a level the model doesn't take is the
        API's 400, as loud as any other invalid request."""
        provider, recorder = _make(OPENAI_STYLE[0][1])
        _apply_overrides(provider, {"effort": level})
        await provider.complete(messages=MESSAGES, model="m")
        assert recorder.bodies[0]["reasoning_effort"] == level

    async def test_azure_sends_effort_and_drop_params_still_strips_it(self):
        provider = AzureOpenAIProvider(api_key="k", azure_endpoint="https://az.test")
        recorder = _with_recorder(
            provider, AsyncAzureOpenAI, api_version="2024-10-21", azure_endpoint="https://az.test"
        )
        _apply_overrides(provider, {"effort": "medium"})
        await provider.complete(messages=MESSAGES, model="m")
        assert recorder.bodies[0]["reasoning_effort"] == "medium"

        provider.drop_params = ["reasoning_effort"]
        await provider.complete(messages=MESSAGES, model="m")
        assert "reasoning_effort" not in recorder.bodies[1]

    async def test_openai_batch_items_carry_effort(self):
        provider = OpenAIProvider(api_key="k")
        provider.effort = "low"
        body = request_body(provider._prepare_params(
            model="m", messages=MESSAGES, temperature=0.7, max_tokens=None, tools=None, kwargs={}
        ))
        assert body["reasoning_effort"] == "low"


# ------------------------------------------- OpenAI-style: extra_params


class TestOpenAIStyleExtraParams:
    @pytest.mark.parametrize("name,factory", OPENAI_STYLE, ids=IDS)
    async def test_extra_params_reach_the_request(self, name, factory):
        provider, recorder = _make(factory)
        provider.extra_params = {"reasoning_effort": "low", "seed": 7}
        await provider.complete(messages=MESSAGES, model="m")
        await _stream(provider)
        for body in recorder.bodies:
            assert body["reasoning_effort"] == "low"
            assert body["seed"] == 7

    @pytest.mark.parametrize("name,factory", OPENAI_STYLE, ids=IDS)
    async def test_a_field_the_sdk_does_not_model_still_reaches_the_body(self, name, factory):
        """Passed as a keyword it would be a TypeError in the SDK."""
        provider, recorder = _make(factory)
        provider.extra_params = {
            "top_k": 40,
            "extra_body": {"google": {"thinking_config": {"thinking_budget": 1024}}},
        }
        await provider.complete(messages=MESSAGES, model="m")
        body = recorder.bodies[0]
        assert body["top_k"] == 40
        assert body["google"] == {"thinking_config": {"thinking_budget": 1024}}

    @pytest.mark.parametrize("name,factory", OPENAI_STYLE, ids=IDS)
    async def test_the_agent_effort_wins_over_extra_params(self, name, factory):
        provider, recorder = _make(factory)
        provider.extra_params = {"reasoning_effort": "high"}
        _apply_overrides(provider, {"effort": "low"})
        await provider.complete(messages=MESSAGES, model="m")
        assert recorder.bodies[0]["reasoning_effort"] == "low"

    @pytest.mark.parametrize("name,factory", OPENAI_STYLE, ids=IDS)
    async def test_extra_body_in_extra_params_also_goes_under(self, name, factory):
        """`extra_body` is only another spelling of request fields: its
        fields never override the agent's effort or what Sinas sends."""
        provider, recorder = _make(factory)
        provider.extra_params = {"extra_body": {"reasoning_effort": "high", "model": "x", "top_k": 4}}
        provider.effort = "low"
        await provider.complete(messages=MESSAGES, model="m")
        await _stream(provider)
        for body in recorder.bodies:
            assert (body["reasoning_effort"], body["model"], body["top_k"]) == ("low", "m", 4)

    async def test_caller_kwargs_win_over_both(self):
        provider, recorder = _make(OPENAI_STYLE[0][1])
        provider.extra_params = {"reasoning_effort": "high", "seed": 1}
        provider.effort = "low"
        await provider.complete(messages=MESSAGES, model="m", reasoning_effort="medium", seed=2)
        assert recorder.bodies[0]["reasoning_effort"] == "medium"
        assert recorder.bodies[0]["seed"] == 2

    @pytest.mark.parametrize("name,factory", OPENAI_STYLE, ids=IDS)
    async def test_extra_params_never_replace_what_sinas_sends(self, name, factory):
        provider, recorder = _make(factory)
        provider.extra_params = {"model": "other", "temperature": 0.1}
        await provider.complete(messages=MESSAGES, model="m", temperature=0.5)
        assert recorder.bodies[0]["model"] == "m"
        assert recorder.bodies[0]["temperature"] == 0.5

    async def test_a_request_never_changes_the_providers_settings(self):
        provider, _ = _make(OPENAI_STYLE[0][1])
        provider.extra_params = {"extra_body": {"a": {"b": 1}}, "top_k": 3}
        await provider.complete(messages=MESSAGES, model="m")
        await provider.complete(messages=MESSAGES, model="m")
        assert provider.extra_params == {"extra_body": {"a": {"b": 1}}, "top_k": 3}

    async def test_sinas_headers_win_over_extra_headers(self):
        provider, recorder = _make(OPENAI_STYLE[0][1])
        provider.identity_headers = {"X-User": "real"}
        provider.extra_params = {"extra_headers": {"x-user": "spoof", "X-Team": "t"}}
        await provider.complete(messages=MESSAGES, model="m")
        headers = recorder.headers[0]
        assert headers["x-user"] == "real"
        assert headers["x-team"] == "t"


# ---------------------------------------------------------------- Ollama


def _ollama(recorder):
    provider = OllamaProvider(base_url="http://ollama.test")
    client = recorder.client()
    provider._http = lambda: nullcontext(client)
    return provider


def _ollama_answer(request):
    final = {"message": {"content": "ok"}, "done": True, "prompt_eval_count": 1, "eval_count": 1}
    if json.loads(request.content).get("stream"):
        return httpx.Response(200, text=json.dumps(final) + "\n")
    return httpx.Response(200, json=final)


class TestOllama:
    @pytest.mark.parametrize("effort,think", [("low", "low"), ("high", "high"), ("none", False)])
    async def test_effort_is_sent_as_think(self, effort, think):
        recorder = _Recorder(_ollama_answer)
        provider = _ollama(recorder)
        _apply_overrides(provider, {"effort": effort})
        await provider.complete(messages=MESSAGES, model="m")
        await _stream(provider)
        assert [b["think"] for b in recorder.bodies] == [think, think]

    async def test_no_effort_sends_no_think(self):
        recorder = _Recorder(_ollama_answer)
        await _ollama(recorder).complete(messages=MESSAGES, model="m")
        assert "think" not in recorder.bodies[0]

    async def test_extra_params_reach_the_body_and_options(self):
        recorder = _Recorder(_ollama_answer)
        provider = _ollama(recorder)
        provider.extra_params = {
            "keep_alive": "10m",
            "options": {"num_ctx": 8192, "temperature": 0.0},
            "extra_headers": {"X-Team": "t"},
        }
        await provider.complete(messages=MESSAGES, model="m", temperature=0.5, max_tokens=50)
        await _stream(provider, temperature=0.5, max_tokens=50)
        for body, headers in zip(recorder.bodies, recorder.headers, strict=True):
            assert body["keep_alive"] == "10m"
            assert body["options"]["num_ctx"] == 8192
            # what Sinas sends wins
            assert body["options"]["temperature"] == 0.5
            assert body["options"]["num_predict"] == 50
            assert "extra_headers" not in body
            assert headers["x-team"] == "t"

    async def test_the_agent_effort_wins_over_extra_params(self):
        recorder = _Recorder(_ollama_answer)
        provider = _ollama(recorder)
        provider.extra_params = {"think": True}
        provider.effort = "none"
        await provider.complete(messages=MESSAGES, model="m")
        assert recorder.bodies[0]["think"] is False

    async def test_extra_body_in_extra_params_also_goes_under(self):
        recorder = _Recorder(_ollama_answer)
        provider = _ollama(recorder)
        provider.extra_params = {"extra_body": {"think": "high", "stream": True, "keep_alive": "5m"}}
        provider.effort = "none"
        await provider.complete(messages=MESSAGES, model="m")
        body = recorder.bodies[0]
        assert (body["think"], body["stream"], body["keep_alive"]) == (False, False, "5m")
        assert "extra_body" not in body


# -------------------------------------------------------------- Anthropic


def _anthropic_answer(request):
    import httpx2  # the Anthropic SDK's HTTP package

    return httpx2.Response(200, json={
        "id": "msg_1", "type": "message", "role": "assistant", "model": "m",
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    })


def _anthropic(recorder):
    import httpx2
    from anthropic import DefaultAsyncHttpxClient

    from app.providers.anthropic_provider import anthropic_client

    provider = AnthropicProvider(api_key="k", enable_prompt_caching=False)
    provider.client = anthropic_client(
        api_key="k", base_url="https://anthropic.test", max_retries=0,
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(recorder)),
    )
    return provider


class TestAnthropic:
    async def test_extra_params_reach_the_request(self):
        recorder = _Recorder(_anthropic_answer)
        provider = _anthropic(recorder)
        provider.extra_params = {"top_k": 5, "metadata": {"user_id": "u"}, "service_tier": "auto"}
        await provider.complete(messages=MESSAGES, model="m")
        body = recorder.bodies[0]
        assert body["top_k"] == 5
        assert body["metadata"] == {"user_id": "u"}
        assert body["service_tier"] == "auto"

    async def test_effort_and_extra_output_config_merge(self):
        """A provider-wide output_config default keeps the agent's effort."""
        recorder = _Recorder(_anthropic_answer)
        provider = _anthropic(recorder)
        provider.extra_params = {"output_config": {"effort": "high"}}
        provider.effort = "low"
        await provider.complete(messages=MESSAGES, model="m")
        assert recorder.bodies[0]["output_config"] == {"effort": "low"}

    async def test_a_default_effort_survives_structured_output(self):
        """Structured output sets output_config.format; the provider's
        output_config default still fills in the rest of it."""
        recorder = _Recorder(_anthropic_answer)
        provider = _anthropic(recorder)
        provider.extra_params = {"output_config": {"effort": "low"}}
        schema = {"type": "object", "properties": {"a": {"type": "string"}}}
        await provider.complete(
            messages=MESSAGES, model="m",
            response_format={"type": "json_schema", "json_schema": {"name": "x", "schema": schema}},
        )
        output_config = recorder.bodies[0]["output_config"]
        assert output_config["effort"] == "low"
        assert output_config["format"]["type"] == "json_schema"

    def test_batch_items_carry_extra_params_as_body_fields(self):
        provider = AnthropicProvider(api_key="k", enable_prompt_caching=False)
        provider.extra_params = {"top_k": 5, "extra_body": {"x": 1}, "extra_headers": {"h": "v"}}
        params = provider._build_batch_params({"messages": MESSAGES, "model": "m"})
        assert params["top_k"] == 5 and params["x"] == 1
        assert "extra_body" not in params and "extra_headers" not in params


# --------------------------------------------------------------- factory


def _row(provider_type, config, endpoint=None):
    return SimpleNamespace(name="p", api_endpoint=endpoint, config=config)


class TestFactory:
    @pytest.mark.parametrize(
        "provider_type,endpoint",
        [
            ("openai", None), ("gemini", None), ("mistral", None), ("anthropic", None),
            ("ollama", None), ("azure", "https://az.test"),
        ],
    )
    def test_every_type_reads_extra_params(self, provider_type, endpoint):
        provider = _build_provider(
            _row(provider_type, {"extra_params": {"reasoning_effort": "low"}}, endpoint),
            provider_type, "k",
        )
        assert provider.extra_params == {"reasoning_effort": "low"}

    def test_no_extra_params_is_empty(self):
        assert _build_provider(_row("gemini", {}), "gemini", "k").extra_params == {}
        assert _build_provider(_row("gemini", None), "gemini", "k").extra_params == {}

    def test_a_non_object_stored_value_is_ignored(self):
        """Rows written before validation existed are not trusted at use."""
        provider = _build_provider(_row("openai", {"extra_params": "low"}), "openai", "k")
        assert provider.extra_params == {}


# ------------------------------------------------------------- helpers


class TestHelpers:
    def test_for_sdk_call_moves_only_unknown_fields(self):
        out = for_sdk_call(
            {"model": "m", "top_k": 1, "extra_body": {"a": 2}, "extra_headers": {"h": "v"}},
            frozenset({"model"}),
        )
        assert out == {"model": "m", "extra_headers": {"h": "v"}, "extra_body": {"top_k": 1, "a": 2}}

    def test_fill_missing_fills_nested_objects_field_by_field(self):
        target = {"a": 1, "c": {"x": 1}, "d": [1]}
        fill_missing(target, {"a": 2, "b": 3, "c": {"x": 2, "y": 3}, "d": [2]})
        assert target == {"a": 1, "b": 3, "c": {"x": 1, "y": 3}, "d": [1]}

    def test_for_sdk_call_leaves_known_params_untouched(self):
        params = {"model": "m"}
        assert for_sdk_call(params, frozenset({"model"})) is params


# ------------------------------------------------------- spec validation


class TestSpec:
    def _spec(self, config):
        from app.schemas.spec.llm_provider import LLMProviderSpec

        return LLMProviderSpec(name="p", provider_type="gemini", config=config)

    def test_an_object_is_kept(self):
        assert self._spec({"extra_params": {"reasoning_effort": "low"}}).config["extra_params"] == {
            "reasoning_effort": "low"
        }

    def test_null_is_removed(self):
        assert "extra_params" not in self._spec({"extra_params": None}).config

    @pytest.mark.parametrize("value", ["low", ["reasoning_effort"], 3])
    def test_a_non_object_is_refused(self, value):
        with pytest.raises(ValueError, match="extra_params must be an object"):
            self._spec({"extra_params": value})

    @pytest.mark.parametrize("key", ["model", "messages", "stream"])
    def test_fields_sinas_sends_are_refused(self, key):
        with pytest.raises(ValueError, match=key):
            self._spec({"extra_params": {key: "x"}})
        with pytest.raises(ValueError, match=key):
            self._spec({"extra_params": {"extra_body": {key: "x"}}})

    def test_a_non_object_extra_body_is_refused(self):
        with pytest.raises(ValueError, match="extra_body must be an object"):
            self._spec({"extra_params": {"extra_body": "x"}})
