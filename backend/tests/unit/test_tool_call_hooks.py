"""on_tool_call hooks, and tool results held for the person's decision.

on_tool_call runs on each call the model makes, before anything decides how
it runs (approval rules included): a sync hook may replace the arguments,
block the call (the model gets a notice as its result and the chat goes on)
or ask for the person's approval — even where the agent's toolApprovals
say auto, never the other way round. What's stored, asked about and run is
what the hooks left; a call resumed after its approval isn't screened again.

on_tool_result may ask too: the result is held as a pending decision (asked
like an ask_user question, answered over pending-input or the tool approval
endpoint). Approve: the model sees the result as the hooks left it; decline
or no decision by the deadline: a notice.

Scripted model, stubbed tool execution and hook functions stubbed at the
queue, on the inline-rounds harness (Postgres + Redis).
"""
import asyncio
import contextvars
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.core.database import AsyncSessionLocal
from app.models.chat import Message
from app.models.pending_approval import PendingToolApproval
from app.models.pending_completion import PendingCompletion
from app.services import deferred_completions
from app.services import message_service as ms
from app.services.hook_service import DECLINED_RESULT_NOTICE, ToolCallScreen
from app.services.queue_service import queue_service
from tests.conftest import auth_headers
from tests.unit.test_inline_deferred_rounds import (  # noqa: F401 — fixtures
    ScriptedLLM,
    _call,
    _new_chat,
    _scripted_llm,
    _sse,
    _transcript,
    ask,
    background_runs,
    env,
    http,
    say,
    script,
    wait_on_background,
    worker,
)

BLOCKED = "[call blocked: destructive operations are not allowed]"
MAIL_REASON = "Sends mail outside the organization"
SECRET_REASON = "Contains data marked confidential"

HOOKS = {
    "on_tool_call": [
        {"function": "guard/destructive", "on_timeout": "block"},
        {"function": "guard/scope"},
        {"function": "guard/mail"},
    ],
    "on_tool_result": [{"function": "guard/confidential"}],
}


def calls(*names_and_args) -> dict:
    return {"content": None, "tool_calls": [_call(n, a) for n, a in names_and_args]}


@pytest.fixture
def hooks(monkeypatch):
    """guard/destructive blocks delete_everything; guard/scope caps a
    search's limit; guard/mail asks before send_mail; guard/confidential
    holds a result marked CONFIDENTIAL for the person."""
    seen: list[tuple[str, dict]] = []

    async def enqueue_and_wait(*, function_namespace, function_name, input_data, **kw):
        ref = f"{function_namespace}/{function_name}"
        seen.append((ref, input_data))
        tool = input_data.get("tool") or {}
        if ref == "guard/destructive" and tool.get("name") == "delete_everything":
            return {"block": True, "reply": BLOCKED}
        if ref == "guard/scope" and tool.get("name") == "search":
            return {"arguments": {**tool["arguments"], "limit": 5}}
        if ref == "guard/mail" and tool.get("name") == "send_mail":
            return {"ask": True, "reason": MAIL_REASON}
        if ref == "guard/confidential" and "CONFIDENTIAL" in input_data["message"]["content"]:
            return {"ask": True, "reason": SECRET_REASON}
        if ref == "guard/slow":
            raise asyncio.TimeoutError()
        if ref == "guard/bad-args":
            return {"arguments": "not an object"}
        return None

    async def enqueue_function(**kw):
        seen.append((f"{kw['function_namespace']}/{kw['function_name']}", kw["input_data"]))
        return "job"

    monkeypatch.setattr(queue_service, "enqueue_and_wait", enqueue_and_wait)
    monkeypatch.setattr(queue_service, "enqueue_function", enqueue_function)
    return seen


