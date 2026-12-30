"""Overlays and package installs: the three-way check.

Every package preview and install checks each overlay on the package's
resources against the new version (the installed version, the new one, the
overlay) and gives it a status: applied, redundant, conflict, broken,
dormant or suspended. A conflict stays on the overlay until it is written
again or a later install finds none. A broken overlay refuses the install
unless the operator passes suspendBrokenOverlays; then it is suspended
(kept, listed, not applied) until written again. Uninstalling leaves overlays dormant, and
reinstalling the same package applies them again.
"""

import uuid
from pathlib import Path
from typing import Any, Optional

import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.function import Function
from app.models.overlay import Overlay
from app.models.user import User
from app.schemas.config import SinasConfig
from app.services.config_apply import ConfigApplyService
from app.services.package_service import PACKAGE_SKIP_TYPES, PackageService
from tests.conftest import auth_headers
from tests.unit.test_overlays import _agent, names  # noqa: F401 (fixture)
from tests.unit.test_package_dependencies import fake_repos  # noqa: F401 (fixture)

CODE = "def handler(input, context):\n    return {}\n"


def _package(
    names: dict, version: str, agents: dict[str, dict[str, Any]], *, functions=("lookup",),
) -> str:
    """A package with these functions and agents (name -> extra fields)."""
    ns = names["ns"]
    return yaml.safe_dump({
        "apiVersion": "sinas.co/v1",
        "kind": "SinasPackage",
        "package": {"name": names["pkg"], "version": version},
        "spec": {
            "functions": [{"namespace": ns, "name": f, "code": CODE} for f in functions],
            "agents": [
                {"namespace": ns, "name": name, "systemPrompt": f"{name} v{version}.", **extra}
                for name, extra in agents.items()
            ],
        },
    }, sort_keys=False)


async def _install(db: AsyncSession, user: User, source: str, **kwargs):
    service = PackageService(db)
    _package_row, result = await service.install(source, str(user.id), **kwargs)
    assert result.success, result.errors
    return result, service


async def _overlay(client, user: User, names: dict, agent: str, **ops) -> dict:
    r = await client.post("/api/v1/overlays", headers=auth_headers(user), json={
        "target": {"package": names["pkg"], "key": f"{names['ns']}/{agent}"}, **ops,
    })
    assert r.status_code == 201, r.text
    return r.json()


async def _preview(client, user: User, source: str, **flags) -> dict:
    r = await client.post("/api/v1/packages/preview", headers=auth_headers(user), json={"source": source, **flags})
    assert r.status_code == 200, r.text
    return r.json()


def _by_agent(overlays: list[dict]) -> dict[str, dict]:
    return {o["target"]["key"].split("/", 1)[1]: o for o in overlays}


async def _stored(db: AsyncSession, overlay_id: str) -> Overlay:
    return (
        await db.execute(
            select(Overlay).where(Overlay.id == uuid.UUID(overlay_id)).execution_options(populate_existing=True)
        )
    ).scalar_one()


# --------------------------------------------------------------- statuses


