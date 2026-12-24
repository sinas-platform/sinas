"""Overlays: adapting a package's agent without forking it.

An overlay is the org's own resource, holding whitelisted operations over a
package's agent. The effective agent is materialized on the package's row
(which stays the package's), so what chat reads is the adapted agent, and
package upgrades keep flowing through everything the overlay didn't touch.
"""

import uuid

import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.config_revision import ConfigRevision
from app.models.function import Function
from app.models.overlay import Overlay
from app.models.user import Role, RolePermission, User, UserRole
from app.schemas.config import SinasConfig
from app.services.approval_rules import resolve_action
from app.services.config_apply import ConfigApplyService
from app.services.config_export import ConfigExportService
from app.services.connector_tools import ConnectorToolConverter
from app.services.package_service import PackageService
from tests.conftest import auth_headers

PACKAGE_YAML = """
apiVersion: sinas.co/v1
kind: SinasPackage
package:
  name: {pkg}
  version: "{version}"
spec:
  functions:
    - namespace: {ns}
      name: lookup
      code: |
        def handler(input, context):
            return {{}}
  agents:
    - namespace: {ns}
      name: reviewer
      description: Reviews pull requests
      systemPrompt: {prompt}
      enabledFunctions: [{ns}/lookup]
      systemTools: [codeExecution]
      toolApprovals:
        default: auto
        rules:
          - match: "connector__*__comment-on-issue"
            action: auto
    - namespace: {ns}
      name: guarded
      systemPrompt: Guarded.
      adaptable:
        locked: [model, systemPrompt]
    - namespace: {ns}
      name: sealed
      systemPrompt: Sealed.
      adaptable: false
"""

# A stub connector shaped like a GitHub one: reads, one write the org wants
# asked for, and writes it doesn't want available at all.
GITHUB_OPERATIONS = [
    ("get-pull", "GET", "/repos/{owner}/{repo}/pulls/{number}"),
    ("list-pull-files", "GET", "/repos/{owner}/{repo}/pulls/{number}/files"),
    ("get-file-content", "GET", "/repos/{owner}/{repo}/contents/{path}"),
    ("comment-on-issue", "POST", "/repos/{owner}/{repo}/issues/{number}/comments"),
    ("merge-pull", "PUT", "/repos/{owner}/{repo}/pulls/{number}/merge"),
    ("delete-branch", "DELETE", "/repos/{owner}/{repo}/git/refs/heads/{branch}"),
    ("create-release", "POST", "/repos/{owner}/{repo}/releases"),
]
REVIEW_OPERATIONS = ["get-pull", "list-pull-files", "get-file-content", "comment-on-issue"]


@pytest.fixture
def names() -> dict[str, str]:
    uid = uuid.uuid4().hex[:8]
    return {"pkg": f"pkg-{uid}", "ns": f"ns{uid}", "org": f"org{uid}"}


async def _install(db: AsyncSession, user: User, names: dict, *, version="1.0.0", prompt="Review."):
    source = PACKAGE_YAML.format(version=version, prompt=prompt, pkg=names["pkg"], ns=names["ns"])
    _package, result = await PackageService(db).install(source, str(user.id))
    assert result.success, result.errors
    return result


def _config(spec: dict, name: str = "org") -> SinasConfig:
    return SinasConfig.model_validate(
        {"apiVersion": "sinas.co/v1", "kind": "SinasConfig", "metadata": {"name": name}, "spec": spec}
    )


async def _apply(db: AsyncSession, user: User, spec: dict, *, dry_run=False, prune=False):
    svc = ConfigApplyService(
        db, "org", owner_user_id=str(user.id), auto_commit=False, prune_missing=prune,
    )
    return await svc.apply_config(_config(spec), dry_run=dry_run)


async def _org_connector(db: AsyncSession, user: User, names: dict) -> str:
    result = await _apply(db, user, {"connectors": [{
        "namespace": names["org"], "name": "github", "baseUrl": "https://api.github.example",
        "operations": [{"name": n, "method": m, "path": p} for n, m, p in GITHUB_OPERATIONS],
    }]})
    assert result.success, result.errors
    return f"{names['org']}/github"


