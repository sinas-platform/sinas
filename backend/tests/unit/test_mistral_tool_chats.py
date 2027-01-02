"""An agent with tools runs on Mistral.

Pinned here, both seen on a Mistral deployment, where every chat with tools failed:
- The artifact tools carry `_metadata` beside `function`, not in it. OpenAI ignores the extra key; Mistral refuses
  the whole request (422, extra_forbidden). strip_tool_metadata now removes it at both levels.
- A reasoning model (mistral-5-0-flash) refuses any temperature but 1.0 (400, code 3051: "temperature is
  controlled by reasoning_effort for this model"). The request is sent again without the temperature, and that
  model is sent none from then on; any other 400 still fails as before.
"""

import json

import httpx
import pytest
from openai import AsyncOpenAI

from app.providers import MistralProvider
from app.providers import mistral_provider
from app.providers.openai_provider import openai_client
from app.services.artifact_tools import get_artifact_tool_definitions
from app.services.tool_discovery import strip_tool_metadata

MESSAGES = [{"role": "user", "content": "hi"}]
_OK = {"id": "c1", "object": "chat.completion", "created": 0, "model": "m",
       "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
       "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
_STREAM = ('data: {"id":"c1","object":"chat.completion.chunk","created":0,"model":"m",'
           '"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
_REFUSED = {"object": "error", "message": "temperature is controlled by reasoning_effort for this model; omit it or use 1.0.",
            "type": "invalid_request_invalid_args", "param": None, "code": "3051"}


def _provider(answer):
    bodies: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        bodies.append(body)
        return answer(body)

    p = MistralProvider(api_key="k", base_url="https://mistral.test/v1")
    p.client = openai_client(AsyncOpenAI, api_key="k", base_url="https://mistral.test/v1", max_retries=0,
                             http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    return p, bodies


def _ok(body):
    if body.get("stream"):
        return httpx.Response(200, text=_STREAM, headers={"content-type": "text/event-stream"})
    return httpx.Response(200, json=_OK)


def _refuses_temperature(body):
    return httpx.Response(400, json=_REFUSED) if "temperature" in body else _ok(body)


@pytest.fixture(autouse=True)
def _fresh_models():
    mistral_provider._NO_TEMPERATURE.clear()
    yield
    mistral_provider._NO_TEMPERATURE.clear()


def test_no_metadata_reaches_the_provider_at_either_level():
    tools = get_artifact_tool_definitions() + [
        {"type": "function", "function": {"name": "f", "parameters": {}, "_metadata": {"x": 1}}}]
    assert any("_metadata" in t for t in tools)  # the artifact tools carry it beside "function"
    clean = strip_tool_metadata(tools)
    assert all(set(t) == {"type", "function"} for t in clean)
    assert all("_metadata" not in t["function"] for t in clean)
    assert any("_metadata" in t for t in tools)  # the caller's tools are left as they were


async def test_a_model_that_refuses_a_temperature_is_asked_again_without_one():
    p, bodies = _provider(_refuses_temperature)
    out = await p.complete(MESSAGES, model="mistral-5-0-flash", temperature=0.2)
    assert out["content"] == "ok"
    assert [("temperature" in b) for b in bodies] == [True, False]
    await p.complete(MESSAGES, model="mistral-5-0-flash", temperature=0.2)
    assert "temperature" not in bodies[-1] and len(bodies) == 3  # remembered: no refused request first


async def test_streaming_does_the_same():
    p, bodies = _provider(_refuses_temperature)
    chunks = [c async for c in p.stream(MESSAGES, model="mistral-5-0-flash", temperature=0.2)]
    assert "".join(c.get("content") or "" for c in chunks) == "ok"
    assert [("temperature" in b) for b in bodies] == [True, False]


async def test_other_models_keep_their_temperature():
    p, bodies = _provider(_refuses_temperature)
    await p.complete(MESSAGES, model="mistral-5-0-flash", temperature=0.2)
    p2, bodies2 = _provider(_ok)
    await p2.complete(MESSAGES, model="mistral-5-0-nano", temperature=0.0)
    assert bodies2[0]["temperature"] == 0.0


async def test_any_other_bad_request_still_fails():
    p, bodies = _provider(lambda b: httpx.Response(400, json={"object": "error", "message": "bad", "code": "1"}))
    with pytest.raises(Exception):
        await p.complete(MESSAGES, model="mistral-5-0-flash", temperature=0.2)
    assert len(bodies) == 1