class TestUpgradeStatuses:
    async def test_preview_and_install_report_each_overlays_status(self, client, db, admin_user, names):
        v1 = _package(names, "1.0.0", {
            "reviewer": {"model": "model-a"}, "writer": {}, "triage": {}, "closer": {},
        })
        await _install(db, admin_user, v1)
        conflict = await _overlay(client, admin_user, names, "reviewer", model={"set": "org-model"})
        redundant = await _overlay(client, admin_user, names, "writer", systemTools={"remove": ["codeExecution"]})
        applied = await _overlay(client, admin_user, names, "triage", systemPrompt={"append": "Org rules."})
        r = await client.post("/api/v1/overlays", headers=auth_headers(admin_user), json={
            "target": {"package": names["pkg"], "packageName": "another-package", "key": f"{names['ns']}/closer"},
            "model": {"set": "x"},
        })
        assert r.status_code == 201, r.text
        dormant = r.json()

        # v2 changes the model the reviewer overlay sets.
        v2 = _package(names, "2.0.0", {
            "reviewer": {"model": "model-b"}, "writer": {}, "triage": {}, "closer": {},
        })
        preview = await _preview(client, admin_user, v2)
        assert preview["success"], preview["errors"]
        statuses = {k: (o["status"], o["id"]) for k, o in _by_agent(preview["overlays"]).items()}
        assert statuses == {
            "reviewer": ("conflict", conflict["id"]),
            "writer": ("redundant", redundant["id"]),
            "triage": ("applied", applied["id"]),
            "closer": ("dormant", dormant["id"]),
        }
        reviewer = _by_agent(preview["overlays"])["reviewer"]
        assert reviewer["status_reason"] == (
            "model: the package changed it from 'model-a' to 'model-b'; the overlay's 'org-model' keeps winning"
        )
        assert any("is conflict: model: the package changed it" in w for w in preview["warnings"])
        assert any("is redundant" in w for w in preview["warnings"])
        # The preview of the agent's update shows the effective change only:
        # the org's model keeps winning, so the package's new model isn't one.
        assert (await _agent(db, names["ns"])).model == "org-model"

        r = await client.post("/api/v1/packages/install", headers=auth_headers(admin_user), json={"source": v2})
        assert r.status_code == 200, r.text
        installed = _by_agent(r.json()["overlays"])
        assert installed["reviewer"]["status"] == "conflict"
        assert any("is conflict" in w for w in r.json()["apply"]["warnings"])

        # Kept on the overlay, with its reason and when.
        row = await _stored(db, conflict["id"])
        assert row.status == "conflict" and "model-b" in row.status_reason and row.checked_at is not None
        assert (await _stored(db, applied["id"])).status == "applied"
        agent = await _agent(db, names["ns"])
        assert agent.model == "org-model"
        assert (await _agent(db, names["ns"], "triage")).system_prompt.endswith("Org rules.")
        assert (await _agent(db, names["ns"], "closer")).model is None  # dormant: not applied

    async def test_a_fresh_install_has_nothing_to_conflict_with(self, client, db, admin_user, names):
        result = await _apply_overlays(db, admin_user, [{
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"}, "model": {"set": "org-model"},
        }])
        assert result.success, result.errors
        source = _package(names, "1.0.0", {"reviewer": {"model": "model-a"}})
        preview = await _preview(client, admin_user, source)
        assert [o["status"] for o in preview["overlays"]] == ["applied"]
        await _install(db, admin_user, source)
        assert (await _agent(db, names["ns"])).model == "org-model"


async def _apply_overlays(db: AsyncSession, user: User, overlays: list[dict]):
    config = SinasConfig.model_validate({
        "apiVersion": "sinas.co/v1", "kind": "SinasConfig", "metadata": {"name": "org"},
        "spec": {"overlays": overlays},
    })
    return await ConfigApplyService(db, "org", owner_user_id=str(user.id), auto_commit=False).apply_config(config)


