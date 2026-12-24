"""Package-owned rows are read-only; detaching is an explicit action.

A direct write (REST/console update or delete, a restore from history) to a
row with managed_by "pkg:<install>" used to detach it silently. It is
refused now (409), except a change of operator state only (the kind's
keep_unless_declared fields, e.g. isActive). POST /packages/{install}/detach
makes the row manual on purpose: recorded (cause "detach") and remembered in
`detached_from`. Config-managed rows keep detach-on-edit.
"""

import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import encryption_service
from app.models.agent import Agent
from app.models.component import Component
from app.models.config_revision import ConfigRevision
from app.models.database_connection import DatabaseConnection
from app.models.database_trigger import DatabaseTrigger
from app.models.function import Function
from app.models.schedule import ScheduledJob
from app.models.secret import Secret
from app.models.skill import Skill
from app.models.user import Role, RolePermission, User, UserRole
from app.services.config_apply import ConfigApplyService
from app.services.config_parser import ConfigParser
from app.services.package_service import PackageService
from tests.conftest import auth_headers

PACKAGE_YAML = """
apiVersion: sinas.co/v1
kind: SinasPackage
package:
  name: {pkg}
  version: "{version}"
spec:
  agents:
    - namespace: {ns}
      name: helper
      description: From the package
      systemPrompt: {prompt}
  functions:
    - namespace: {ns}
      name: lookup
      description: From the package
      code: |
        def handler(input, context):
            return {{}}
  skills:
    - namespace: {ns}
      name: howto
      description: From the package
      content: Do it like this.
  secrets:
    - name: {secret}
      value: from-the-package
"""


@pytest.fixture
def names() -> dict[str, str]:
    uid = uuid.uuid4().hex[:8]
    return {"pkg": f"pkg-{uid}", "ns": f"ns{uid}", "secret": f"SECRET_{uid.upper()}"}


async def _install(db: AsyncSession, user: User, names: dict, *, version="1.0.0", prompt="Help.", **kw):
    source = PACKAGE_YAML.format(version=version, prompt=prompt, **names)
    _package, result = await PackageService(db).install(source, str(user.id), **kw)
    assert result.success, result.errors
    return result


async def _row(db: AsyncSession, model, **where):
    query = select(model).execution_options(populate_existing=True)
    for column, value in where.items():
        query = query.where(getattr(model, column) == value)
    return (await db.execute(query)).scalar_one_or_none()


async def _revisions(db: AsyncSession, kind: str, key: str) -> list[ConfigRevision]:
    return list(
        (
            await db.execute(
                select(ConfigRevision)
                .where(ConfigRevision.resource_kind == kind, ConfigRevision.resource_key == key)
                .order_by(ConfigRevision.id)
            )
        ).scalars()
    )


def _refusal(install: str, label: str, key: str) -> str:
    return (
        f"{label} '{key}' belongs to package '{install}'. Adapt it (/api/v1/overlays) or detach "
        f"it from the package (POST /api/v1/packages/{install}/detach) first."
    )


# --------------------------------------------------------------- refused writes


