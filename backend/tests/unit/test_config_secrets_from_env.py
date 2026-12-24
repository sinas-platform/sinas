"""`valueFromEnv` on a config secret: the value comes from the backend's
environment, read by the startup apply (CONFIG_FILE + AUTO_APPLY_CONFIG)
only, so a deployment declares identity providers (and the secrets they
need) as code without any value in a file or in git.

Pinned here: it resolves at startup and nowhere else (every request-driven
apply refuses it, dry runs and packages included); an unset or empty
variable is refused by name; Sinas's own settings are never readable; the
value shows up in no apply result, export or history; a reboot with the
same environment changes nothing.
"""

import asyncio
import json
import uuid

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import encryption_service
from app.core.secret_env import ValueFromEnvError, check_env_name, denied_env_names, is_denied
from app.models.config_revision import ConfigRevision
from app.models.identity_provider import IdentityProvider
from app.models.secret import Secret
from app.scheduler.service import apply_startup_config
from app.schemas.config import SinasConfig
from app.services.config_apply.service import ConfigApplyService
from app.services.config_export import ConfigExportService
from app.services.config_parser import ConfigParser
from tests.conftest import auth_headers

# Long and distinctive, so "absent from the output" can't pass by accident.
VALUE = "env-sourced-" + uuid.uuid4().hex
ROTATED = "env-rotated-" + uuid.uuid4().hex


def _uid() -> str:
    return uuid.uuid4().hex[:8]


def _doc(secret: str, env: str, idp: str, role: str) -> dict:
    """The intended use: a Google sign-in whose client secret is a
    valueFromEnv secret. Google sends no groups claim, so roles go by the
    email domain."""
    return {
        "apiVersion": "sinas.co/v1",
        "kind": "SinasConfig",
        "metadata": {"name": f"boot-{secret}"},
        "spec": {
            "roles": [{"name": role}],
            "secrets": [{"name": secret, "valueFromEnv": env, "description": "Google OAuth client secret"}],
            "identityProviders": [
                {
                    "name": idp,
                    "displayName": "Google",
                    "issuer": "https://accounts.google.com",
                    "clientId": "1234-abc.apps.googleusercontent.com",
                    "clientSecret": secret,
                    "allowedDomains": ["example.com"],
                    "autoProvision": True,
                    "roleMappings": [{"emailDomain": "example.com", "roles": [role]}],
                }
            ],
        },
    }


@pytest.fixture
def names():
    uid = _uid().upper()
    return {
        "secret": f"GOOGLE_CLIENT_SECRET_{uid}",
        "env": f"TEST_GOOGLE_CLIENT_SECRET_{uid}",
        "idp": f"google-{uid.lower()}",
        "role": f"role-{uid.lower()}",
    }


@pytest.fixture
def config_file(tmp_path, names):
    path = tmp_path / "sinas-config.yaml"
    path.write_text(yaml.safe_dump(_doc(names["secret"], names["env"], names["idp"], names["role"])))
    return str(path)


async def _secret(db: AsyncSession, name: str) -> Secret:
    return (
        await db.execute(select(Secret).where(Secret.name == name, Secret.visibility == "shared"))
    ).scalar_one()


async def _revisions(db: AsyncSession, name: str) -> list[ConfigRevision]:
    return (
        await db.execute(
            select(ConfigRevision)
            .where(ConfigRevision.resource_kind == "secrets", ConfigRevision.resource_key == name)
            .order_by(ConfigRevision.id)
        )
    ).scalars().all()


def _dump(result) -> str:
    return json.dumps(result.model_dump(mode="json"))


# --------------------------------------------------------------- startup apply