class TestConflictStays:
    """A conflict the package check finds stays on the overlay, with its
    reason, on every read: a read has no previous version to find it with.
    It goes once the overlay is written again (re-evaluated) or a later
    install's check finds no conflict."""

    async def _conflicted(self, client, db, admin_user, names) -> dict:
        await _install(db, admin_user, _package(names, "1.0.0", {"reviewer": {"model": "model-a"}}))
        overlay = await _overlay(client, admin_user, names, "reviewer", model={"set": "org-model"})
        await _install(db, admin_user, _package(names, "2.0.0", {"reviewer": {"model": "model-b"}}))
        assert (await _stored(db, overlay["id"])).status == "conflict"
        return overlay

    async def _read(self, client, admin_user, names, overlay_id: str) -> list[tuple[str, Optional[str]]]:
        """The status as each read gives it: get, status, list."""
        headers = auth_headers(admin_user)
        got = (await client.get(f"/api/v1/overlays/{overlay_id}", headers=headers)).json()
        status = (await client.get(f"/api/v1/overlays/{overlay_id}/status", headers=headers)).json()
        (listed,) = (await client.get("/api/v1/overlays", params={"package": names["pkg"]}, headers=headers)).json()
        return [(o["status"], o["status_reason"]) for o in (got, status, listed)]

    async def test_reads_keep_the_conflict_and_its_reason(self, client, db, admin_user, names):
        overlay = await self._conflicted(client, db, admin_user, names)
        stored = await _stored(db, overlay["id"])
        reads = await self._read(client, admin_user, names, overlay["id"])
        assert reads == [("conflict", stored.status_reason)] * 3
        assert "changed it from 'model-a' to 'model-b'" in stored.status_reason
        r = await client.get(f"/api/v1/overlays/{overlay['id']}/status", headers=auth_headers(admin_user))
        assert r.json()["checked_at"].startswith(stored.checked_at.isoformat()[:19])
        assert (await _agent(db, names["ns"])).model == "org-model"  # still applied

    async def test_a_later_install_without_a_conflict_clears_it(self, client, db, admin_user, names):
        overlay = await self._conflicted(client, db, admin_user, names)
        # v3 leaves the model as v2 had it: nothing changed under the overlay.
        v3 = _package(names, "3.0.0", {"reviewer": {"model": "model-b"}})
        assert [o["status"] for o in (await _preview(client, admin_user, v3))["overlays"]] == ["applied"]
        await _install(db, admin_user, v3)
        assert (await _stored(db, overlay["id"])).status == "applied"
        assert {s for s, _ in await self._read(client, admin_user, names, overlay["id"])} == {"applied"}

    async def test_a_later_install_that_conflicts_again_keeps_it(self, client, db, admin_user, names):
        overlay = await self._conflicted(client, db, admin_user, names)
        await _install(db, admin_user, _package(names, "3.0.0", {"reviewer": {"model": "model-c"}}))
        row = await _stored(db, overlay["id"])
        assert row.status == "conflict" and "from 'model-b' to 'model-c'" in row.status_reason

    async def test_a_rest_write_that_changes_the_overlay_reevaluates_it(self, client, db, admin_user, names):
        overlay = await self._conflicted(client, db, admin_user, names)
        r = await client.put(f"/api/v1/overlays/{overlay['id']}", headers=auth_headers(admin_user),
                             json={"model": {"set": "org-model-2"}})
        assert r.status_code == 200, r.text
        assert (r.json()["status"], r.json()["status_reason"]) == ("applied", None)
        assert (await _stored(db, overlay["id"])).status == "applied"
        assert {s for s, _ in await self._read(client, admin_user, names, overlay["id"])} == {"applied"}

    async def test_config_apply_clears_it_only_when_it_changes_the_overlay(self, client, db, admin_user, names):
        def spec(model: str) -> list[dict]:
            return [{"target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"}, "model": {"set": model}}]

        assert (await _apply_overlays(db, admin_user, spec("org-model"))).success
        await _install(db, admin_user, _package(names, "1.0.0", {"reviewer": {"model": "model-a"}}))
        await _install(db, admin_user, _package(names, "2.0.0", {"reviewer": {"model": "model-b"}}))
        (row,) = (await db.execute(select(Overlay).execution_options(populate_existing=True))).scalars().all()
        assert row.status == "conflict"
        overlay_id = str(row.id)

        result = await _apply_overlays(db, admin_user, spec("org-model"))  # unchanged: no decision
        assert result.success, result.errors
        assert (await _stored(db, overlay_id)).status == "conflict"
        assert {s for s, _ in await self._read(client, admin_user, names, overlay_id)} == {"conflict"}

        result = await _apply_overlays(db, admin_user, spec("org-model-2"))
        assert result.success, result.errors
        assert (await _stored(db, overlay_id)).status == "applied"
        assert {s for s, _ in await self._read(client, admin_user, names, overlay_id)} == {"applied"}

    async def test_a_target_that_no_longer_applies_reads_as_what_it_is_now(self, client, db, admin_user, names):
        """The kept conflict is about an overlay that applies: detached, its
        target reads dormant; uninstalled, the overlay is dormant."""
        overlay = await self._conflicted(client, db, admin_user, names)
        r = await client.post(f"/api/v1/packages/{names['pkg']}/detach", headers=auth_headers(admin_user),
                              json={"kind": "agents", "key": f"{names['ns']}/reviewer"})
        assert r.status_code == 200, r.text
        assert {s for s, _ in await self._read(client, admin_user, names, overlay["id"])} == {"dormant"}

        await PackageService(db).uninstall(names["pkg"], actor_user_id=str(admin_user.id))
        row = await _stored(db, overlay["id"])
        assert row.status == "dormant" and "uninstalled" in row.status_reason


# --------------------------------------------------------------- broken, suspendBrokenOverlays


