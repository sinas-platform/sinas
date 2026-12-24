"""End to end: an org adapts a package's agent with an overlay.

The scenario, through the HTTP API and the real chat loop (a scripted
provider plays the model; the connector's HTTP is stubbed, so nothing
reaches GitHub):

- a package ships a reviewer agent with only its own tool (one function)
  and an approval default (auto);
- the org has a GitHub connector (the `github` package's, from
  sinas-platform/packages) and adapts the reviewer with an overlay: it adds
  that connector with four operations only, and prepends an `ask` rule for
  posting a comment;
- the effective agent has exactly those operations: a read runs without
  approval, the comment is held for approval, the connector's other
  operations can't be run through the agent;
- an upgrade of the package (a changed prompt) keeps the overlay applied;
- a direct edit of the package's agent is refused (409, pointing to Adapt
  and Detach).

Committed state, as in test_way_of_working_loop: tool execution opens its
own sessions.
"""
import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from app.core.database import AsyncSessionLocal, async_engine
from app.models.chat import Chat, Message
from app.models.overlay import Overlay
from app.models.pending_approval import PendingToolApproval
from app.models.secret import Secret
from app.models.tool_call_result import ToolCallResult
from app.models.user import Role, RolePermission, User, UserRole
from app.services.delegation import current_channel_id
from app.services.message_service import MessageService
from app.services.package_service import PackageService
from tests.conftest import auth_headers
from tests.unit.test_way_of_working_loop import ScriptedProvider, call, say

GITHUB_CONNECTOR = Path(__file__).resolve().parent / "fixtures" / "github_connector.yaml"
TOOL = "connector__github__rest-api__"
REVIEW_OPERATIONS = ["get-pull", "list-pull-files", "get-file-content", "comment-on-issue"]
FUNCTION_CODE = "def handler(input, context):\n    return {'policy': 'small PRs'}\n"


def _review_package(pkg: str, ns: str, version: str, prompt: str) -> str:
    return yaml.safe_dump({
        "apiVersion": "sinas.co/v1",
        "kind": "SinasPackage",
        "package": {"name": pkg, "version": version},
        "spec": {
            "functions": [{"namespace": ns, "name": "review-policy", "code": FUNCTION_CODE}],
            "agents": [{
                "namespace": ns,
                "name": "reviewer",
                "description": "Reviews pull requests",
                # The test database has no LLM provider; the scripted one
                # stands in for whatever serves this model.
                "model": "scripted-model",
                "systemPrompt": prompt,
                "enabledFunctions": [f"{ns}/review-policy"],
                "toolApprovals": {"default": "auto"},
            }],
        },
    }, sort_keys=False)


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engine_per_test():
    yield
    await async_engine.dispose()