class TestStartupApply:
    async def test_resolves_from_the_environment(self, db, admin_user, monkeypatch, names, config_file):
        monkeypatch.setenv(names["env"], VALUE)
        result = await apply_startup_config(db, config_file)
        assert result.success, result.errors
        assert result.summary.created.get("secrets") == 1
        assert result.summary.created.get("identityProviders") == 1

        row = await _secret(db, names["secret"])
        assert encryption_service.decrypt(row.encrypted_value) == VALUE
        assert row.managed_by == "config"
        idp = (
            await db.execute(select(IdentityProvider).where(IdentityProvider.name == names["idp"]))
        ).scalar_one()
        assert idp.client_secret == names["secret"]

        # Nowhere in what the apply reports, what history keeps, or export.
        assert VALUE not in _dump(result)
        [revision] = await _revisions(db, names["secret"])
        assert VALUE not in json.dumps(revision.spec) + json.dumps(revision.changes)
        assert revision.spec["value"].startswith("<redacted:")
        exported = await ConfigExportService(db, include_secrets=True).export_config()
        assert VALUE not in exported
        assert names["secret"] in exported and "valueFromEnv" not in exported

    async def test_reboot_is_unchanged_and_a_rotated_value_is_an_update(
        self, db, admin_user, monkeypatch, names, config_file
    ):
        monkeypatch.setenv(names["env"], VALUE)
        await apply_startup_config(db, config_file)

        again = await apply_startup_config(db, config_file)
        assert again.summary.unchanged.get("secrets") == 1
        assert again.summary.unchanged.get("identityProviders") == 1
        assert not again.summary.updated
        assert len(await _revisions(db, names["secret"])) == 1

        monkeypatch.setenv(names["env"], ROTATED)
        rotated = await apply_startup_config(db, config_file)
        assert rotated.summary.updated.get("secrets") == 1
        [change] = [c for c in rotated.changes if c.resourceName == names["secret"]]
        assert "value" in change.changes  # shown as a change...
        dumped = _dump(rotated)
        assert VALUE not in dumped and ROTATED not in dumped  # ...by stand-ins only
        assert encryption_service.decrypt((await _secret(db, names["secret"])).encrypted_value) == ROTATED
        revisions = await _revisions(db, names["secret"])
        assert [r.action for r in revisions] == ["create", "update"]
        assert ROTATED not in json.dumps(revisions[-1].spec) + json.dumps(revisions[-1].changes)

    @pytest.mark.parametrize("env_value", [None, ""], ids=["unset", "empty"])
    async def test_unset_or_empty_is_refused_by_name(
        self, db, admin_user, monkeypatch, names, env_value
    ):
        if env_value is None:
            monkeypatch.delenv(names["env"], raising=False)
        else:
            monkeypatch.setenv(names["env"], env_value)
        config = SinasConfig.model_validate(_doc(names["secret"], names["env"], names["idp"], names["role"]))
        result = await ConfigApplyService(
            db, "boot", owner_user_id=str(admin_user.id), auto_commit=False, allow_value_from_env=True
        ).apply_config(config)
        assert not result.success
        [error] = [e for e in result.errors if names["secret"] in e]
        assert names["env"] in error
        assert ("is not set" if env_value is None else "is empty") in error

    async def test_unset_fails_the_boot(self, db, admin_user, monkeypatch, names, config_file):
        monkeypatch.delenv(names["env"], raising=False)
        with pytest.raises(RuntimeError, match="Config application failed"):
            await apply_startup_config(db, config_file)