class TestBroken:
    async def test_an_upgrade_that_drops_the_target(self, client, db, admin_user, names):
        await _install(db, admin_user, _package(names, "1.0.0", {"reviewer": {}, "writer": {}}))
        overlay = await _overlay(client, admin_user, names, "reviewer", model={"set": "m"})
        v2 = _package(names, "2.0.0", {"writer": {}})

        preview = await _preview(client, admin_user, v2)
        assert not preview["success"]
        (check,) = preview["overlays"]
        assert (check["status"], check["action"]) == ("broken", None)
        assert check["status_reason"] == f"{names['pkg']} 2.0.0 doesn't ship agent '{names['ns']}/reviewer'"
        assert any(f"Overlay {overlay['id']} on agent '{names['ns']}/reviewer' is broken" in e for e in preview["errors"])
        assert any("suspendBrokenOverlays=true" in e for e in preview["errors"])

        with pytest.raises(ValueError, match="breaks 1 overlay"):
            await PackageService(db).install(v2, str(admin_user.id))
        r = await client.post("/api/v1/packages/install", headers=auth_headers(admin_user), json={"source": v2})
        assert r.status_code == 400 and "suspendBrokenOverlays" in r.json()["detail"]
        assert (await _agent(db, names["ns"])).model == "m"  # nothing changed

        preview = await _preview(client, admin_user, v2, suspendBrokenOverlays=True)
        assert preview["success"], preview["errors"]
        assert preview["overlays"][0]["action"] == "suspend"
        assert any(w.startswith("Would suspend (suspendBrokenOverlays)") for w in preview["warnings"])

        r = await client.post("/api/v1/packages/install", headers=auth_headers(admin_user),
                              json={"source": v2, "suspendBrokenOverlays": True})
        assert r.status_code == 200, r.text
        assert r.json()["overlays"][0]["action"] == "suspend"
        assert any(w.startswith("Suspended (suspendBrokenOverlays)") for w in r.json()["apply"]["warnings"])
        # Kept and listed, suspended, with why.
        listed = (await client.get("/api/v1/overlays", params={"package": names["pkg"]}, headers=auth_headers(admin_user))).json()
        assert [(o["id"], o["status"]) for o in listed] == [(overlay["id"], "suspended")]
        assert listed[0]["status_reason"].startswith(f"suspended by installing {names['pkg']} 2.0.0")
        assert "doesn't ship agent" in listed[0]["status_reason"]

    async def test_an_upgrade_that_locks_a_used_field(self, client, db, admin_user, names):
        await _install(db, admin_user, _package(names, "1.0.0", {"reviewer": {}}))
        overlay = await _overlay(client, admin_user, names, "reviewer", model={"set": "m"})
        locked = _package(names, "2.0.0", {"reviewer": {"adaptable": {"locked": ["model"]}}})
        preview = await _preview(client, admin_user, locked)
        assert preview["overlays"][0]["status"] == "broken"
        assert "doesn't let model be adapted" in preview["overlays"][0]["status_reason"]
        # Reported once, as the overlay, not again as the agent it would break.
        assert len(preview["errors"]) == 1, preview["errors"]

        await _install(db, admin_user, locked, suspend_broken_overlays=True)
        agent = await _agent(db, names["ns"])
        assert agent.model is None  # the package's: the overlay isn't applied
        assert agent.system_prompt == "reviewer v2.0.0."
        assert (await _stored(db, overlay["id"])).status == "suspended"

        # Unlocked again: the overlay stays suspended (an operator's call)…
        v3 = _package(names, "3.0.0", {"reviewer": {}})
        preview = await _preview(client, admin_user, v3)
        assert preview["success"]
        assert preview["overlays"][0]["status"] == "suspended"
        assert "write the overlay again to resume it" in preview["overlays"][0]["status_reason"]
        await _install(db, admin_user, v3)
        assert (await _agent(db, names["ns"])).model is None
        assert (await _stored(db, overlay["id"])).status == "suspended"

        # …until written again, even unchanged.
        r = await client.put(f"/api/v1/overlays/{overlay['id']}", headers=auth_headers(admin_user),
                             json={"model": {"set": "m"}})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "applied"
        assert (await _agent(db, names["ns"])).model == "m"

    async def test_a_suspended_overlay_that_still_breaks_isnt_resumed(self, client, db, admin_user, names):
        await _install(db, admin_user, _package(names, "1.0.0", {"reviewer": {}}))
        overlay = await _overlay(client, admin_user, names, "reviewer", model={"set": "m"})
        await _install(
            db, admin_user, _package(names, "2.0.0", {"reviewer": {"adaptable": False}}),
            suspend_broken_overlays=True,
        )
        r = await client.put(f"/api/v1/overlays/{overlay['id']}", headers=auth_headers(admin_user),
                             json={"model": {"set": "m"}})
        assert r.status_code == 400 and "doesn't let model be adapted" in r.json()["detail"]
        assert (await _stored(db, overlay["id"])).status == "suspended"
        assert (await _agent(db, names["ns"])).model is None