async def _agent(db: AsyncSession, ns: str, name: str = "reviewer") -> Agent:
    return (
        await db.execute(
            select(Agent).where(Agent.namespace == ns, Agent.name == name)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _revisions(db: AsyncSession, kind: str, key: str) -> list[ConfigRevision]:
    return list((await db.execute(
        select(ConfigRevision).where(ConfigRevision.resource_kind == kind, ConfigRevision.resource_key == key)
        .order_by(ConfigRevision.id)
    )).scalars())


def _review_overlay(names: dict, connector: str, **extra) -> dict:
    return {
        "target": {"kind": "agent", "package": names["pkg"], "name": f"{names['ns']}/reviewer"},
        "enabledConnectors": {"add": [{"connector": connector, "operations": REVIEW_OPERATIONS}]},
        "toolApprovals": {"rules": [{"match": f"connector__{names['org']}__github__comment-on-issue", "action": "ask"}]},
        **extra,
    }


async def _user_with(db: AsyncSession, *keys: str) -> User:
    role = Role(name=f"role-{uuid.uuid4().hex[:8]}")
    db.add(role)
    await db.flush()
    for key in keys:
        db.add(RolePermission(role_id=role.id, permission_key=key, permission_value=True))
    user = User(email=f"u-{uuid.uuid4().hex[:8]}@example.com")
    db.add(user)
    await db.flush()
    db.add(UserRole(role_id=role.id, user_id=user.id, active=True))
    await db.flush()
    return user


# --------------------------------------------------------------- the effective agent


class TestEffectiveAgent:
    async def test_added_connector_subset_and_prepended_ask_rule(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        connector = await _org_connector(db, admin_user, names)
        r = await client.post(
            "/api/v1/overlays", json=_review_overlay(names, connector), headers=auth_headers(admin_user)
        )
        assert r.status_code == 201, r.text
        assert r.json()["status"] == "applied"

        agent = await _agent(db, names["ns"])
        # Still the package's: the overlay doesn't detach it.
        assert agent.managed_by == f"pkg:{names['pkg']}"
        assert agent.enabled_connectors == [{"connector": connector, "operations": REVIEW_OPERATIONS}]
        assert agent.enabled_functions == [f"{names['ns']}/lookup"]  # the package's, untouched

        # What chat gets: exactly those operations of the connector.
        tools = await ConnectorToolConverter().get_available_connectors(
            db, enabled_connectors=agent.enabled_connectors, user_id=str(admin_user.id)
        )
        prefix = f"connector__{names['org']}__github__"
        assert sorted(t["function"]["name"] for t in tools) == sorted(prefix + op for op in REVIEW_OPERATIONS)
        # The others can't be run through this agent either.
        for op in ("merge-pull", "delete-branch", "create-release"):
            out = await ConnectorToolConverter().execute_connector_tool(
                db, prefix + op, {}, user_id=str(admin_user.id), enabled_connectors=agent.enabled_connectors,
            )
            assert "is not enabled for this agent" in out["error"], out

        # The org's ask rule comes first, so it beats the package's auto rule
        # for the same tool; reads stay auto.
        assert agent.tool_approvals["rules"][0] == {"match": prefix + "comment-on-issue", "action": "ask"}
        assert resolve_action(agent.tool_approvals, prefix + "comment-on-issue", False, set()) == "ask"
        for op in ("get-pull", "list-pull-files", "get-file-content"):
            assert resolve_action(agent.tool_approvals, prefix + op, False, set()) == "auto"

    async def test_all_operations_layer(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        ns = names["ns"]
        r = await client.post("/api/v1/overlays", headers=auth_headers(admin_user), json={
            "target": {"kind": "agents", "package": names["pkg"], "key": f"{ns}/reviewer"},
            "enabledFunctions": {"remove": [f"{ns}/lookup"]},
            "systemPrompt": {"append": "Answer in Dutch."},
            "model": {"set": "gpt-test"},
            "temperature": {"set": 0.1},
            "maxTokens": {"set": 2000},
            "systemTools": {"remove": ["codeExecution"]},
            "toolApprovals": {"default": "ask"},
        })
        assert r.status_code == 201, r.text
        agent = await _agent(db, ns)
        assert agent.enabled_functions == []
        assert agent.system_prompt == "Review.\n\n## Organization instructions\n\nAnswer in Dutch."
        assert (agent.model, agent.temperature, agent.max_tokens) == ("gpt-test", 0.1, 2000)
        assert agent.system_tools == []
        assert agent.tool_approvals["default"] == "ask"
        assert agent.tool_approvals["rules"] == [{"match": "connector__*__comment-on-issue", "action": "auto"}]

    async def test_an_upgrade_keeps_the_overlay_and_brings_the_authors_change(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        r = await client.post("/api/v1/overlays", headers=auth_headers(admin_user), json={
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"},
            "systemPrompt": {"append": "Be brief."},
        })
        assert r.status_code == 201, r.text
        await _install(db, admin_user, names, version="1.1.0", prompt="Review carefully.")
        agent = await _agent(db, names["ns"])
        assert agent.system_prompt == "Review carefully.\n\n## Organization instructions\n\nBe brief."
        assert agent.managed_by == f"pkg:{names['pkg']}"
        last = (await _revisions(db, "agents", f"{names['ns']}/reviewer"))[-1]
        assert last.cause == f"package:{names['pkg']}@1.1.0"


# --------------------------------------------------------------- CRUD, history, permission


class TestOverlayCrud:
    async def test_create_read_update_delete_with_history(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        ns, h = names["ns"], auth_headers(admin_user)
        r = await client.post("/api/v1/overlays", headers=h, json={
            "target": {"package": names["pkg"], "key": f"{ns}/reviewer"},
            "model": {"set": "first"},
        })
        assert r.status_code == 201, r.text
        body = r.json()
        overlay_id = body["id"]
        assert body["target"] == {
            "kind": "agents", "package": names["pkg"], "package_name": names["pkg"], "key": f"{ns}/reviewer",
        }
        assert body["operations"] == {"model": {"set": "first"}}

        # One per target.
        again = await client.post("/api/v1/overlays", headers=h, json={
            "target": {"package": names["pkg"], "key": f"{ns}/reviewer"}, "model": {"set": "x"},
        })
        assert again.status_code == 400 and "already exists" in again.json()["detail"]

        assert (await client.get(f"/api/v1/overlays/{overlay_id}", headers=h)).json()["status"] == "applied"
        listed = (await client.get(f"/api/v1/overlays?package={names['pkg']}", headers=h)).json()
        assert [o["id"] for o in listed] == [overlay_id]
        status = (await client.get(f"/api/v1/overlays/{overlay_id}/status", headers=h)).json()
        assert status["status"] == "applied"

        r = await client.put(f"/api/v1/overlays/{overlay_id}", headers=h, json={"model": {"set": "second"}})
        assert r.status_code == 200, r.text
        assert (await _agent(db, ns)).model == "second"
        moved = await client.put(f"/api/v1/overlays/{overlay_id}", headers=h, json={
            "target": {"package": names["pkg"], "key": f"{ns}/guarded"}, "temperature": {"set": 0.2},
        })
        assert moved.status_code == 400

        r = await client.delete(f"/api/v1/overlays/{overlay_id}", headers=h)
        assert r.status_code == 204
        agent = await _agent(db, ns)
        assert agent.model is None  # back to the package's
        assert agent.managed_by == f"pkg:{names['pkg']}"
        assert await db.get(Overlay, uuid.UUID(overlay_id)) is None

        # History per layer: the overlay's own, and the agent's with its cause.
        okey = f"agents:{names['pkg']}:{ns}/reviewer"
        assert [x.action for x in await _revisions(db, "overlays", okey)] == ["create", "update", "delete"]
        agent_revs = await _revisions(db, "agents", f"{ns}/reviewer")
        overlay_revs = [x for x in agent_revs if (x.cause or "").startswith("overlay:")]
        assert [x.cause for x in overlay_revs] == [f"overlay:{overlay_id}"] * 3
        assert [x.changes["model"]["to"] for x in overlay_revs] == ["first", "second", None]

        # Restorable from history ("Reset to package" can be undone).
        create = (await _revisions(db, "overlays", okey))[0]
        r = await client.post(f"/api/v1/config/history/{create.id}/restore", headers=h)
        assert r.status_code == 200, r.text
        assert (await _agent(db, ns)).model == "first"

    async def test_adapt_permission_is_on_the_target(self, client, db, admin_user, test_user, names):
        await _install(db, admin_user, names)
        ns = names["ns"]
        body = {"target": {"package": names["pkg"], "key": f"{ns}/reviewer"}, "model": {"set": "m"}}
        # Read and update on agents aren't adapt.
        r = await client.post("/api/v1/overlays", json=body, headers=auth_headers(test_user))
        assert r.status_code == 403
        assert f"sinas.agents/{ns}/reviewer.adapt:all" in r.json()["detail"]

        adapter = await _user_with(db, f"sinas.agents/{ns}/reviewer.adapt:all")
        r = await client.post("/api/v1/overlays", json=body, headers=auth_headers(adapter))
        assert r.status_code == 201, r.text
        overlay_id = r.json()["id"]
        # Only that agent.
        other = {"target": {"package": names["pkg"], "key": f"{ns}/sealed"}, "description": "x"}
        r = await client.post("/api/v1/overlays", json=other, headers=auth_headers(adapter))
        assert r.status_code == 403

        # Readers of the agent see it; others don't.
        assert (await client.get(f"/api/v1/overlays/{overlay_id}", headers=auth_headers(test_user))).status_code == 200
        r = await client.put(f"/api/v1/overlays/{overlay_id}", json={"model": {"set": "n"}}, headers=auth_headers(test_user))
        assert r.status_code == 403
        stranger = await _user_with(db, "sinas.functions/*/*.read:all")
        assert (await client.get(f"/api/v1/overlays/{overlay_id}", headers=auth_headers(stranger))).status_code == 404
        assert (await client.get("/api/v1/overlays", headers=auth_headers(stranger))).json() == []

    def test_adapt_is_registered_for_agents(self):
        from app.core.permission_registry import PERMISSION_REGISTRY

        agents = next(e for e in PERMISSION_REGISTRY if e["resource"] == "agents")
        assert "adapt" in agents["actions"]

    async def test_a_direct_edit_of_the_package_agent_is_still_refused(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        ns, h = names["ns"], auth_headers(admin_user)
        r = await client.post("/api/v1/overlays", headers=h, json={
            "target": {"package": names["pkg"], "key": f"{ns}/reviewer"}, "model": {"set": "m"},
        })
        assert r.status_code == 201
        r = await client.put(f"/api/v1/agents/{ns}/reviewer", json={"description": "ours"}, headers=h)
        assert r.status_code == 409, r.text
        assert "Adapt it (/api/v1/overlays)" in r.json()["detail"]


class TestTargetLayers:
    """GET /api/v1/overlays/target: what the console's Adapt and Layers start
    from (the package's values, the effective ones, the locks)."""

    async def test_base_effective_locks_and_overlay(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        ns, h = names["ns"], auth_headers(admin_user)
        params = {"package": names["pkg"], "key": f"{ns}/reviewer"}
        r = await client.get("/api/v1/overlays/target", params=params, headers=h)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["target"]["package_name"] == names["pkg"] and body["target"]["kind"] == "agents"
        assert body["package_version"] == "1.0.0"
        assert body["overlay_id"] is None and body["owned_by_package"] is True
        assert body["locked"] == []
        assert "enabledFunctions" in body["adaptable"] and "toolApprovals" in body["adaptable"]
        assert body["base"]["enabled_functions"] == [f"{ns}/lookup"]
        assert body["base"]["system_prompt"] == "Review."
        assert body["effective"] == body["base"]

        r = await client.post("/api/v1/overlays", headers=h, json={
            "target": {"package": names["pkg"], "key": f"{ns}/reviewer"},
            "systemPrompt": {"append": "Be brief."}, "model": {"set": "m2"},
        })
        assert r.status_code == 201, r.text
        body = (await client.get("/api/v1/overlays/target", params=params, headers=h)).json()
        assert body["overlay_id"] == r.json()["id"]
        assert body["base"]["model"] is None and body["effective"]["model"] == "m2"
        assert body["effective"]["system_prompt"].startswith("Review.")
        assert body["effective"]["system_prompt"].endswith("Be brief.")

    async def test_locks(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        ns, h = names["ns"], auth_headers(admin_user)
        guarded = (await client.get("/api/v1/overlays/target", headers=h, params={
            "package": names["pkg"], "key": f"{ns}/guarded",
        })).json()
        assert guarded["locked"] == ["model", "systemPrompt"]
        sealed = (await client.get("/api/v1/overlays/target", headers=h, params={
            "package": names["pkg"], "key": f"{ns}/sealed",
        })).json()
        assert sealed["locked"] == sealed["adaptable"]

    async def test_not_installed_and_permission(self, client, db, admin_user, test_user, names):
        await _install(db, admin_user, names)
        ns = names["ns"]
        r = await client.get("/api/v1/overlays/target", headers=auth_headers(admin_user), params={
            "package": "no-such-install", "key": f"{ns}/reviewer",
        })
        assert r.status_code == 200
        assert r.json()["base"] is None and r.json()["package_version"] is None
        assert r.json()["owned_by_package"] is False
        params = {"package": names["pkg"], "key": f"{ns}/reviewer"}
        stranger = await _user_with(db, "sinas.functions/*/*.read:all")
        r = await client.get("/api/v1/overlays/target", params=params, headers=auth_headers(stranger))
        assert r.status_code == 403
        adapter = await _user_with(db, f"sinas.agents/{ns}/reviewer.adapt:all")
        r = await client.get("/api/v1/overlays/target", params=params, headers=auth_headers(adapter))
        assert r.status_code == 200


    async def test_the_audit_log_records_the_permission_that_granted(
        self, client, db, admin_user, names, monkeypatch
    ):
        from app.api.v1.endpoints import overlays as endpoint

        await _install(db, admin_user, names)
        ns = names["ns"]
        recorded: list[tuple[str, bool]] = []
        real = endpoint.set_permission_used

        def record(request, perm, has_perm=True):
            recorded.append((perm, has_perm))
            return real(request, perm, has_perm=has_perm)

        monkeypatch.setattr(endpoint, "set_permission_used", record)
        params = {"package": names["pkg"], "key": f"{ns}/reviewer"}
        reader = await _user_with(db, f"sinas.agents/{ns}/reviewer.read:all")
        r = await client.get("/api/v1/overlays/target", params=params, headers=auth_headers(reader))
        assert r.status_code == 200
        assert recorded[-1] == (f"sinas.agents/{ns}/reviewer.read:all", True)
        adapter = await _user_with(db, f"sinas.agents/{ns}/reviewer.adapt:all")
        r = await client.get("/api/v1/overlays/target", params=params, headers=auth_headers(adapter))
        assert recorded[-1] == (f"sinas.agents/{ns}/reviewer.adapt:all", True)


# --------------------------------------------------------------- what an overlay can't do


class TestRefused:
    @pytest.mark.parametrize("approvals", [
        {"rules": [{"match": "connector__*", "action": "auto"}]},
        {"default": "auto"},
    ])
    async def test_loosening_approvals(self, client, db, admin_user, names, approvals):
        await _install(db, admin_user, names)
        r = await client.post("/api/v1/overlays", headers=auth_headers(admin_user), json={
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"}, "toolApprovals": approvals,
        })
        assert r.status_code == 422, r.text
        assert "never loosens approvals" in r.text

    async def test_adding_a_system_tool(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        r = await client.post("/api/v1/overlays", headers=auth_headers(admin_user), json={
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"},
            "systemTools": {"add": ["packageManagement"]},
        })
        assert r.status_code == 422, r.text
        assert "can only be switched off" in r.text

    async def test_fields_outside_the_whitelist(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        r = await client.post("/api/v1/overlays", headers=auth_headers(admin_user), json={
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"},
            "hooks": {"set": {}},
        })
        assert r.status_code == 422 and "not adaptable by an overlay: hooks" in r.text

    async def test_locked_fields(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        ns, h = names["ns"], auth_headers(admin_user)
        r = await client.post("/api/v1/overlays", headers=h, json={
            "target": {"package": names["pkg"], "key": f"{ns}/guarded"}, "model": {"set": "m"},
        })
        assert r.status_code == 400, r.text
        assert "doesn't let model be adapted" in r.json()["detail"]
        # What isn't locked is adaptable.
        r = await client.post("/api/v1/overlays", headers=h, json={
            "target": {"package": names["pkg"], "key": f"{ns}/guarded"}, "temperature": {"set": 0.3},
        })
        assert r.status_code == 201, r.text
        r = await client.post("/api/v1/overlays", headers=h, json={
            "target": {"package": names["pkg"], "key": f"{ns}/sealed"}, "temperature": {"set": 0.3},
        })
        assert r.status_code == 400 and "doesn't let temperature be adapted" in r.json()["detail"]
        assert (await _agent(db, ns, "sealed")).temperature == 0.7

    async def test_adaptable_is_a_package_authors_only(self, client, db, admin_user, names):
        result = await _apply(db, admin_user, {"agents": [
            {"namespace": names["ns"], "name": "mine", "adaptable": False},
        ]})
        assert not result.success
        assert "adaptable is only for resources a package ships" in result.errors[0]
        r = await client.post("/api/v1/agents", headers=auth_headers(admin_user), json={
            "namespace": names["ns"], "name": "mine", "adaptable": False,
        })
        assert r.status_code == 422

    async def test_a_package_cant_ship_overlays(self, db, admin_user, names):
        source = PACKAGE_YAML.format(version="1.0.0", prompt="x", pkg=names["pkg"], ns=names["ns"]) + (
            "  overlays:\n"
            "    - target: {package: other, key: a/b}\n"
            "      model: {set: m}\n"
        )
        with pytest.raises(ValueError, match="can't ship overlays"):
            await PackageService(db).install(source, str(admin_user.id))

    async def test_adding_what_doesnt_exist(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        r = await client.post("/api/v1/overlays", headers=auth_headers(admin_user), json={
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"},
            "enabledFunctions": {"add": [f"{names['org']}/missing"]},
        })
        assert r.status_code == 400, r.text
        assert "don't exist" in r.json()["detail"]
        assert await db.scalar(select(Overlay).where(Overlay.target_package == names["pkg"])) is None


# --------------------------------------------------------------- statuses on read


class TestStatuses:
    async def test_dormant_until_the_package_is_installed(self, client, db, admin_user, names):
        overlay = {
            "target": {"package": names["pkg"], "name": f"{names['ns']}/reviewer"},
            "systemPrompt": {"append": "Org rules."},
        }
        result = await _apply(db, admin_user, {"overlays": [overlay]})
        assert result.success, result.errors
        listed = (await client.get("/api/v1/overlays", params={"package": names["pkg"]}, headers=auth_headers(admin_user))).json()
        assert listed[0]["status"] == "dormant"
        assert "isn't installed" in listed[0]["status_reason"]

        await _install(db, admin_user, names)
        assert (await _agent(db, names["ns"])).system_prompt.endswith("Org rules.")
        listed = (await client.get("/api/v1/overlays", params={"package": names["pkg"]}, headers=auth_headers(admin_user))).json()
        assert listed[0]["status"] == "applied"

    async def test_bound_to_the_declared_package(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        r = await client.post("/api/v1/overlays", headers=auth_headers(admin_user), json={
            "target": {"package": names["pkg"], "packageName": "another-package", "key": f"{names['ns']}/reviewer"},
            "model": {"set": "m"},
        })
        assert r.status_code == 201, r.text
        assert r.json()["status"] == "dormant"
        assert (await _agent(db, names["ns"])).model is None
        # A re-install of the package doesn't pick it up either.
        await _install(db, admin_user, names, version="1.0.1")
        assert (await _agent(db, names["ns"])).model is None

    async def test_rebinding_to_another_package_name_takes_the_old_binding_back(
        self, client, db, admin_user, names
    ):
        """A PUT changing only the declared package name makes the overlay
        dormant: what it set on the agent goes back to the package's."""
        await _install(db, admin_user, names)
        h = auth_headers(admin_user)
        r = await client.post("/api/v1/overlays", headers=h, json={
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"}, "model": {"set": "m"},
        })
        assert r.status_code == 201, r.text
        overlay_id = r.json()["id"]
        assert (await _agent(db, names["ns"])).model == "m"

        r = await client.put(f"/api/v1/overlays/{overlay_id}", headers=h, json={
            "target": {"package": names["pkg"], "packageName": "another-package", "key": f"{names['ns']}/reviewer"},
            "model": {"set": "m"},
        })
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "dormant"
        assert (await _agent(db, names["ns"])).model is None

        # And back: it applies again.
        r = await client.put(f"/api/v1/overlays/{overlay_id}", headers=h, json={
            "target": {"package": names["pkg"], "packageName": names["pkg"], "key": f"{names['ns']}/reviewer"},
            "model": {"set": "m"},
        })
        assert r.status_code == 200, r.text
        assert (await _agent(db, names["ns"])).model == "m"

    async def test_dormant_once_detached(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        h = auth_headers(admin_user)
        r = await client.post("/api/v1/overlays", headers=h, json={
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"}, "model": {"set": "m"},
        })
        r = await client.post(f"/api/v1/packages/{names['pkg']}/detach", headers=h,
                              json={"kind": "agents", "key": f"{names['ns']}/reviewer"})
        assert r.status_code == 200, r.text
        listed = (await client.get("/api/v1/overlays", params={"package": names["pkg"]}, headers=h)).json()
        assert listed[0]["status"] == "dormant" and "detached" in listed[0]["status_reason"]
        assert (await _agent(db, names["ns"])).model == "m"  # keeps its effective values

    async def test_broken_when_an_added_reference_goes(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        h = auth_headers(admin_user)
        result = await _apply(db, admin_user, {"functions": [
            {"namespace": names["org"], "name": "extra", "code": "def handler(input, context):\n    return {}\n"},
        ]})
        assert result.success, result.errors
        r = await client.post("/api/v1/overlays", headers=h, json={
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"},
            "enabledFunctions": {"add": [f"{names['org']}/extra"]},
        })
        assert r.status_code == 201 and r.json()["status"] == "applied"
        fn = await db.scalar(select(Function).where(Function.namespace == names["org"]))
        await db.delete(fn)
        await db.flush()
        status = (await client.get(f"/api/v1/overlays/{r.json()['id']}/status", headers=h)).json()
        assert status["status"] == "broken"
        assert f"function '{names['org']}/extra'" in status["status_reason"]

    async def test_uninstall_leaves_it_dormant_and_a_reinstall_applies_it(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        h = auth_headers(admin_user)
        r = await client.post("/api/v1/overlays", headers=h, json={
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"}, "model": {"set": "m"},
        })
        overlay_id = r.json()["id"]
        await PackageService(db).uninstall(names["pkg"], actor_user_id=str(admin_user.id))
        status = (await client.get(f"/api/v1/overlays/{overlay_id}/status", headers=h)).json()
        assert status["status"] == "dormant"
        await _install(db, admin_user, names)
        assert (await _agent(db, names["ns"])).model == "m"

    async def test_an_upgrade_that_locks_a_used_field_is_refused(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        r = await client.post("/api/v1/overlays", headers=auth_headers(admin_user), json={
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"}, "model": {"set": "m"},
        })
        assert r.status_code == 201
        source = PACKAGE_YAML.format(version="2.0.0", prompt="x", pkg=names["pkg"], ns=names["ns"]).replace(
            "      description: Reviews pull requests\n",
            "      description: Reviews pull requests\n      adaptable: {locked: [model]}\n",
        )
        with pytest.raises(ValueError, match="doesn't let model be adapted"):
            await PackageService(db).install(source, str(admin_user.id))

    async def test_redundant(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        r = await client.post("/api/v1/overlays", headers=auth_headers(admin_user), json={
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"},
            "enabledFunctions": {"add": [f"{names['ns']}/lookup"]},
            "systemTools": {"remove": ["artifacts"]},
        })
        assert r.status_code == 201, r.text
        assert r.json()["status"] == "redundant"
        assert "already has" in r.json()["status_reason"]
        assert "no 'artifacts' to remove" in r.json()["status_reason"]


# --------------------------------------------------------------- config and export


class TestConfigAndExport:
    async def test_managed_export_carries_overlays_and_round_trips(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        connector = await _org_connector(db, admin_user, names)
        overlay = _review_overlay(names, connector, systemPrompt={"append": "Org rules."}, model={"set": None})
        result = await _apply(db, admin_user, {"overlays": [overlay]})
        assert result.success, result.errors
        effective = await _agent(db, names["ns"])
        assert effective.system_prompt.endswith("Org rules.")
        before = (effective.enabled_connectors, effective.tool_approvals, effective.system_prompt)

        exported = yaml.safe_load(await ConfigExportService(db, managed_only=True).export_config())
        mine = [o for o in exported["spec"]["overlays"] if o["target"]["package"] == names["pkg"]]
        assert mine == [{
            "target": {"kind": "agents", "package": names["pkg"], "packageName": names["pkg"], "key": f"{names['ns']}/reviewer"},
            "enabledConnectors": {"add": [{"connector": connector, "operations": REVIEW_OPERATIONS}]},
            "systemPrompt": {"append": "Org rules."},
            "model": {"set": None},
            "toolApprovals": {"rules": [{"match": f"connector__{names['org']}__github__comment-on-issue", "action": "ask"}]},
        }]
        # Not the package's rows.
        assert all(a["namespace"] != names["ns"] for a in exported["spec"]["agents"])

        # The full export is a flattened snapshot: the agent as it runs.
        full = yaml.safe_load(await ConfigExportService(db).export_config())
        agent = next(a for a in full["spec"]["agents"] if a["namespace"] == names["ns"] and a["name"] == "reviewer")
        assert agent["systemPrompt"].endswith("Org rules.")
        assert any(o["target"]["package"] == names["pkg"] for o in full["spec"]["overlays"])

        # Reset, then apply the export: the same agent again.
        row = await db.scalar(select(Overlay).where(Overlay.target_package == names["pkg"]))
        r = await client.delete(f"/api/v1/overlays/{row.id}", headers=auth_headers(admin_user))
        assert r.status_code == 204
        assert (await _agent(db, names["ns"])).system_prompt == "Review."
        result = await _apply(db, admin_user, {"overlays": mine})
        assert result.success, result.errors
        again = await _agent(db, names["ns"])
        assert (again.enabled_connectors, again.tool_approvals, again.system_prompt) == before
        # And re-applying it changes nothing.
        result = await _apply(db, admin_user, {"overlays": mine})
        assert result.summary.unchanged.get("overlays") == 1

    async def test_a_pruned_overlay_is_deleted_and_its_agent_reset(self, db, admin_user, names):
        """A config that no longer declares its overlay, applied with prune,
        removes it, and the agent goes back to the package's."""
        await _install(db, admin_user, names)
        overlay = {
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"},
            "systemPrompt": {"append": "Org rules."}, "model": {"set": "m"},
        }
        result = await _apply(db, admin_user, {"overlays": [overlay]})
        assert result.success, result.errors
        assert (await _agent(db, names["ns"])).model == "m"

        preview = await _apply(db, admin_user, {"overlays": []}, prune=True, dry_run=True)
        assert preview.success, preview.errors
        assert preview.summary.deleted.get("overlays") == 1
        assert await db.scalar(select(Overlay).where(Overlay.target_package == names["pkg"])) is not None

        result = await _apply(db, admin_user, {"overlays": []}, prune=True)
        assert result.success, result.errors
        assert result.summary.deleted.get("overlays") == 1
        assert await db.scalar(select(Overlay).where(Overlay.target_package == names["pkg"])) is None
        agent = await _agent(db, names["ns"])
        assert (agent.model, agent.system_prompt) == (None, "Review.")
        assert agent.managed_by == f"pkg:{names['pkg']}"

    async def test_a_preview_accepts_a_provider_the_same_config_creates(self, db, admin_user, names):
        await _install(db, admin_user, names)
        provider = f"prov-{names['org']}"

        def spec(overlay_extra=None, **provider_extra):
            return {
                "llmProviders": [{"name": provider, "type": "openai", "models": ["m"], **provider_extra}],
                "overlays": [{
                    "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"},
                    "llmProviderName": {"set": provider}, **(overlay_extra or {}),
                }],
            }

        result = await _apply(db, admin_user, spec(), dry_run=True)
        assert result.success, result.errors
        # One the same config switches off fails, as the apply would.
        result = await _apply(db, admin_user, spec(isActive=False), dry_run=True)
        assert not result.success
        assert "switched off" in result.errors[0]
        # And the apply itself.
        result = await _apply(db, admin_user, spec())
        assert result.success, result.errors

        # Stored switched off, redeclared without isActive: it stays off
        # (isActive is kept unless declared), so a changed overlay that
        # selects it fails in the preview as in the apply.
        result = await _apply(db, admin_user, {"llmProviders": [
            {"name": provider, "type": "openai", "models": ["m"], "isActive": False}
        ]})
        assert result.success, result.errors
        changed = spec({"model": {"set": "m"}})
        preview = await _apply(db, admin_user, changed, dry_run=True)
        assert not preview.success
        assert "switched off" in preview.errors[0]
        result = await _apply(db, admin_user, changed)
        assert not result.success
        assert "switched off" in result.errors[0]

    async def test_a_config_preview_refuses_what_the_apply_would(self, db, admin_user, names):
        await _install(db, admin_user, names)
        result = await _apply(db, admin_user, {"overlays": [{
            "target": {"package": names["pkg"], "key": f"{names['ns']}/sealed"}, "model": {"set": "m"},
        }]}, dry_run=True)
        assert not result.success
        assert "doesn't let model be adapted" in result.errors[0]


# --------------------------------------------------------------- merge rules (pure)


class TestMerge:
    def _base(self, **kw):
        from app.schemas.spec.agent import AgentSpec

        return AgentSpec.model_validate({"namespace": "p", "name": "a", **kw})

    def test_list_add_replaces_the_packages_entry_for_that_reference(self):
        from app.services.resources.agent_overlay import layer_agent

        base = self._base(enabledConnectors=[{"connector": "x/gh", "operations": ["get-pull"]}, {"connector": "x/slack"}])
        out = layer_agent(base, {"enabled_connectors": {
            "add": [{"connector": "x/gh", "operations": ["get-pull", "comment-on-issue"]}], "remove": ["x/slack"],
        }})
        assert out.enabled_connectors == [{"connector": "x/gh", "operations": ["get-pull", "comment-on-issue"]}]

    def test_bare_names_mean_default_and_package_additions_still_arrive(self):
        from app.services.resources.agent_overlay import layer_agent

        ops = {"enabled_functions": {"add": ["extra"], "remove": ["old"]}}
        v1 = layer_agent(self._base(enabledFunctions=["default/old", "p/keep"]), ops)
        assert v1.enabled_functions == ["p/keep", "default/extra"]
        v2 = layer_agent(self._base(enabledFunctions=["default/old", "p/keep", "p/new"]), ops)
        assert v2.enabled_functions == ["p/keep", "p/new", "default/extra"]

    def test_approvals_only_get_stricter(self):
        from app.services.resources.agent_overlay import layer_agent

        base = self._base(toolApprovals={"default": "ask", "rules": [{"match": "a*", "action": "auto"}]})
        out = layer_agent(base, {"tool_approvals": {"default": None, "rules": [{"match": "ab", "action": "ask"}]}})
        assert out.tool_approvals == {"default": "ask", "rules": [
            {"match": "ab", "action": "ask"}, {"match": "a*", "action": "auto"},
        ]}
        assert resolve_action(out.tool_approvals, "ab", False, set()) == "ask"
        assert resolve_action(out.tool_approvals, "ac", False, set()) == "auto"

    def test_conflicts_name_both_package_values_and_the_orgs(self):
        from app.services.resources.agent_overlay import conflicts

        found = conflicts(self._base(model="a"), self._base(model="b"), {"model": {"set": "org"}})
        assert found == ["model: the package changed it from 'a' to 'b'; the overlay's 'org' keeps winning"]
        assert conflicts(self._base(model="a"), self._base(model="a"), {"model": {"set": "org"}}) == []