class TestAllInOneStartup:
    """In the all-in-one profile the startup apply runs in the API's
    startup, awaited before any embedded service starts, so a failure stops
    the process instead of being logged by the task supervisor while the API
    serves without its config."""

    @pytest.fixture
    def startup(self, db, monkeypatch, config_file):
        from contextlib import asynccontextmanager

        from app.core import allinone
        from app.scheduler import service as scheduler_service

        monkeypatch.setattr(scheduler_service.settings, "config_file", config_file)
        monkeypatch.setattr(scheduler_service.settings, "auto_apply_config", True)

        @asynccontextmanager
        async def session():
            yield db

        monkeypatch.setattr(scheduler_service, "AsyncSessionLocal", session)

        # Embedded services replaced by stand-ins that record how they ran.
        calls: list[tuple[str, dict]] = []

        async def scheduler_run(stop_event, **kwargs):
            calls.append(("scheduler", kwargs))

        async def cdc_run(stop_event):
            calls.append(("cdc", {}))

        class _Worker:
            async def async_run(self):
                pass

            async def close(self):
                pass

        async def builtin_database():
            calls.append(("builtin_database", {}))

        monkeypatch.setattr(scheduler_service, "run", scheduler_run)
        monkeypatch.setattr(scheduler_service, "_initialize_builtin_database", builtin_database)
        monkeypatch.setattr("app.cdc.service.run", cdc_run)
        monkeypatch.setattr(allinone, "create_worker", lambda *a, **k: _Worker())
        return allinone.AllInOneRuntime(), calls

    async def test_a_failed_apply_stops_the_startup(self, admin_user, monkeypatch, names, startup):
        runtime, calls = startup
        monkeypatch.delenv(names["env"], raising=False)
        with pytest.raises(RuntimeError, match="Config application failed"):
            await runtime.start()
        assert runtime._tasks == [] and runtime._workers == []
        assert calls == [("builtin_database", {})]

    async def test_applied_once_before_the_scheduler_starts(
        self, db, admin_user, monkeypatch, names, startup
    ):
        runtime, calls = startup
        monkeypatch.setenv(names["env"], VALUE)
        await runtime.start()
        try:
            row = await _secret(db, names["secret"])
            assert encryption_service.decrypt(row.encrypted_value) == VALUE
            await asyncio.gather(*runtime._tasks)
            assert ("scheduler", {"prepared": True}) in calls
            # The built-in connection exists before the apply that may
            # reference it, and is created once.
            assert calls[0] == ("builtin_database", {})
            assert calls.count(("builtin_database", {})) == 1
        finally:
            await runtime.stop()


class TestStartupOrder:
    async def test_the_builtin_database_exists_before_the_apply(self, monkeypatch):
        """A config may use the built-in connection; on a fresh install it
        exists only after _initialize_builtin_database, in every profile."""
        from app.scheduler import service as scheduler_service

        order: list[str] = []

        async def builtin_database():
            order.append("builtin_database")

        async def apply():
            order.append("apply")

        monkeypatch.setattr(scheduler_service, "_initialize_builtin_database", builtin_database)
        monkeypatch.setattr(scheduler_service, "apply_configured_startup_config", apply)
        await scheduler_service.prepare_startup()
        assert order == ["builtin_database", "apply"]


# --------------------------------------------------------------- every other channel