class TestPruneCountsTheOverlayAsAUser:
    """An upgrade that removes a resource an overlay adds (here a package
    function the org added to the package's agent) breaks the overlay, as
    removing anything an agent uses would."""

    async def _setup(self, client, db, admin_user, names) -> tuple[dict, str]:
        ns = names["ns"]
        await _install(db, admin_user, _package(
            names, "1.0.0", {"reviewer": {"enabledFunctions": [f"{ns}/lookup"]}}, functions=("lookup", "helper"),
        ))
        overlay = await _overlay(client, admin_user, names, "reviewer", enabledFunctions={"add": [f"{ns}/helper"]})
        assert (await _agent(db, ns)).enabled_functions == [f"{ns}/lookup", f"{ns}/helper"]
        v2 = _package(names, "2.0.0", {"reviewer": {"enabledFunctions": [f"{ns}/lookup"]}})
        return overlay, v2

    async def _helper(self, db, names) -> Optional[Function]:
        return (
            await db.execute(select(Function).where(Function.namespace == names["ns"], Function.name == "helper"))
        ).scalar_one_or_none()

    async def test_preview_and_install_refuse(self, client, db, admin_user, names):
        _overlay_row, v2 = await self._setup(client, db, admin_user, names)
        preview = await _preview(client, admin_user, v2)
        assert not preview["success"]
        check = preview["overlays"][0]
        assert check["status"] == "broken"
        assert check["status_reason"] == (
            f"the overlay adds function '{names['ns']}/helper', which this version of the package no longer ships"
        )
        with pytest.raises(ValueError, match="no longer ships"):
            await PackageService(db).install(v2, str(admin_user.id))
        assert await self._helper(db, names) is not None

    async def test_suspended_the_function_goes_and_the_agent_is_the_packages(self, client, db, admin_user, names):
        overlay, v2 = await self._setup(client, db, admin_user, names)
        result, _service = await _install(db, admin_user, v2, suspend_broken_overlays=True)
        assert result.summary.deleted.get("functions") == 1, result.summary
        assert await self._helper(db, names) is None
        assert (await _agent(db, names["ns"])).enabled_functions == [f"{names['ns']}/lookup"]
        assert (await _stored(db, overlay["id"])).status == "suspended"

    async def test_the_prune_itself_counts_the_overlays_additions(self, client, db, admin_user, names):
        """Without the package check in front (a config apply with the
        package's ownership), the prune still sees the overlay's addition as
        a use of the function and refuses to remove it."""
        _overlay_row, v2 = await self._setup(client, db, admin_user, names)
        config = SinasConfig.model_validate(yaml.safe_load(v2))
        service = ConfigApplyService(
            db, names["pkg"], owner_user_id=str(admin_user.id), managed_by=f"pkg:{names['pkg']}",
            auto_commit=False, skip_resource_types=PACKAGE_SKIP_TYPES, prune_missing=True,
            package_name=names["pkg"],
        )
        result = await service.apply_config(config, dry_run=True)
        assert not result.success
        assert any(
            f"Can't remove function '{names['ns']}/helper': still used by agent '{names['ns']}/reviewer'" in e
            for e in result.errors
        ), result.errors


# --------------------------------------------------------------- connector operations


GITHUB_CONNECTOR = Path(__file__).resolve().parent / "fixtures" / "github_connector.yaml"
GITHUB_TOKEN = {"GITHUB_TOKEN": "test-token"}


def _github(names: dict, version: str, *, drop: tuple[str, ...] = ()) -> dict:
    """The GitHub connector package (fixtures/github_connector.yaml) under
    this test's names, without the operations in `drop`."""
    doc = yaml.safe_load(GITHUB_CONNECTOR.read_text())
    doc["package"].update(name=f"gh-{names['pkg']}", version=version)
    (connector,) = doc["spec"]["connectors"]
    connector["namespace"] = f"gh{names['ns']}"
    connector["operations"] = [o for o in connector["operations"] if o["name"] not in drop]
    return doc