@pytest.fixture
def tools(monkeypatch):
    results: dict[str, str] = {}
    ran: list[tuple[str, dict]] = []

    async def fake_execute(tc, *args, **kwargs):
        ran.append((tc["function"]["name"], json.loads(tc["function"]["arguments"] or "{}")))
        return tc["id"], tc["function"]["name"], results.get(tc["function"]["name"], json.dumps({"ok": True}))

    monkeypatch.setattr(ms, "execute_single_tool", fake_execute)
    return {"results": results, "ran": ran}


@pytest_asyncio.fixture
async def approvals(monkeypatch):
    """The approval resume job, run in-process where a worker would run it."""
    from app.queue.agent_jobs import execute_agent_resume_job

    tasks: list[asyncio.Task] = []

    async def enqueue_agent_resume(*, chat_id, user_id, user_token, pending_approval_id, approved,
                                   channel_id, rejected_tool_call_ids=None, job_id=None, **_):
        tasks.append(asyncio.create_task(execute_agent_resume_job(
            {}, job_id=job_id or str(uuid.uuid4()), chat_id=chat_id, user_id=user_id,
            user_token=user_token, pending_approval_id=pending_approval_id, approved=approved,
            rejected_tool_call_ids=rejected_tool_call_ids or [], channel_id=channel_id,
        ), context=contextvars.Context()))
        return "job"

    monkeypatch.setattr(queue_service, "enqueue_agent_resume", enqueue_agent_resume)

    async def drain():
        await asyncio.wait_for(asyncio.gather(*tasks), 20)

    yield drain
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _cleanup_approvals(chat_id: str):
    async with AsyncSessionLocal() as s:
        await s.execute(delete(PendingToolApproval).where(PendingToolApproval.chat_id == uuid.UUID(chat_id)))
        await s.commit()


def _tool_rows(transcript) -> dict[str, str]:
    return {m.name: m.content for m in transcript if m.role == "tool"}


def _stored_calls(transcript) -> dict[str, dict]:
    return {
        tc["function"]["name"]: json.loads(tc["function"]["arguments"] or "{}")
        for m in transcript if m.role == "assistant" and m.tool_calls for tc in m.tool_calls
    }


async def _stream(http, user, chat_id, text):
    return await asyncio.wait_for(
        _sse(http, "POST", f"/chats/{chat_id}/messages/stream", user, json={"content": text}), timeout=20
    )


# ---------------------------------------------------------------------------
# The call screen itself
# ---------------------------------------------------------------------------


def _screen(*hook_list) -> ToolCallScreen:
    return ToolCallScreen(
        hooks=list(hook_list), chat_id=str(uuid.uuid4()), user_id=str(uuid.uuid4()),
        agent_namespace="support", agent_name="triage",
    )


