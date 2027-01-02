"""`apiKeyFromEnv` on a config LLM provider: its key comes from the backend's
environment, read by the startup apply (CONFIG_FILE + AUTO_APPLY_CONFIG)
only, with the rules of a secret's `valueFromEnv` (app/core/secret_env.py).
With it, and identity providers naming a `valueFromEnv` secret, a whole
deployment (providers, sign-in, roles, users) is one file with no secret in
it.

Pinned here: it resolves at startup and nowhere else; an unset or empty
variable is refused by name; Sinas's own settings are never readable; the
key shows up in no apply result, export or history; a reboot with the same
environment is "unchanged" and a rotated key is an update that re-encrypts
the stored key; a provider made by hand under the same name is adopted.
"""

import json
import uuid

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import encryption_service
from app.models.config_revision import ConfigRevision
from app.models.identity_provider import IdentityProvider
from app.models.llm_provider import LLMProvider
from app.models.secret import Secret
from app.models.user import Role, User, UserRole
from app.scheduler.service import apply_startup_config
from app.schemas.config import SinasConfig
from app.services.config_apply.service import ConfigApplyService
from app.services.config_export import ConfigExportService
from app.services.config_parser import ConfigParser
from tests.conftest import auth_headers

# Long and distinctive, so "absent from the output" can't pass by accident.
KEY = "sk-env-" + uuid.uuid4().hex
ROTATED = "sk-rotated-" + uuid.uuid4().hex


def _doc(provider: str, env: str, **extra) -> dict:
    return {
        "apiVersion": "sinas.co/v1",
        "kind": "SinasConfig",
        "metadata": {"name": f"boot-{provider}"},
        "spec": {
            "llmProviders": [
                {
                    "name": provider,
                    "type": "openai",
                    "apiKeyFromEnv": env,
                    "models": ["gpt-4o", "gpt-4o-mini"],
                    "defaultModel": "gpt-4o",
                    **extra,
                }
            ],
        },
    }


@pytest.fixture
def names():
    uid = uuid.uuid4().hex[:8]
    return {"provider": f"openai-{uid}", "env": f"TEST_OPENAI_API_KEY_{uid.upper()}"}


@pytest.fixture
def write_config(tmp_path):
    def write(doc: dict) -> str:
        path = tmp_path / "sinas-config.yaml"
        path.write_text(yaml.safe_dump(doc))
        return str(path)

    return write


async def _provider(db: AsyncSession, name: str) -> LLMProvider:
    row = (await db.execute(select(LLMProvider).where(LLMProvider.name == name))).scalar_one()
    await db.refresh(row)
    return row


async def _revisions(db: AsyncSession, name: str) -> list[ConfigRevision]:
    return list(
        (
            await db.execute(
                select(ConfigRevision)
                .where(ConfigRevision.resource_kind == "llmProviders", ConfigRevision.resource_key == name)
                .order_by(ConfigRevision.id)
            )
        ).scalars()
    )


def _dump(result) -> str:
    return json.dumps(result.model_dump(mode="json"))


# --------------------------------------------------------------- startup apply