def _connector_ref(names: dict) -> str:
    return f"gh{names['ns']}/rest-api"


def _with_connector(names: dict, version: str, drop: tuple[str, ...] = ()) -> str:
    """The agent package (a reviewer) shipping the GitHub connector itself,
    without the operations in `drop`."""
    doc = yaml.safe_load(_package(names, version, {"reviewer": {}}))
    connectors = _github(names, version, drop=drop)
    doc["spec"]["variables"] = connectors["spec"]["variables"]
    doc["spec"]["connectors"] = connectors["spec"]["connectors"]
    return yaml.safe_dump(doc, sort_keys=False)


class TestConnectorOperations:
    """An overlay that enables some operations of a connector: a connector
    version without one of them breaks it (the agent would lose that tool),
    as a missing connector would."""

    async def test_an_upgrade_that_drops_an_enabled_operation(self, client, db, admin_user, names):
        def package(version: str, drop: tuple[str, ...] = ()) -> str:
            return _with_connector(names, version, drop)

        await _install(db, admin_user, package("1.0.0"), variables=GITHUB_TOKEN)
        overlay = await _overlay(client, admin_user, names, "reviewer", enabledConnectors={
            "add": [{"connector": _connector_ref(names), "operations": ["get-pull", "list-pull-files"]}],
        })
        assert overlay["status"] == "applied"

        # A version that keeps the connector and another operation is fine…
        preview = await _preview(client, admin_user, package("1.1.0", drop=("get-me",)), variables=GITHUB_TOKEN)
        assert preview["success"], preview["errors"]
        assert [o["status"] for o in preview["overlays"]] == ["applied"]

        # …one without an operation the overlay enables breaks it.
        v2 = package("2.0.0", drop=("get-pull",))
        preview = await _preview(client, admin_user, v2, variables=GITHUB_TOKEN)
        assert not preview["success"]
        (check,) = preview["overlays"]
        assert check["status"] == "broken"
        assert check["status_reason"] == (
            f"the overlay enables operation 'get-pull' of connector '{_connector_ref(names)}', "
            "which it doesn't have"
        )
        with pytest.raises(ValueError, match="breaks 1 overlay"):
            await PackageService(db).install(v2, str(admin_user.id), variables=GITHUB_TOKEN)

        await _install(db, admin_user, v2, variables=GITHUB_TOKEN, suspend_broken_overlays=True)
        assert (await _stored(db, overlay["id"])).status == "suspended"
        assert (await _agent(db, names["ns"])).enabled_connectors == []

    async def test_another_packages_connector_losing_an_operation_reads_as_broken(
        self, client, db, admin_user, names
    ):
        await _install(db, admin_user, _package(names, "1.0.0", {"reviewer": {}}))
        await _install(db, admin_user, yaml.safe_dump(_github(names, "0.1.0")), variables=GITHUB_TOKEN)
        overlay = await _overlay(client, admin_user, names, "reviewer", enabledConnectors={
            "add": [{"connector": _connector_ref(names), "operations": ["get-pull", "list-pull-files", "get-me"]}],
        })
        assert overlay["status"] == "applied"

        await _install(
            db, admin_user, yaml.safe_dump(_github(names, "0.2.0", drop=("get-pull", "get-me"))),
            variables=GITHUB_TOKEN,
        )
        r = await client.get(f"/api/v1/overlays/{overlay['id']}", headers=auth_headers(admin_user))
        assert r.status_code == 200, r.text
        assert (r.json()["status"], r.json()["status_reason"]) == (
            "broken",
            f"the overlay enables operations 'get-pull', 'get-me' of connector '{_connector_ref(names)}', "
            "which it doesn't have",
        )
        # The next check of the agent's package reports it too.
        preview = await _preview(client, admin_user, _package(names, "1.1.0", {"reviewer": {}}))
        assert [o["status"] for o in preview["overlays"]] == ["broken"]

    async def test_a_suspended_overlay_whose_operation_is_still_missing_isnt_resumed(
        self, client, db, admin_user, names
    ):
        await _install(db, admin_user, _with_connector(names, "1.0.0"), variables=GITHUB_TOKEN)
        overlay = await _overlay(client, admin_user, names, "reviewer", enabledConnectors={
            "add": [{"connector": _connector_ref(names), "operations": ["get-pull"]}],
        })
        await _install(
            db, admin_user, _with_connector(names, "2.0.0", drop=("get-pull",)), variables=GITHUB_TOKEN,
            suspend_broken_overlays=True,
        )
        assert (await _stored(db, overlay["id"])).status == "suspended"

        # Written again unchanged: refused, as a missing connector would be,
        # and still suspended (the agent stays the package's).
        r = await client.put(f"/api/v1/overlays/{overlay['id']}", headers=auth_headers(admin_user), json={
            "enabledConnectors": {"add": [{"connector": _connector_ref(names), "operations": ["get-pull"]}]},
        })
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == (
            f"Overlay 'agents:{names['pkg']}:{names['ns']}/reviewer' can't apply: the overlay enables operation 'get-pull' of connector "
            f"'{_connector_ref(names)}', which it doesn't have"
        )
        assert (await _stored(db, overlay["id"])).status == "suspended"
        assert (await _agent(db, names["ns"])).enabled_connectors == []

    async def test_preview_and_install_agree_on_a_dependencys_connector(
        self, db, admin_user, names, fake_repos
    ):
        """The agent's package requires the connector's package, not yet
        installed: the preview checks the overlay against the operations the
        dependency's connector will have, as the install (which writes the
        dependency first) does."""
        dependency = f"gh-{names['pkg']}"
        await fake_repos.add(db, admin_user, f"r{names['ns']}", [
            yaml.safe_dump(_github(names, "0.1.0", drop=("get-pull",))),
        ])
        result = await _apply_overlays(db, admin_user, [{
            "target": {"package": names["pkg"], "key": f"{names['ns']}/reviewer"},
            "enabledConnectors": {"add": [{"connector": _connector_ref(names), "operations": ["get-pull"]}]},
        }])
        assert result.success, result.errors

        def package(version: str, requires: str) -> str:
            doc = yaml.safe_load(_package(names, version, {"reviewer": {}}))
            doc["package"]["requires"] = [{"name": dependency, "version": requires}]
            return yaml.safe_dump(doc, sort_keys=False)

        service = PackageService(db)
        values = {dependency: GITHUB_TOKEN}
        without = package("1.0.0", "==0.1.0")
        preview, _, _, info = await service.preview(without, str(admin_user.id), dependency_variables=values)
        assert not preview.success
        (check,) = info["overlays"]
        assert (check["status"], check["status_reason"]) == (
            "broken",
            f"the overlay enables operation 'get-pull' of connector '{_connector_ref(names)}', "
            "which it doesn't have",
        )
        savepoint = await db.begin_nested()
        with pytest.raises(ValueError, match="breaks 1 overlay"):
            await service.install(without, str(admin_user.id), dependency_variables=values)
        await savepoint.rollback()

        # A version of the dependency that has the operation: both accept it.
        await fake_repos.add(db, admin_user, f"s{names['ns']}", [yaml.safe_dump(_github(names, "0.2.0"))])
        with_it = package("1.0.0", "==0.2.0")
        preview, _, _, info = await service.preview(with_it, str(admin_user.id), dependency_variables=values)
        assert preview.success, preview.errors
        assert [o["status"] for o in info["overlays"]] == ["applied"]
        await service.install(with_it, str(admin_user.id), dependency_variables=values)
        assert (await _stored(db, check["id"])).status == "applied"
        assert (await _agent(db, names["ns"])).enabled_connectors == [
            {"connector": _connector_ref(names), "operations": ["get-pull"]}
        ]