class TestRequestDrivenAppliesRefuse:
    @pytest.mark.parametrize("flags", [{}, {"dryRun": True}, {"force": True}], ids=["apply", "dry-run", "force"])
    async def test_api_apply(self, client, db, admin_user, monkeypatch, names, flags):
        monkeypatch.setenv(names["env"], VALUE)
        doc = yaml.safe_dump(_doc(names["secret"], names["env"], names["idp"], names["role"]))
        r = await client.post(
            "/api/v1/config/apply", json={"config": doc, **flags}, headers=auth_headers(admin_user)
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["success"] is False
        assert any("valueFromEnv" in e and "startup" in e for e in body["errors"]), body["errors"]
        assert VALUE not in r.text
        assert not (
            await db.execute(select(Secret).where(Secret.name == names["secret"]))
        ).scalar_one_or_none()

    async def test_api_validate(self, client, admin_user, names):
        doc = yaml.safe_dump(_doc(names["secret"], names["env"], names["idp"], names["role"]))
        r = await client.post("/api/v1/config/validate", json={"config": doc}, headers=auth_headers(admin_user))
        assert r.status_code == 200, r.text
        assert r.json()["valid"] is False
        assert any("valueFromEnv" in e["message"] for e in r.json()["errors"])

    async def test_parser_refuses_unless_the_startup_flag_is_set(self, db, names):
        doc = yaml.safe_dump(_doc(names["secret"], names["env"], names["idp"], names["role"]))
        config, validation = await ConfigParser.parse_and_validate(doc, db=db, strict=False)
        assert config is None and not validation.is_valid
        assert validation.errors[0].path == "spec.secrets[0].valueFromEnv"
        config, validation = await ConfigParser.parse_and_validate(
            doc, db=db, strict=False, allow_value_from_env=True
        )
        assert config is not None and validation.is_valid, [str(e) for e in validation.errors]

    async def test_apply_service_refuses_without_the_flag(self, db, admin_user, monkeypatch, names):
        """Defence in depth: a caller that built a config without the parser
        (or passed it on) still can't read the environment."""
        monkeypatch.setenv(names["env"], VALUE)
        config = SinasConfig.model_validate(_doc(names["secret"], names["env"], names["idp"], names["role"]))
        for dry_run in (True, False):
            result = await ConfigApplyService(
                db, "api", owner_user_id=str(admin_user.id), auto_commit=False
            ).apply_config(config, dry_run=dry_run)
            assert not result.success
            assert any("startup apply" in e for e in result.errors), result.errors
            assert VALUE not in _dump(result)

    async def test_package_install_refuses(self, db, admin_user, monkeypatch, names):
        from app.services.package_service import PackageService

        monkeypatch.setenv(names["env"], VALUE)
        pkg = {
            "apiVersion": "sinas.co/v1",
            "kind": "SinasPackage",
            "package": {"name": f"pkg-{_uid()}", "version": "1.0.0"},
            "spec": {"secrets": [{"name": names["secret"], "valueFromEnv": names["env"]}]},
        }
        with pytest.raises(Exception) as excinfo:
            await PackageService(db).install(yaml.safe_dump(pkg), str(admin_user.id))
        assert "valueFromEnv" in str(getattr(excinfo.value, "detail", excinfo.value))
        assert not (
            await db.execute(select(Secret).where(Secret.name == names["secret"]))
        ).scalar_one_or_none()


# --------------------------------------------------------------- the rules of the field


class TestField:
    def test_mutually_exclusive_with_value(self, names):
        doc = _doc(names["secret"], names["env"], names["idp"], names["role"])
        doc["spec"]["secrets"][0]["value"] = VALUE
        with pytest.raises(ValidationError, match="either value or valueFromEnv"):
            SinasConfig.model_validate(doc)

    async def test_mutual_exclusion_error_names_no_value(self, db, names):
        doc = _doc(names["secret"], names["env"], names["idp"], names["role"])
        doc["spec"]["secrets"][0]["value"] = VALUE
        config, validation = await ConfigParser.parse_and_validate(
            yaml.safe_dump(doc), db=db, strict=False, allow_value_from_env=True
        )
        assert config is None
        messages = " ".join(str(e) for e in validation.errors)
        assert "either value or valueFromEnv" in messages and VALUE not in messages

    def test_every_settings_field_is_denied(self):
        from app.core.config import Settings

        assert Settings.model_fields  # the deny set derives from them
        for field in Settings.model_fields:
            assert is_denied(field.upper()) and is_denied(field), field
            with pytest.raises(ValueFromEnvError):
                check_env_name(field.upper())

    @pytest.mark.parametrize(
        "env",
        [
            "DATABASE_URL", "DATABASE_PASSWORD", "SECRET_KEY", "ENCRYPTION_KEY", "PLATFORM_API_KEY",
            "SUPERADMIN_PASSWORD", "REDIS_URL", "JWT_PRIVATE_KEY", "SMTP_PASSWORD", "POSTGRES_PASSWORD",
            "secret_key", "OTEL_EXPORTER_LANGFUSE_HEADERS", "SINAS_ANYTHING",
        ],
    )
    def test_sinas_settings_are_refused_even_at_startup(self, env, names):
        assert env.upper() in denied_env_names() or is_denied(env)
        doc = _doc(names["secret"], env, names["idp"], names["role"])
        with pytest.raises(ValidationError, match="Sinas's own settings"):
            SinasConfig.model_validate(doc)

    @pytest.mark.parametrize("env", ["1ABC", "WITH-DASH", "has space", ""])
    def test_not_a_variable_name(self, env, names):
        with pytest.raises(ValidationError, match="not an environment variable name"):
            SinasConfig.model_validate(_doc(names["secret"], env, names["idp"], names["role"]))

    def test_an_ordinary_name_is_allowed(self):
        check_env_name("GOOGLE_CLIENT_SECRET")
        assert not is_denied("GOOGLE_CLIENT_SECRET")