class TestStartupApply:
    async def test_resolves_from_the_environment(self, db, admin_user, monkeypatch, names, write_config):
        monkeypatch.setenv(names["env"], KEY)
        result = await apply_startup_config(db, write_config(_doc(names["provider"], names["env"])))
        assert result.success, result.errors
        assert result.summary.created.get("llmProviders") == 1

        row = await _provider(db, names["provider"])
        assert row.api_key != KEY  # stored encrypted
        assert encryption_service.decrypt(row.api_key) == KEY
        assert row.managed_by == "config"
        assert (row.provider_type, row.default_model) == ("openai", "gpt-4o")

        assert KEY not in _dump(result)
        [revision] = await _revisions(db, names["provider"])
        assert KEY not in json.dumps(revision.spec) + json.dumps(revision.changes)
        assert revision.spec["api_key"].startswith("<redacted:")
        assert KEY not in (row.config_checksum or "")
        exported = await ConfigExportService(db).export_config()
        assert names["provider"] in exported
        assert KEY not in exported and "apiKeyFromEnv" not in exported

    async def test_reboot_is_unchanged_and_a_rotated_key_is_an_update(
        self, db, admin_user, monkeypatch, names, write_config
    ):
        path = write_config(_doc(names["provider"], names["env"]))
        monkeypatch.setenv(names["env"], KEY)
        await apply_startup_config(db, path)

        again = await apply_startup_config(db, path)
        assert again.summary.unchanged.get("llmProviders") == 1
        assert not again.summary.updated
        assert len(await _revisions(db, names["provider"])) == 1

        # Only the key changes: still detected (history stand-ins are keyed
        # per value), and the stored key is re-encrypted.
        monkeypatch.setenv(names["env"], ROTATED)
        rotated = await apply_startup_config(db, path)
        assert rotated.summary.updated.get("llmProviders") == 1
        [change] = [c for c in rotated.changes if c.resourceName == names["provider"]]
        assert list(change.changes) == ["api_key"]
        dumped = _dump(rotated)
        assert KEY not in dumped and ROTATED not in dumped
        assert encryption_service.decrypt((await _provider(db, names["provider"])).api_key) == ROTATED
        revisions = await _revisions(db, names["provider"])
        assert [r.action for r in revisions] == ["create", "update"]
        recorded = json.dumps([r.spec for r in revisions]) + json.dumps([r.changes for r in revisions])
        assert KEY not in recorded and ROTATED not in recorded

        settled = await apply_startup_config(db, path)
        assert settled.summary.unchanged.get("llmProviders") == 1 and not settled.summary.updated

    @pytest.mark.parametrize("env_value", [None, ""], ids=["unset", "empty"])
    async def test_unset_or_empty_is_refused_by_name(self, db, admin_user, monkeypatch, names, env_value):
        if env_value is None:
            monkeypatch.delenv(names["env"], raising=False)
        else:
            monkeypatch.setenv(names["env"], env_value)
        config = SinasConfig.model_validate(_doc(names["provider"], names["env"]))
        result = await ConfigApplyService(
            db, "boot", owner_user_id=str(admin_user.id), auto_commit=False, allow_value_from_env=True
        ).apply_config(config)
        assert not result.success
        [error] = [e for e in result.errors if names["provider"] in e]
        assert names["env"] in error and "apiKeyFromEnv" in error
        assert ("is not set" if env_value is None else "is empty") in error

    async def test_unset_fails_the_boot(self, db, admin_user, monkeypatch, names, write_config):
        monkeypatch.delenv(names["env"], raising=False)
        with pytest.raises(RuntimeError, match="Config application failed"):
            await apply_startup_config(db, write_config(_doc(names["provider"], names["env"])))

    async def test_a_provider_made_by_hand_is_adopted(
        self, client, db, admin_user, monkeypatch, names, write_config
    ):
        """The console made it first (managed_by NULL, its own key): the boot
        apply takes it over, key and all, and owns it from then on."""
        body = {"name": names["provider"], "provider_type": "openai", "api_key": "sk-by-hand"}
        r = await client.post("/api/v1/llm-providers", json=body, headers=auth_headers(admin_user))
        assert r.status_code == 201, r.text
        assert (await _provider(db, names["provider"])).managed_by is None

        monkeypatch.setenv(names["env"], KEY)
        result = await apply_startup_config(db, write_config(_doc(names["provider"], names["env"])))
        assert result.success, result.errors
        assert result.summary.updated.get("llmProviders") == 1, result.summary
        assert not result.summary.skipped
        row = await _provider(db, names["provider"])
        assert row.managed_by == "config" and row.config_name == f"boot-{names['provider']}"
        assert encryption_service.decrypt(row.api_key) == KEY
        assert row.default_model == "gpt-4o"


# --------------------------------------------------------------- every other channel