# --------------------------------------------------------------- uninstall, reinstall, detach


class TestUninstallAndReinstall:
    async def test_uninstall_leaves_overlays_dormant_and_a_reinstall_applies_them(self, client, db, admin_user, names):
        source = _package(names, "1.0.0", {"reviewer": {}, "writer": {}})
        await _install(db, admin_user, source)
        applied = await _overlay(client, admin_user, names, "reviewer", model={"set": "m"})

        service = PackageService(db)
        await service.uninstall(names["pkg"], actor_user_id=str(admin_user.id))
        assert [str(o.id) for o in service.dormant_overlays] == [applied["id"]]
        row = await _stored(db, applied["id"])
        assert row.status == "dormant" and "uninstalled" in row.status_reason
        listed = (await client.get("/api/v1/overlays", params={"package": names["pkg"]}, headers=auth_headers(admin_user))).json()
        assert listed[0]["status"] == "dormant"

        preview = await _preview(client, admin_user, source)
        assert [o["status"] for o in preview["overlays"]] == ["applied"]
        await _install(db, admin_user, source)
        assert (await _agent(db, names["ns"])).model == "m"
        assert (await _stored(db, applied["id"])).status == "applied"

    async def test_a_reinstall_that_breaks_a_dormant_overlay_is_refused(self, client, db, admin_user, names):
        await _install(db, admin_user, _package(names, "1.0.0", {"reviewer": {}}))
        await _overlay(client, admin_user, names, "reviewer", model={"set": "m"})
        await PackageService(db).uninstall(names["pkg"], actor_user_id=str(admin_user.id))
        with pytest.raises(ValueError, match="doesn't let model be adapted"):
            await PackageService(db).install(
                _package(names, "1.1.0", {"reviewer": {"adaptable": {"locked": ["model"]}}}), str(admin_user.id),
            )

    async def test_a_suspended_overlay_stays_suspended_across_an_uninstall(self, client, db, admin_user, names):
        await _install(db, admin_user, _package(names, "1.0.0", {"reviewer": {}, "writer": {}}))
        overlay = await _overlay(client, admin_user, names, "reviewer", model={"set": "m"})
        await _install(db, admin_user, _package(names, "2.0.0", {"writer": {}}), suspend_broken_overlays=True)
        await PackageService(db).uninstall(names["pkg"], actor_user_id=str(admin_user.id))
        assert (await _stored(db, overlay["id"])).status == "suspended"

    async def test_a_suspended_overlay_stays_suspended_when_another_package_takes_the_name(
        self, client, db, admin_user, names
    ):
        """Another (multi-instance) package installed under the install name
        meanwhile leaves the suspension alone: reinstalling the first package
        later doesn't apply the overlay unless someone resumes it."""
        v1 = _package(names, "1.0.0", {"reviewer": {}, "writer": {}})
        await _install(db, admin_user, v1)
        overlay = await _overlay(client, admin_user, names, "reviewer", model={"set": "m"})
        await _install(db, admin_user, _package(names, "2.0.0", {"writer": {}}), suspend_broken_overlays=True)
        await PackageService(db).uninstall(names["pkg"], actor_user_id=str(admin_user.id))

        other = yaml.safe_dump({
            "apiVersion": "sinas.co/v1", "kind": "SinasPackage",
            "package": {"name": f"other-{names['pkg']}", "version": "1.0.0", "multiInstance": True},
            "spec": {"functions": [{"namespace": "${{ install.name }}", "name": "lookup", "code": CODE}]},
        }, sort_keys=False)
        result, _service = await _install(db, admin_user, other, instance=names["pkg"])
        stored = await _stored(db, overlay["id"])
        assert stored.status == "suspended", stored.status_reason
        assert stored.status_reason.startswith(f"suspended by installing {names['pkg']} 2.0.0")
        await PackageService(db).uninstall(names["pkg"], actor_user_id=str(admin_user.id))

        await _install(db, admin_user, v1)
        assert (await _stored(db, overlay["id"])).status == "suspended"
        assert (await _agent(db, names["ns"])).model is None

    async def test_a_detached_target_is_dormant_until_adopted_back(self, client, db, admin_user, names):
        await _install(db, admin_user, _package(names, "1.0.0", {"reviewer": {}}))
        await _overlay(client, admin_user, names, "reviewer", model={"set": "m"})
        r = await client.post(f"/api/v1/packages/{names['pkg']}/detach", headers=auth_headers(admin_user),
                              json={"kind": "agents", "key": f"{names['ns']}/reviewer"})
        assert r.status_code == 200, r.text
        v2 = _package(names, "2.0.0", {"reviewer": {}})
        preview = await _preview(client, admin_user, v2)
        assert preview["overlays"][0]["status"] == "dormant"
        assert "detached" in preview["overlays"][0]["status_reason"]

        preview = await _preview(client, admin_user, v2, adoptUnmanaged=True)
        assert preview["overlays"][0]["status"] == "applied"
        await _install(db, admin_user, v2, adopt_unmanaged=True)
        agent = await _agent(db, names["ns"])
        assert agent.managed_by == f"pkg:{names['pkg']}"
        assert (agent.model, agent.system_prompt) == ("m", "reviewer v2.0.0.")