def _tc(name, args) -> dict:
    return {"id": f"c-{uuid.uuid4().hex[:6]}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


class TestCallScreen:
    async def test_payload(self, hooks):
        tc = _tc("search", {"q": "acme"})
        await _screen({"function": "guard/none"}).screen_calls([tc])
        ((ref, payload),) = hooks
        assert payload["tool"] == {"name": "search", "tool_call_id": tc["id"], "arguments": {"q": "acme"}}
        assert payload["message"] == {"role": "tool_call", "content": json.dumps({"q": "acme"})}
        assert payload["agent"] == {"namespace": "support", "name": "triage"}

    async def test_each_outcome(self, hooks):
        search, delete_, mail, plain = (
            _tc("search", {"q": "acme"}), _tc("delete_everything", {}), _tc("send_mail", {"to": "x"}), _tc("lookup", {}),
        )
        verdicts = await _screen(*HOOKS["on_tool_call"]).screen_calls([search, delete_, mail, plain])
        assert verdicts.blocked == {delete_["id"]: BLOCKED}
        assert verdicts.asked == {mail["id"]: MAIL_REASON}
        assert verdicts.replaced == {search["id"]}
        # Replaced arguments are written into the call itself.
        assert json.loads(search["function"]["arguments"]) == {"q": "acme", "limit": 5}
        assert json.loads(plain["function"]["arguments"]) == {}

    async def test_a_later_hook_sees_the_replaced_arguments(self, hooks):
        tc = _tc("search", {"q": "acme"})
        await _screen({"function": "guard/scope"}, {"function": "guard/none"}).screen_calls([tc])
        assert hooks[1][1]["tool"]["arguments"] == {"q": "acme", "limit": 5}

    async def test_a_block_wins_over_an_earlier_ask(self, hooks, monkeypatch):
        async def hook(*, function_name, input_data, **kw):
            return {"ask": True, "reason": "check"} if function_name == "first" else {"block": True}

        monkeypatch.setattr(queue_service, "enqueue_and_wait", hook)
        tc = _tc("x", {})
        verdicts = await _screen({"function": "g/first"}, {"function": "g/second"}).screen_calls([tc])
        assert verdicts.blocked == {tc["id"]: "Tool call blocked by hook"} and verdicts.asked == {}

    async def test_timeout_and_unusable_arguments(self, hooks):
        tc, tc2, tc3 = _tc("x", {}), _tc("x", {}), _tc("x", {"a": 1})
        blocked = await _screen({"function": "guard/slow", "on_timeout": "block"}).screen_calls([tc])
        assert blocked.blocked == {tc["id"]: "Tool call blocked: hook 'guard/slow' timed out"}
        passed = await _screen({"function": "guard/slow"}).screen_calls([tc2])
        assert passed.blocked == {} and passed.asked == {}
        bad = await _screen({"function": "guard/bad-args", "on_timeout": "block"}).screen_calls([tc3])
        assert tc3["id"] in bad.blocked
        assert json.loads(tc3["function"]["arguments"]) == {"a": 1}

    async def test_async_hooks_fire_and_forget(self, hooks):
        tc = _tc("delete_everything", {})
        verdicts = await _screen({"function": "guard/destructive", "async": True}).screen_calls([tc])
        assert verdicts.blocked == {} and [ref for ref, _ in hooks] == ["guard/destructive"]

    async def test_fails_closed_when_a_hook_says_block(self, monkeypatch):
        from app.services import hook_service

        async def explode(**kw):
            raise AssertionError("bug")

        monkeypatch.setattr(hook_service, "run_hooks", explode)
        tc = _tc("x", {})
        closed = await _screen({"function": "g/x", "on_timeout": "block"}).screen_calls([tc])
        assert tc["id"] in closed.blocked
        tc2 = _tc("x", {})
        assert (await _screen({"function": "g/x"}).screen_calls([tc2])).blocked == {}


# ---------------------------------------------------------------------------
# Sends
# ---------------------------------------------------------------------------


async def test_a_streamed_round_blocks_and_rescopes_calls(env, http, worker, hooks, tools):
    user, agent = env["user"], await env["make_agent"](hooks=HOOKS)
    chat_id = await _new_chat(http, user, agent)
    script(chat_id, calls(("delete_everything", {}), ("search", {"q": "acme"})), say("Found it."))

    events = await _stream(http, user, chat_id, "clean up")
    assert events[-1] == ("done", {"status": "completed"})
    # The blocked call never ran; the rescoped one ran as the hook left it.
    assert tools["ran"] == [("search", {"q": "acme", "limit": 5})]
    transcript = await _transcript(chat_id)
    assert _tool_rows(transcript)["delete_everything"] == BLOCKED
    # Stored: the calls as they ran (the model's call, rescoped arguments).
    assert _stored_calls(transcript) == {"delete_everything": {}, "search": {"q": "acme", "limit": 5}}
    starts = {d["name"]: json.loads(d["arguments"]) for e, d in events if e == "tool_start"}
    assert starts == {"search": {"q": "acme", "limit": 5}}
    # The model saw the notice as that call's result, and the chat went on.
    followup = ScriptedLLM.seen[chat_id][1]
    assert BLOCKED in [m["content"] for m in followup if m["role"] == "tool"]
    assert transcript[-1].content == "Found it."


async def test_a_non_streamed_send_screens_calls(env, http, worker, hooks, tools):
    user, agent = env["user"], await env["make_agent"](hooks=HOOKS)
    chat_id = await _new_chat(http, user, agent)
    script(chat_id, calls(("delete_everything", {}), ("search", {"q": "a"})), say("Done."))

    resp = await http.post(f"/chats/{chat_id}/messages", json={"content": "go"}, headers=auth_headers(user))
    assert resp.status_code == 200, resp.text
    assert tools["ran"] == [("search", {"q": "a", "limit": 5})]
    assert _tool_rows(await _transcript(chat_id))["delete_everything"] == BLOCKED


async def test_a_non_streamed_send_refuses_a_call_a_hook_asks_about(env, http, worker, hooks, tools):
    """As for a call the rules ask about: a non-streaming send can't park on
    an approval."""
    user, agent = env["user"], await env["make_agent"](hooks=HOOKS)
    chat_id = await _new_chat(http, user, agent)
    script(chat_id, calls(("send_mail", {"to": "x@example.com"})))
    with pytest.raises(ValueError, match="send_mail requires user approval"):
        await http.post(f"/chats/{chat_id}/messages", json={"content": "mail"}, headers=auth_headers(user))
    assert tools["ran"] == []


async def test_a_follow_up_round_is_screened_too(env, http, worker, hooks, tools):
    user, agent = env["user"], await env["make_agent"](hooks=HOOKS)
    chat_id = await _new_chat(http, user, agent)
    script(chat_id, calls(("lookup", {})), calls(("delete_everything", {})), say("Stopped."))
    await _stream(http, user, chat_id, "go")
    assert [name for name, _ in tools["ran"]] == ["lookup"]
    assert _tool_rows(await _transcript(chat_id))["delete_everything"] == BLOCKED


async def test_a_blocked_system_tool_never_parks_the_round(env, http, worker, hooks, monkeypatch):
    """ask_user (and every deferred kind) is screened like any call."""
    async def block_ask(*, input_data, **kw):
        return {"block": True, "reply": "no questions"} if input_data["tool"]["name"] == "ask_user" else None

    monkeypatch.setattr(queue_service, "enqueue_and_wait", block_ask)
    user, agent = env["user"], await env["make_agent"](hooks=HOOKS)
    chat_id = await _new_chat(http, user, agent)
    script(chat_id, ask("Which region?"), say("Going with eu."))
    events = await _stream(http, user, chat_id, "deploy")
    assert "input_required" not in [e for e, _ in events]
    assert _tool_rows(await _transcript(chat_id)) == {"ask_user": "no questions"}


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------


async def test_a_hook_asks_where_the_rules_say_auto(env, http, worker, hooks, tools, approvals):
    user = env["user"]
    agent = await env["make_agent"](hooks=HOOKS, tool_approvals={"default": "auto", "rules": []})
    chat_id = await _new_chat(http, user, agent)
    script(
        chat_id,
        calls(("send_mail", {"to": "x@example.com"}), ("delete_everything", {}), ("search", {"q": "a"})),
        say("Sent."),
    )
    try:
        events = await _stream(http, user, chat_id, "mail them")
        (asked,) = [d for e, d in events if e == "approval_required"]
        assert asked["function_name"] == "send_mail" and asked["reason"] == MAIL_REASON
        assert tools["ran"] == []  # nothing in the round runs before the decision

        # The reason reaches the pending approval a client lists.
        detail = await http.get(f"/chats/{chat_id}", headers=auth_headers(user))
        (pending,) = detail.json()["pending_approvals"]
        assert pending["reason"] == MAIL_REASON

        screened_before = len(hooks)
        resp = await http.post(
            f"/chats/{chat_id}/approve-tool/{asked['tool_call_id']}", json={"approved": True},
            headers=auth_headers(user),
        )
        assert resp.status_code == 202, resp.text
        await approvals()

        # Approved as asked: run, not screened again; the blocked sibling is
        # answered with its notice, the rescoped one runs rescoped.
        assert sorted(tools["ran"]) == [("search", {"q": "a", "limit": 5}), ("send_mail", {"to": "x@example.com"})]
        call_hooks = {h["function"] for h in HOOKS["on_tool_call"]}
        assert not [ref for ref, _ in hooks[screened_before:] if ref in call_hooks]  # not screened again
        results = _tool_rows(await _transcript(chat_id))
        assert results["delete_everything"] == BLOCKED
        assert (await _transcript(chat_id))[-1].content == "Sent."
    finally:
        await _cleanup_approvals(chat_id)


async def test_a_hook_never_turns_an_asked_call_into_auto(env, http, worker, hooks, tools):
    user = env["user"]
    agent = await env["make_agent"](hooks=HOOKS, tool_approvals={"default": "auto", "rules": [{"match": "lookup", "action": "ask"}]})
    chat_id = await _new_chat(http, user, agent)
    script(chat_id, calls(("lookup", {})))
    try:
        events = await _stream(http, user, chat_id, "go")
        (asked,) = [d for e, d in events if e == "approval_required"]
        assert asked["function_name"] == "lookup" and asked["reason"] is None
        assert tools["ran"] == []
    finally:
        await _cleanup_approvals(chat_id)


# ---------------------------------------------------------------------------
# on_tool_result: held for the person's decision
# ---------------------------------------------------------------------------


async def _held_round(env, http, worker, tools):
    user, agent = env["user"], await env["make_agent"](hooks=HOOKS)
    chat_id = await _new_chat(http, user, agent)
    tools["results"]["read_file"] = "CONFIDENTIAL: salaries.xlsx"
    tools["results"]["lookup"] = "public info"
    script(chat_id, calls(("read_file", {"path": "hr/salaries"}), ("lookup", {})), say("Summarized."))
    events = await _stream(http, user, chat_id, "summarize")
    return user, chat_id, events


async def test_a_held_result_waits_for_the_person_and_approve_shows_it(env, http, worker, hooks, tools):
    user, chat_id, events = await _held_round(env, http, worker, tools)
    kinds = [e for e, _ in events]
    assert kinds[-3:] == ["input_required", "round_suspended", "done"] and events[-1][1] == {"status": "suspended"}
    held = dict(events)["input_required"]
    assert held["kind"] == "tool_result" and held["reason"] == SECRET_REASON
    assert held["tool_name"] == "read_file" and held["result"] == "CONFIDENTIAL: salaries.xlsx"
    assert held["options"] == ["approve", "decline"]
    # Only the other result is stored yet; the model hasn't been called again.
    assert _tool_rows(await _transcript(chat_id)) == {"lookup": "public info"}
    assert len(ScriptedLLM.seen[chat_id]) == 1

    listed = (await http.get(f"/chats/{chat_id}/pending-input", headers=auth_headers(user))).json()
    assert [(p["kind"], p["reason"], p["tool_name"]) for p in listed] == [("tool_result", SECRET_REASON, "read_file")]

    bad = await http.post(f"/chats/{chat_id}/pending-input/{held['tool_call_id']}", json={"answer": "maybe"},
                          headers=auth_headers(user))
    assert bad.status_code == 422

    resp = await http.post(f"/chats/{chat_id}/pending-input/{held['tool_call_id']}",
                           json={"answer": "approve", "wait": True}, headers=auth_headers(user))
    assert resp.status_code == 200 and resp.json()["reply"] == "Summarized.", resp.text
    assert _tool_rows(await _transcript(chat_id))["read_file"] == "CONFIDENTIAL: salaries.xlsx"
    seen = [m["content"] for m in ScriptedLLM.seen[chat_id][1] if m["role"] == "tool"]
    assert "CONFIDENTIAL: salaries.xlsx" in seen


async def test_decline_through_the_approval_endpoint_gives_the_notice(env, http, worker, hooks, tools):
    user, chat_id, events = await _held_round(env, http, worker, tools)
    held = dict(events)["input_required"]
    resp = await http.post(f"/chats/{chat_id}/approve-tool/{held['tool_call_id']}", json={"approved": False},
                           headers=auth_headers(user))
    assert resp.status_code == 202 and resp.json()["status"] == "rejected", resp.text
    await worker.drain()
    assert _tool_rows(await _transcript(chat_id))["read_file"] == DECLINED_RESULT_NOTICE
    seen = [m["content"] for m in ScriptedLLM.seen[chat_id][1] if m["role"] == "tool"]
    assert DECLINED_RESULT_NOTICE in seen and not any("salaries" in c for c in seen)


async def test_an_undecided_held_result_expires_to_the_notice(env, http, worker, hooks, tools):
    user, chat_id, events = await _held_round(env, http, worker, tools)
    past = (datetime.now(timezone.utc) - timedelta(minutes=1))
    async with AsyncSessionLocal() as s:
        row = (await s.execute(select(PendingCompletion).where(PendingCompletion.chat_id == uuid.UUID(chat_id)))).scalar_one()
        row.pending = {k: {**v, "expires_at": past.isoformat()} for k, v in row.pending.items()}
        row.expires_at = past
        await s.commit()
    assert await deferred_completions.expire_due() == 1
    await worker.drain()
    assert _tool_rows(await _transcript(chat_id))["read_file"] == DECLINED_RESULT_NOTICE


async def test_a_non_streamed_send_reports_the_held_result(env, http, worker, hooks, tools):
    user, agent = env["user"], await env["make_agent"](hooks=HOOKS)
    chat_id = await _new_chat(http, user, agent)
    tools["results"]["read_file"] = "CONFIDENTIAL"
    script(chat_id, calls(("read_file", {})), say("ok"))
    resp = await http.post(f"/chats/{chat_id}/messages", json={"content": "read"}, headers=auth_headers(user))
    out = resp.json()
    assert out["status"] == "input_required", resp.text
    (pending,) = out["pending_inputs"]
    assert pending["kind"] == "tool_result" and pending["reason"] == SECRET_REASON


async def test_a_result_that_lands_later_can_be_held(env, http, worker, hooks, background_runs, monkeypatch):
    """A background run's output held on arrival: the round keeps waiting,
    now on the person."""
    async def confidential(*, function_name, input_data, **kw):
        if function_name == "confidential" and "42" in input_data["message"]["content"]:
            return {"ask": True, "reason": SECRET_REASON}
        return None

    monkeypatch.setattr(queue_service, "enqueue_and_wait", confidential)
    user = env["user"]
    agent = await env["make_agent"](system_tools=("background", "codeExecution"), hooks=HOOKS)
    chat_id = await _new_chat(http, user, agent)
    script(chat_id, wait_on_background(), say("The answer is 42."))

    events = await asyncio.wait_for(_sse(http, "POST", f"/chats/{chat_id}/messages/stream", user,
                                         json={"content": "compute"}), timeout=30)
    held = [d for e, d in events if e == "input_required"]
    assert held and held[0]["kind"] == "tool_result" and held[0]["tool_name"] == "run_in_background"
    assert not [m for m in await _transcript(chat_id) if m.role == "tool"]

    resp = await http.post(f"/chats/{chat_id}/pending-input/{held[0]['tool_call_id']}",
                           json={"answer": "approve", "wait": True}, headers=auth_headers(user))
    assert resp.status_code == 200 and resp.json()["reply"] == "The answer is 42.", resp.text
    (content,) = _tool_rows(await _transcript(chat_id)).values()
    assert '"stdout": "42\\n"' in content