class TestDirectWritesAreRefused:
    async def test_updates_of_each_kind_are_refused(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        pkg, ns, h = names["pkg"], names["ns"], auth_headers(admin_user)
        for path, label, key, body in (
            (f"agents/{ns}/helper", "Agent", f"{ns}/helper", {"description": "ours"}),
            (f"functions/{ns}/lookup", "Function", f"{ns}/lookup", {"description": "ours"}),
            (f"skills/{ns}/howto", "Skill", f"{ns}/howto", {"content": "Ours."}),
        ):
            r = await client.put(f"/api/v1/{path}", json=body, headers=h)
            assert r.status_code == 409, (path, r.text)
            assert r.json()["detail"] == _refusal(pkg, label, key)
        assert (await _row(db, Agent, namespace=ns, name="helper")).description == "From the package"
        for model in (Agent, Function, Skill):
            assert (await _row(db, model, namespace=ns)).managed_by == f"pkg:{pkg}"

    async def test_deletes_are_refused(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        pkg, ns, h = names["pkg"], names["ns"], auth_headers(admin_user)
        for path in (f"agents/{ns}/helper", f"functions/{ns}/lookup", f"skills/{ns}/howto", f"secrets/{names['secret']}"):
            r = await client.delete(f"/api/v1/{path}", headers=h)
            assert r.status_code == 409, (path, r.text)
            assert f"belongs to package '{pkg}'" in r.json()["detail"]
            assert f"POST /api/v1/packages/{pkg}/detach" in r.json()["detail"]
        # The agent delete (a soft delete) points at switching it off instead.
        r = await client.delete(f"/api/v1/agents/{ns}/helper", headers=h)
        assert "Switch it off (isActive: false)" in r.json()["detail"]
        agent = await _row(db, Agent, namespace=ns, name="helper")
        assert agent.is_active and agent.managed_by == f"pkg:{pkg}"
        assert await _row(db, Secret, name=names["secret"]) is not None

    async def test_a_restore_onto_a_package_row_is_refused(self, client, db, admin_user, names):
        await _install(db, admin_user, names, prompt="First.")
        await _install(db, admin_user, names, version="1.1.0", prompt="Second.")
        pkg, ns = names["pkg"], names["ns"]
        first = (await _revisions(db, "agents", f"{ns}/helper"))[0]
        r = await client.post(
            f"/api/v1/config/history/{first.id}/restore", headers=auth_headers(admin_user)
        )
        assert r.status_code == 409, r.text
        assert "Restoring a revision is a direct edit" in r.json()["detail"]
        agent = await _row(db, Agent, namespace=ns, name="helper")
        assert (agent.system_prompt, agent.managed_by) == ("Second.", f"pkg:{pkg}")

    async def test_a_restore_that_recreates_a_deleted_row_is_a_create(self, client, db, admin_user, names):
        """Restoring a deleted row is a create, as before: it comes back manual."""
        await _install(db, admin_user, names)
        await PackageService(db).uninstall(names["pkg"], actor_user_id=str(admin_user.id))
        key = f"{names['ns']}/lookup"
        deleted = (await _revisions(db, "functions", key))[-1]
        assert deleted.action == "delete"
        r = await client.post(f"/api/v1/config/history/{deleted.id}/restore", headers=auth_headers(admin_user))
        assert r.status_code == 200, r.text
        assert (await _row(db, Function, namespace=names["ns"], name="lookup")).managed_by is None


class TestOperatorState:
    async def test_switching_off_and_on_is_allowed_without_detaching(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        pkg, ns, h = names["pkg"], names["ns"], auth_headers(admin_user)
        for path in (f"agents/{ns}/helper", f"functions/{ns}/lookup", f"skills/{ns}/howto"):
            r = await client.put(f"/api/v1/{path}", json={"is_active": False}, headers=h)
            assert r.status_code == 200, (path, r.text)
        for model in (Agent, Function, Skill):
            row = await _row(db, model, namespace=ns)
            assert (row.is_active, row.managed_by) == (False, f"pkg:{pkg}")
        [*_, last] = await _revisions(db, "agents", f"{ns}/helper")
        assert (last.origin, list(last.changes)) == ("api", ["is_active"])

        # A re-apply keeps the operator's choice (not declared by the package).
        await _install(db, admin_user, names, version="1.0.1")
        assert (await _row(db, Agent, namespace=ns, name="helper")).is_active is False

    async def test_function_operator_flags_and_agent_default(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        ns, h = names["ns"], auth_headers(admin_user)
        r = await client.put(f"/api/v1/functions/{ns}/lookup", json={"requires_approval": True}, headers=h)
        assert r.status_code == 200, r.text
        r = await client.put(f"/api/v1/agents/{ns}/helper", json={"is_default": True}, headers=h)
        assert r.status_code == 200, r.text
        assert (await _row(db, Agent, namespace=ns, name="helper")).managed_by == f"pkg:{names['pkg']}"
        # Operator state mixed with a spec field: refused as a whole.
        r = await client.put(
            f"/api/v1/functions/{ns}/lookup", json={"is_active": False, "description": "x"}, headers=h
        )
        assert r.status_code == 409, r.text
        assert (await _row(db, Function, namespace=ns, name="lookup")).is_active is True

    async def test_a_package_secret_value_can_be_set(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        r = await client.put(
            f"/api/v1/secrets/{names['secret']}", json={"value": "the-real-one"}, headers=auth_headers(admin_user)
        )
        assert r.status_code == 200, r.text
        assert (await _row(db, Secret, name=names["secret"])).managed_by == f"pkg:{names['pkg']}"

    async def test_package_jobs_can_be_paused_and_resumed(self, client, db, admin_user, names):
        """Pause/Resume of a package's schedule or database trigger is
        operator state: no 409, no detach, and an upgrade keeps it."""
        conn = DatabaseConnection(
            name=f"warehouse-{names['ns']}", connection_type="postgresql", host="db", port=5432,
            database="dwh", username="reader",
        )
        db.add(conn)
        await db.flush()
        jobs = (
            f"  schedules:\n    - name: {names['ns']}-nightly\n      functionName: {names['ns']}/lookup\n"
            f"      cronExpression: \"0 3 * * *\"\n"
            f"  databaseTriggers:\n    - name: {names['ns']}-orders\n      connectionName: {conn.name}\n"
            f"      tableName: orders\n      functionName: {names['ns']}/lookup\n      pollColumn: updated_at\n"
        )

        async def install(version: str):
            source = PACKAGE_YAML.format(version=version, prompt="Help.", **names) + jobs
            _package, result = await PackageService(db).install(source, str(admin_user.id))
            assert result.success, result.errors

        await install("1.0.0")
        pkg, ns, h = names["pkg"], names["ns"], auth_headers(admin_user)
        for path in (f"schedules/{ns}-nightly", f"database-triggers/{ns}-orders"):
            for active in (False, True, False):
                r = await client.patch(f"/api/v1/{path}", json={"is_active": active}, headers=h)
                assert r.status_code == 200, (path, r.text)
        schedule = await _row(db, ScheduledJob, name=f"{ns}-nightly")
        trigger = await _row(db, DatabaseTrigger, name=f"{ns}-orders")
        assert (schedule.is_active, schedule.managed_by) == (False, f"pkg:{pkg}")
        assert (trigger.is_active, trigger.managed_by) == (False, f"pkg:{pkg}")
        # Anything else is still refused.
        r = await client.patch(
            f"/api/v1/schedules/{ns}-nightly", json={"cron_expression": "0 4 * * *"}, headers=h
        )
        assert r.status_code == 409, r.text

        # An upgrade that doesn't declare isActive leaves them paused.
        await install("1.0.1")
        assert (await _row(db, ScheduledJob, name=f"{ns}-nightly")).is_active is False
        assert (await _row(db, DatabaseTrigger, name=f"{ns}-orders")).is_active is False

    async def test_a_no_op_write_is_not_refused(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        r = await client.put(
            f"/api/v1/agents/{names['ns']}/helper", json={"description": "From the package"},
            headers=auth_headers(admin_user),
        )
        assert r.status_code == 200, r.text


async def test_the_component_list_shows_which_a_package_owns(client, db, admin_user, names):
    """The console turns Delete off from the list: it needs managed_by there."""
    db.add(Component(
        namespace=names["ns"], name="card", user_id=admin_user.id, source_code="export default 1",
        visibility="shared", managed_by=f"pkg:{names['pkg']}",
    ))
    await db.flush()
    r = await client.get(f"/api/v1/components?namespace={names['ns']}", headers=auth_headers(admin_user))
    assert r.status_code == 200, r.text
    [card] = r.json()
    assert (card["managed_by"], card["detached_from"]) == (f"pkg:{names['pkg']}", None)


class TestConfigRows:
    async def test_a_config_managed_row_still_detaches_on_edit(self, client, db, admin_user):
        ns = f"ns{uuid.uuid4().hex[:8]}"
        db.add(Agent(namespace=ns, name="cfg", user_id=admin_user.id, managed_by="config", config_name="c"))
        await db.flush()
        r = await client.put(f"/api/v1/agents/{ns}/cfg", json={"description": "ours"}, headers=auth_headers(admin_user))
        assert r.status_code == 200, r.text
        row = await _row(db, Agent, namespace=ns, name="cfg")
        assert (row.managed_by, row.detached_from) == (None, None)

    async def test_config_apply_skips_a_package_row_and_says_how_to_change_it(self, db, admin_user, names):
        await _install(db, admin_user, names)
        yaml = (
            "apiVersion: sinas.co/v1\nkind: SinasConfig\nmetadata:\n  name: mine\nspec:\n  agents:\n"
            f"    - namespace: {names['ns']}\n      name: helper\n      description: Mine\n"
        )
        config, validation = await ConfigParser.parse_and_validate(yaml, db=db)
        assert validation.is_valid, validation.errors
        service = ConfigApplyService(db, "mine", owner_user_id=str(admin_user.id), auto_commit=False)
        result = await service.apply_config(config)
        assert result.summary.skipped == {"agents": 1}
        assert any("overlay" in w and "detach" in w for w in result.warnings), result.warnings


# --------------------------------------------------------------- detach


async def _user_with(db: AsyncSession, *keys: str) -> User:
    role = Role(name=f"r-{uuid.uuid4().hex[:8]}")
    user = User(email=f"u-{uuid.uuid4().hex[:8]}@example.com")
    db.add_all([role, user])
    await db.flush()
    db.add(UserRole(role_id=role.id, user_id=user.id, active=True))
    for key in keys:
        db.add(RolePermission(role_id=role.id, permission_key=key, permission_value=True))
    await db.flush()
    return user


class TestDetach:
    async def test_needs_the_detach_permission(self, client, db, admin_user, test_user, names):
        await _install(db, admin_user, names)
        body = {"kind": "agents", "key": f"{names['ns']}/helper"}
        url = f"/api/v1/packages/{names['pkg']}/detach"
        r = await client.post(url, json=body, headers=auth_headers(test_user))
        assert r.status_code == 403, r.text
        assert f"sinas.agents/{names['ns']}/helper.detach:all" in r.json()["detail"]
        # Granted on that one agent's namespace: allowed there, nowhere else.
        allowed = await _user_with(db, f"sinas.agents/{names['ns']}/*.detach:all")
        r = await client.post(
            url, json={"kind": "functions", "key": f"{names['ns']}/lookup"}, headers=auth_headers(allowed)
        )
        assert r.status_code == 403, r.text
        r = await client.post(url, json=body, headers=auth_headers(allowed))
        assert r.status_code == 200, r.text
        # Non-namespaced kinds are checked flat.
        r = await client.post(
            url, json={"kind": "secrets", "key": names["secret"]}, headers=auth_headers(allowed)
        )
        assert r.status_code == 403 and "sinas.secrets.detach:all" in r.json()["detail"]

    async def test_detach_makes_the_row_manual_and_records_it(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        pkg, ns, h = names["pkg"], names["ns"], auth_headers(admin_user)
        r = await client.post(
            f"/api/v1/packages/{pkg}/detach", json={"kind": "agents", "key": f"{ns}/helper"}, headers=h
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["kind"], body["key"], body["install_name"], body["package_name"]) == (
            "agents", f"{ns}/helper", pkg, pkg,
        )

        agent = await _row(db, Agent, namespace=ns, name="helper")
        assert (agent.managed_by, agent.config_name, agent.config_checksum) == (None, None, None)
        assert agent.detached_from["install_name"] == pkg
        assert agent.detached_from["package_name"] == pkg
        assert agent.detached_from["detached_by"] == str(admin_user.id)
        assert agent.detached_from["detached_by_email"] == admin_user.email
        assert agent.system_prompt == "Help."  # keeps its values

        [*_, last] = await _revisions(db, "agents", f"{ns}/helper")
        assert (last.id, last.cause, last.origin, last.action) == (body["revision_id"], "detach", "api", "update")
        assert last.changes == {"managed_by": {"from": f"pkg:{pkg}", "to": None}}
        r = await client.get(f"/api/v1/config/history/{last.id}", headers=h)
        assert r.json()["cause"] == "detach"

        # Now it's an ordinary manual row: edits go through, and the API shows it.
        r = await client.put(f"/api/v1/agents/{ns}/helper", json={"description": "ours"}, headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["managed_by"] is None and r.json()["detached_from"]["install_name"] == pkg

        # Uninstalling the package leaves it.
        await PackageService(db).uninstall(pkg, actor_user_id=str(admin_user.id))
        assert await _row(db, Agent, namespace=ns, name="helper") is not None
        assert await _row(db, Function, namespace=ns, name="lookup") is None

    async def test_refusals(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        pkg, ns, h = names["pkg"], names["ns"], auth_headers(admin_user)
        url = f"/api/v1/packages/{pkg}/detach"
        r = await client.post(url, json={"kind": "llmProviders", "key": "x"}, headers=h)
        assert r.status_code == 400, r.text
        r = await client.post(url, json={"kind": "agents", "key": f"{ns}/nope"}, headers=h)
        assert r.status_code == 404, r.text
        r = await client.post(
            "/api/v1/packages/other-pkg/detach", json={"kind": "agents", "key": f"{ns}/helper"}, headers=h
        )
        assert r.status_code == 409 and "doesn't belong to package 'other-pkg'" in r.text
        assert (await client.post(url, json={"kind": "agents", "key": f"{ns}/helper"}, headers=h)).status_code == 200
        r = await client.post(url, json={"kind": "agents", "key": f"{ns}/helper"}, headers=h)
        assert r.status_code == 409 and "already detached" in r.text

    async def test_a_secret_and_a_kind_by_its_config_section_name(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        r = await client.post(
            f"/api/v1/packages/{names['pkg']}/detach", json={"kind": "secrets", "key": names["secret"]},
            headers=auth_headers(admin_user),
        )
        assert r.status_code == 200, r.text
        secret = await _row(db, Secret, name=names["secret"])
        assert (secret.managed_by, secret.detached_from["install_name"]) == (None, names["pkg"])

    async def test_a_detached_secret_is_not_taken_back_without_adopt_unmanaged(
        self, client, db, admin_user, names
    ):
        """A package may fill in a manual secret, but not one detached from
        it on purpose: that takes adoptUnmanaged, as for every other kind."""
        await _install(db, admin_user, names)
        pkg, secret_name, h = names["pkg"], names["secret"], auth_headers(admin_user)
        r = await client.post(
            f"/api/v1/packages/{pkg}/detach", json={"kind": "secrets", "key": secret_name}, headers=h
        )
        assert r.status_code == 200, r.text
        r = await client.put(f"/api/v1/secrets/{secret_name}", json={"value": "ours"}, headers=h)
        assert r.status_code == 200, r.text

        result = await _install(db, admin_user, names, version="2.0.0")
        [change] = [c for c in result.changes if c.resourceType == "secrets"]
        assert (change.action, change.reason) == ("skipped", "edited_by_hand")
        assert any("was detached from this package" in w and secret_name in w for w in result.warnings)
        secret = await _row(db, Secret, name=secret_name)
        assert (secret.managed_by, secret.detached_from["install_name"]) == (None, pkg)
        assert encryption_service.decrypt(secret.encrypted_value) == "ours"

        await _install(db, admin_user, names, version="2.0.0", adopt_unmanaged=True)
        secret = await _row(db, Secret, name=secret_name)
        assert (secret.managed_by, secret.detached_from) == (f"pkg:{pkg}", None)
        assert encryption_service.decrypt(secret.encrypted_value) == "from-the-package"

    async def test_reapply_skips_it_and_adopt_unmanaged_takes_it_back(self, client, db, admin_user, names):
        await _install(db, admin_user, names)
        pkg, ns, h = names["pkg"], names["ns"], auth_headers(admin_user)
        r = await client.post(
            f"/api/v1/packages/{pkg}/detach", json={"kind": "agents", "key": f"{ns}/helper"}, headers=h
        )
        assert r.status_code == 200, r.text

        result = await _install(db, admin_user, names, version="2.0.0", prompt="Improved.")
        [change] = [c for c in result.changes if c.resourceType == "agents"]
        assert (change.action, change.reason) == ("skipped", "edited_by_hand")
        warning = next(w for w in result.warnings if f"{ns}/helper" in w)
        assert f"was detached from this package by {admin_user.email} on " in warning
        assert "adoptUnmanaged" in warning
        agent = await _row(db, Agent, namespace=ns, name="helper")
        assert (agent.system_prompt, agent.managed_by) == ("Help.", None)

        result = await _install(db, admin_user, names, version="2.0.0", prompt="Improved.", adopt_unmanaged=True)
        agent = await _row(db, Agent, namespace=ns, name="helper")
        assert (agent.system_prompt, agent.managed_by, agent.detached_from) == (
            "Improved.", f"pkg:{pkg}", None,
        )

    async def test_package_revisions_carry_their_cause(self, db, admin_user, names):
        await _install(db, admin_user, names)
        [created] = await _revisions(db, "agents", f"{names['ns']}/helper")
        assert created.cause == f"package:{names['pkg']}@1.0.0"


# --------------------------------------------------------------- backfill


async def test_the_migration_backfills_silently_detached_rows(db: AsyncSession, admin_user: User):
    """A row a package wrote that a later manual edit detached (the old
    behaviour) gets detached_from from history; a row a package deleted and
    a restore brought back, or a never-managed row, doesn't."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "d1e2t3a4c5h6_package_rows_detached_from.py"
    spec = importlib.util.spec_from_file_location("detached_from_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    ns = f"ns{uuid.uuid4().hex[:8]}"
    detached, restored, manual, owned = (
        Agent(namespace=ns, name=n, user_id=admin_user.id) for n in ("detached", "restored", "manual", "owned")
    )
    owned.managed_by = "pkg:legacy"
    db.add_all([detached, restored, manual, owned])
    await db.flush()

    def revision(row, action, managed_by, origin, email=None):
        db.add(ConfigRevision(
            resource_kind="agents", resource_key=f"{ns}/{row.name}", resource_id=row.id,
            action=action, origin=origin, managed_by=managed_by, actor_email=email,
            actor_user_id=admin_user.id if email else None,
        ))

    revision(detached, "create", "pkg:legacy", "package")
    revision(detached, "update", None, "api", email="someone@example.com")
    revision(detached, "update", None, "api", email="later@example.com")
    revision(restored, "create", "pkg:legacy", "package")
    revision(restored, "delete", "pkg:legacy", "package")
    revision(restored, "create", None, "api", email="someone@example.com")
    revision(manual, "create", None, "api", email="someone@example.com")
    revision(owned, "create", "pkg:legacy", "package")
    await db.flush()

    await db.execute(text(migration.BACKFILL.format(table="agents")), {"kind": "agents"})
    for row in (detached, restored, manual, owned):
        await db.refresh(row)
    assert detached.detached_from["install_name"] == "legacy"
    assert detached.detached_from["detached_by_email"] == "someone@example.com"
    assert detached.detached_from["backfilled"] is True
    assert detached.detached_from["package_name"] is None  # not installed any more
    assert (restored.detached_from, manual.detached_from, owned.detached_from) == (None, None, None)