class TestRequestDrivenAppliesRefuse:
    @pytest.mark.parametrize("flags", [{}, {"dryRun": True}, {"force": True}], ids=["apply", "dry-run", "force"])
    async def test_api_apply(self, client, db, admin_user, monkeypatch, names, flags):
        monkeypatch.setenv(names["env"], KEY)
        doc = yaml.safe_dump(_doc(names["provider"], names["env"]))
        r = await client.post(
            "/api/v1/config/apply", json={"config": doc, **flags}, headers=auth_headers(admin_user)
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["success"] is False
        assert any("apiKeyFromEnv" in e and "startup" in e for e in body["errors"]), body["errors"]
        assert KEY not in r.text
        assert not (
            await db.execute(select(LLMProvider).where(LLMProvider.name == names["provider"]))
        ).scalar_one_or_none()

    async def test_api_validate(self, client, admin_user, names):
        doc = yaml.safe_dump(_doc(names["provider"], names["env"]))
        r = await client.post("/api/v1/config/validate", json={"config": doc}, headers=auth_headers(admin_user))
        assert r.status_code == 200, r.text
        assert r.json()["valid"] is False
        assert any("apiKeyFromEnv" in e["message"] for e in r.json()["errors"])

    async def test_parser_refuses_unless_the_startup_flag_is_set(self, db, names):
        doc = yaml.safe_dump(_doc(names["provider"], names["env"]))
        config, validation = await ConfigParser.parse_and_validate(doc, db=db, strict=False)
        assert config is None and not validation.is_valid
        assert validation.errors[0].path == "spec.llmProviders[0].apiKeyFromEnv"
        config, validation = await ConfigParser.parse_and_validate(
            doc, db=db, strict=False, allow_value_from_env=True
        )
        assert config is not None and validation.is_valid, [str(e) for e in validation.errors]

    async def test_apply_service_refuses_without_the_flag(self, db, admin_user, monkeypatch, names):
        """Defence in depth: a config built without the parser still can't
        read the environment."""
        monkeypatch.setenv(names["env"], KEY)
        config = SinasConfig.model_validate(_doc(names["provider"], names["env"]))
        for dry_run in (True, False):
            result = await ConfigApplyService(
                db, "api", owner_user_id=str(admin_user.id), auto_commit=False
            ).apply_config(config, dry_run=dry_run)
            assert not result.success
            assert any("startup apply" in e for e in result.errors), result.errors
            assert KEY not in _dump(result)


# --------------------------------------------------------------- the rules of the field


class TestField:
    def test_mutually_exclusive_with_api_key(self, names):
        with pytest.raises(ValidationError, match="either apiKey or apiKeyFromEnv") as excinfo:
            SinasConfig.model_validate(_doc(names["provider"], names["env"], apiKey=KEY))
        assert KEY not in str(excinfo.value.errors(include_input=False))

    def test_a_blank_api_key_beside_it_is_no_key(self, names):
        """apiKey: "" means "keep the stored key" (no key given), so it isn't
        a second source."""
        config = SinasConfig.model_validate(_doc(names["provider"], names["env"], apiKey=""))
        assert config.spec.llmProviders[0].apiKey is None

    @pytest.mark.parametrize(
        "env", ["DATABASE_URL", "SECRET_KEY", "ENCRYPTION_KEY", "PLATFORM_API_KEY", "SINAS_ANYTHING", "secret_key"]
    )
    def test_sinas_settings_are_refused_even_at_startup(self, env, names):
        with pytest.raises(ValidationError, match="Sinas's own settings"):
            SinasConfig.model_validate(_doc(names["provider"], env))

    @pytest.mark.parametrize("env", ["1ABC", "WITH-DASH", "has space", ""])
    def test_not_a_variable_name(self, env, names):
        with pytest.raises(ValidationError, match="apiKeyFromEnv .* is not an environment variable name"):
            SinasConfig.model_validate(_doc(names["provider"], env))


# --------------------------------------------------------------- one file, no secret in it


class TestOneFileDeployment:
    """The shape of the example in docs-mint/admin/config-manager.mdx: an
    LLM provider with its key from the environment, an OIDC sign-in whose
    client secret comes from the environment, a role, and a user (here
    holding the declared role: the test database has no seeded Admins)."""

    async def test_applies_at_startup_and_reboots_unchanged(self, db, admin_user, monkeypatch, write_config):
        uid = uuid.uuid4().hex[:8]
        provider, idp, role, secret = f"openai-{uid}", f"sso-{uid}", f"Analysts-{uid}", f"SSO_SECRET_{uid}"
        email = f"ops-{uid}@example.com"
        key_env, sso_env = f"TEST_OPENAI_KEY_{uid}", f"TEST_SSO_SECRET_{uid}"
        doc = yaml.safe_load(
            f"""
apiVersion: sinas.co/v1
kind: SinasConfig
metadata:
  name: platform-{uid}
spec:
  llmProviders:
    - name: {provider}
      type: openai
      apiKeyFromEnv: {key_env}
      models: [gpt-4o, gpt-4o-mini]
      defaultModel: gpt-4o
      isDefault: true
  secrets:
    - name: {secret}
      valueFromEnv: {sso_env}
      description: OIDC client secret
  roles:
    - name: {role}
      description: Chat with every agent
      permissions:
        - key: sinas.agents/*/*.read:all
          value: true
        - key: sinas.agents/*/*.chat:all
          value: true
  identityProviders:
    - name: {idp}
      displayName: Company SSO
      issuer: https://login.example.com
      clientId: sinas
      clientSecret: {secret}
      groupsClaim: groups
      allowedDomains: [example.com]
      autoProvision: true
      roleMappings:
        - group: sinas-analysts
          roles: [{role}]
  users:
    - email: {email}
      roles: [{role}]
"""
        )
        path = write_config(doc)
        sso_value = "oidc-" + uuid.uuid4().hex
        monkeypatch.setenv(key_env, KEY)
        monkeypatch.setenv(sso_env, sso_value)

        result = await apply_startup_config(db, path)
        assert result.success, result.errors
        for kind in ("llmProviders", "secrets", "roles", "identityProviders", "users"):
            assert result.summary.created.get(kind) == 1, (kind, result.summary)
        dumped = _dump(result)
        assert KEY not in dumped and sso_value not in dumped

        assert encryption_service.decrypt((await _provider(db, provider)).api_key) == KEY
        stored = (await db.execute(select(Secret).where(Secret.name == secret))).scalar_one()
        assert encryption_service.decrypt(stored.encrypted_value) == sso_value
        assert (
            await db.execute(select(IdentityProvider).where(IdentityProvider.name == idp))
        ).scalar_one().client_secret == secret
        user = (await db.execute(select(User).where(User.email == email))).scalar_one()
        roles = (
            await db.execute(
                select(Role.name).join(UserRole, UserRole.role_id == Role.id).where(UserRole.user_id == user.id)
            )
        ).scalars().all()
        assert roles == [role]

        again = await apply_startup_config(db, path)
        assert again.success and not again.summary.created and not again.summary.updated, again.summary