@pytest.fixture
def github_http(monkeypatch):
    """The connector's HTTP, stubbed: records each request, answers 200."""
    from app.services.connector_service import connector_service

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"number": 7, "title": "Tidy the parser", "state": "open"})

    monkeypatch.setattr(connector_service, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return seen


@pytest_asyncio.fixture
async def world():
    """A user who may do everything (committed), and the cleanup of what the
    test installs and runs."""
    from sqlalchemy.engine import make_url

    from tests.conftest import _test_db_url

    app_url, test_url = async_engine.url, make_url(_test_db_url)
    if (app_url.host, app_url.port, app_url.database) != (test_url.host, test_url.port, test_url.database):
        pytest.skip(
            "application DB differs from TEST_DATABASE_URL; this test commits through the "
            "application session factory and would touch the wrong database"
        )
    uid = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as s:
        user = User(email=f"overlay-e2e-{uid}@example.com")
        role = Role(name=f"overlay-e2e-{uid}", description="overlays e2e")
        s.add_all([user, role])
        await s.flush()
        s.add(RolePermission(role_id=role.id, permission_key="sinas.*:all", permission_value=True))
        s.add(UserRole(role_id=role.id, user_id=user.id, active=True))
        await s.commit()
        await s.refresh(user)
    env = {"user": user, "role_id": role.id, "pkg": f"pr-review-{uid}", "ns": f"review{uid}"}

    yield env

    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    async with AsyncSessionLocal() as s:
        chat_ids = (await s.execute(select(Chat.id).where(Chat.user_id == user.id))).scalars().all()
        for model in (PendingToolApproval, ToolCallResult, Message):
            await s.execute(delete(model).where(model.chat_id.in_(chat_ids)))
        await s.execute(delete(Chat).where(Chat.user_id == user.id))
        await s.execute(delete(Overlay).where(Overlay.target_package == env["pkg"]))
        await s.commit()
        for install in (env["pkg"], "github"):
            try:
                await PackageService(s).uninstall(install, actor_user_id=str(user.id))
            except ValueError:
                await s.rollback()  # not installed (the test stopped early)
        await s.execute(delete(Secret).where(Secret.name == "GITHUB_TOKEN"))
        await s.execute(delete(UserRole).where(UserRole.user_id == user.id))
        await s.execute(delete(RolePermission).where(RolePermission.role_id == env["role_id"]))
        await s.execute(delete(Role).where(Role.id == env["role_id"]))
        await s.execute(delete(User).where(User.id == user.id))
        await s.commit()


async def _turn(chat_id: str, user_id: str, content: str) -> list[dict[str, Any]]:
    current_channel_id.set(f"chan-{uuid.uuid4().hex[:6]}")
    async with AsyncSessionLocal() as s:
        return [
            chunk async for chunk in MessageService(s).send_message_stream(
                chat_id=chat_id, user_id=user_id, user_token="tok", content=content,
            )
        ]


def _tool_results(events: list[dict[str, Any]]) -> dict[str, Any]:
    return {e["tool_call_id"]: e["result"] for e in events if e.get("type") == "tool_end"}


async def _pending_approvals(chat_id: str) -> list[PendingToolApproval]:
    async with AsyncSessionLocal() as s:
        return list((await s.execute(
            select(PendingToolApproval).where(PendingToolApproval.chat_id == uuid.UUID(chat_id))
        )).scalars())


@pytest.mark.asyncio
async def test_an_overlay_adapts_a_package_agent_end_to_end(world, github_http, monkeypatch):
    from app.main import app as _app
    from app.services import message_service as ms

    user, pkg, ns = world["user"], world["pkg"], world["ns"]
    h = auth_headers(user)
    reviewer = f"{ns}/reviewer"
    provider = ScriptedProvider([
        # Turn 1: a read, an operation the overlay doesn't enable, then a comment.
        call("call_1", TOOL + "get-pull", {"owner": "acme", "repo": "api", "pullNumber": 7}),
        call("call_2", TOOL + "create-issue", {"owner": "acme", "repo": "api", "title": "x"}),
        call("call_3", TOOL + "comment-on-issue", {"owner": "acme", "repo": "api", "issueNumber": 7, "body": "LGTM"}),
        # Turn 2, after the upgrade: a read, then a comment.
        call("call_4", TOOL + "get-file-content", {"owner": "acme", "repo": "api", "path": "README.md"}),
        call("call_5", TOOL + "comment-on-issue", {"owner": "acme", "repo": "api", "issueNumber": 7, "body": "Again"}),
        say("unused"),
    ])

    async def fake_create_provider(*args, **kwargs):
        return provider

    monkeypatch.setattr(ms, "create_provider", fake_create_provider)

    async with AsyncClient(transport=ASGITransport(app=_app), base_url="http://test") as client:
        # The package, and the org's GitHub connector.
        r = await client.post("/api/v1/packages/install", headers=h, json={
            "source": _review_package(pkg, ns, "1.0.0", "Review the pull request."),
        })
        assert r.status_code == 200, r.text
        r = await client.post("/api/v1/packages/install", headers=h, json={
            "source": GITHUB_CONNECTOR.read_text(), "variables": {"GITHUB_TOKEN": "test-token"},
        })
        assert r.status_code == 200, r.text

        # The org's overlay: four operations of the connector, ask before commenting.
        r = await client.post("/api/v1/overlays", headers=h, json={
            "target": {"kind": "agent", "package": pkg, "name": reviewer},
            "enabledConnectors": {"add": [{"connector": "github/rest-api", "operations": REVIEW_OPERATIONS}]},
            "toolApprovals": {"rules": [{"match": TOOL + "comment-on-issue", "action": "ask"}]},
        })
        assert r.status_code == 201, r.text
        assert r.json()["status"] == "applied"

        # The effective agent, as the API reads it.
        r = await client.get(f"/api/v1/agents/{ns}/reviewer", headers=h)
        assert r.status_code == 200, r.text
        agent = r.json()
        assert agent["enabled_connectors"] == [{"connector": "github/rest-api", "operations": REVIEW_OPERATIONS}]
        assert agent["enabled_functions"] == [f"{ns}/review-policy"]
        assert agent["tool_approvals"] == {
            "default": "auto", "rules": [{"match": TOOL + "comment-on-issue", "action": "ask"}],
        }

        r = await client.post(f"/agents/{ns}/reviewer/chats", headers=h, json={"title": "PR 7"})
        assert r.status_code == 200, r.text
        chat_id = r.json()["id"]

    # ── Turn 1 ──────────────────────────────────────────────────────────────
    events = await _turn(chat_id, str(user.id), "Review acme/api#7 and leave a comment.")
    assert not [e for e in events if e.get("type") == "error"], events

    # The model was offered exactly the four operations of the connector.
    offered = {t["function"]["name"] for t in provider.requests[0]["tools"]}
    assert {n for n in offered if n.startswith(TOOL)} == {TOOL + op for op in REVIEW_OPERATIONS}

    # The read ran without asking, against the (stubbed) GitHub API.
    results = _tool_results(events)
    assert json.loads(results["call_1"])["body"]["number"] == 7
    assert [(q.method, q.url.path) for q in github_http] == [("GET", "/repos/acme/api/pulls/7")]

    # Another operation of the connector can't run through this agent: it
    # isn't offered, and a call to it anyway is refused without reaching it.
    assert "not in the approved tools list for this agent" in json.loads(results["call_2"])["message"]

    # The comment is held for approval: nothing was posted.
    approvals = [e for e in events if e.get("type") == "approval_required"]
    assert [a["tool_call_id"] for a in approvals] == ["call_3"]
    assert "call_3" not in results
    assert [q.method for q in github_http] == ["GET"]
    assert [p.tool_call_id for p in await _pending_approvals(chat_id)] == ["call_3"]

    async with AsyncClient(transport=ASGITransport(app=_app), base_url="http://test") as client:
        # ── An upgrade (a changed prompt) keeps the overlay ──────────────────
        v2 = _review_package(pkg, ns, "1.1.0", "Review the pull request. Be brief.")
        r = await client.post("/api/v1/packages/preview", headers=h, json={"source": v2})
        assert r.status_code == 200, r.text
        assert r.json()["success"], r.json()["errors"]
        assert [o["status"] for o in r.json()["overlays"]] == ["applied"]
        r = await client.post("/api/v1/packages/install", headers=h, json={"source": v2})
        assert r.status_code == 200, r.text
        assert [o["status"] for o in r.json()["overlays"]] == ["applied"]

        agent = (await client.get(f"/api/v1/agents/{ns}/reviewer", headers=h)).json()
        assert agent["system_prompt"] == "Review the pull request. Be brief."
        assert agent["enabled_connectors"] == [{"connector": "github/rest-api", "operations": REVIEW_OPERATIONS}]
        assert agent["tool_approvals"]["rules"][0] == {"match": TOOL + "comment-on-issue", "action": "ask"}
        assert agent["managed_by"] == f"pkg:{pkg}"

        # ── A direct edit of the package's agent is refused ─────────────────
        r = await client.put(f"/api/v1/agents/{ns}/reviewer", headers=h, json={"description": "ours now"})
        assert r.status_code == 409, r.text
        assert r.json()["detail"] == (
            f"Agent '{reviewer}' belongs to package '{pkg}'. Adapt it (/api/v1/overlays) or detach it "
            f"from the package (POST /api/v1/packages/{pkg}/detach) first."
        )

        r = await client.post(f"/agents/{ns}/reviewer/chats", headers=h, json={"title": "PR 7 again"})
        assert r.status_code == 200, r.text
        chat_id = r.json()["id"]

    # ── Turn 2, on the upgraded agent ───────────────────────────────────────
    asked = len(provider.requests)
    events = await _turn(chat_id, str(user.id), "Check the README and comment again.")
    assert not [e for e in events if e.get("type") == "error"], events
    system = provider.requests[asked]["messages"][0]
    assert system["role"] == "system" and "Be brief." in system["content"]
    assert "call_4" in _tool_results(events)
    assert [a["tool_call_id"] for a in events if a.get("type") == "approval_required"] == ["call_5"]
    assert [(q.method, q.url.path) for q in github_http] == [
        ("GET", "/repos/acme/api/pulls/7"), ("GET", "/repos/acme/api/contents/README.md"),
    ]
