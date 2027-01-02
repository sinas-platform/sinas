"""LLM providers: one applier for config and the REST API.

Config apply kept its own copy of the write: it never adopted (or stamped) a
provider made in the console, let two config files overwrite each other's,
switched deleted providers back on and unset a default chosen in the
console. Export dropped the default model, the default flag and extra
config. Nothing was in the change history, and a key must never be.
"""

import json
import uuid

import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import encryption_service
from app.models.config_revision import ConfigRevision
from app.models.llm_provider import LLMProvider
from app.schemas.config import SinasConfig
from app.schemas.spec.llm_provider import LLMProviderSpec
from app.services.config_apply.service import ConfigApplyService
from app.services.config_export import ConfigExportService
from tests.conftest import auth_headers


def _name() -> str:
    return f"prov-{uuid.uuid4().hex[:8]}"


def _yaml(name: str, **extra) -> dict:
    return {
        "name": name, "type": "openai", "endpoint": "https://llm.example/v1",
        "models": ["m-large", "m-small"], "defaultModel": "m-large", **extra,
    }


async def _apply(db, owner, config_name="cfg", dry_run=False, **spec):
    config = SinasConfig.model_validate({
        "apiVersion": "sinas.co/v1", "kind": "SinasConfig", "metadata": {"name": config_name},
        "spec": spec,
    })
    svc = ConfigApplyService(
        db, config_name, owner_user_id=str(owner.id), managed_by="config", auto_commit=False
    )
    return await svc.apply_config(config, dry_run=dry_run)


async def _row(db: AsyncSession, name: str) -> LLMProvider | None:
    row = (await db.execute(select(LLMProvider).where(LLMProvider.name == name))).scalar_one_or_none()
    if row is not None:
        await db.refresh(row)
    return row


async def _revisions(db: AsyncSession, name: str) -> list[ConfigRevision]:
    return list((await db.execute(
        select(ConfigRevision)
        .where(ConfigRevision.resource_kind == "llmProviders", ConfigRevision.resource_key == name)
        .order_by(ConfigRevision.id)
    )).scalars())


class TestSpec:
    def test_config_and_rest_shapes_are_one_spec(self):
        config = LLMProviderSpec.model_validate({**_yaml("p"), "config": {"api_version": "1"}})
        rest = LLMProviderSpec.model_validate({
            "name": "p", "provider_type": "openai", "api_endpoint": "https://llm.example/v1",
            "default_model": "m-large", "config": {"models": ["m-large", "m-small"], "api_version": "1"},
        })
        assert config == rest


class TestConfigApply:
    async def test_key_kept_when_left_out_and_never_in_history(self, db: AsyncSession, admin_user):
        name = _name()
        assert (await _apply(db, admin_user, llmProviders=[_yaml(name, apiKey="sk-first-123")])).success
        again = await _apply(db, admin_user, llmProviders=[_yaml(name)])
        assert again.success and not again.summary.updated, again.summary
        assert encryption_service.decrypt((await _row(db, name)).api_key) == "sk-first-123"
        assert (await _apply(db, admin_user, llmProviders=[_yaml(name, apiKey="sk-second-456")])).success
        row = await _row(db, name)
        assert encryption_service.decrypt(row.api_key) == "sk-second-456"
        revisions = await _revisions(db, name)
        assert [r.action for r in revisions] == ["create", "update"]
        recorded = json.dumps([r.spec for r in revisions]) + json.dumps([r.changes for r in revisions])
        assert "sk-" not in recorded and "sk-" not in (row.config_checksum or "")

    async def test_a_deleted_provider_stays_off_and_the_console_default_stays(self, client, db: AsyncSession, admin_user):
        a, b = _name(), _name()
        assert (await _apply(db, admin_user, llmProviders=[_yaml(a), _yaml(b, isDefault=True)])).success
        row_a = await _row(db, a)
        h = auth_headers(admin_user)
        assert (await client.patch(f"/api/v1/llm-providers/{row_a.id}", json={"is_default": True}, headers=h)).status_code == 200
        assert (await client.delete(f"/api/v1/llm-providers/{row_a.id}", headers=h)).status_code == 204
        # The console edit detached it; config adopts it back without
        # undoing the operator's state.
        assert (await _apply(db, admin_user, llmProviders=[_yaml(a, endpoint="https://other"), _yaml(b)])).success
        row_a, row_b = await _row(db, a), await _row(db, b)
        assert (row_a.api_endpoint, row_a.is_active, row_a.is_default, row_b.is_default) == (
            "https://other", False, True, False,
        )

    async def test_a_provider_made_by_hand_is_adopted(self, client, db: AsyncSession, admin_user):
        """Made in the console first (managed_by NULL): a config declaring the
        same name takes it over instead of skipping it, its key included."""
        name, h = _name(), auth_headers(admin_user)
        body = {"name": name, "provider_type": "openai", "api_key": "sk-by-hand-1"}
        assert (await client.post("/api/v1/llm-providers", json=body, headers=h)).status_code == 201
        assert (await _row(db, name)).managed_by is None
        result = await _apply(db, admin_user, llmProviders=[_yaml(name, apiKey="sk-config-2")])
        assert result.success and result.summary.updated.get("llmProviders") == 1, result.summary
        assert not result.summary.skipped and not result.warnings, result.warnings
        row = await _row(db, name)
        assert (row.managed_by, row.config_name, row.default_model) == ("config", "cfg", "m-large")
        assert encryption_service.decrypt(row.api_key) == "sk-config-2"
        again = await _apply(db, admin_user, llmProviders=[_yaml(name, apiKey="sk-config-2")])
        assert again.summary.unchanged.get("llmProviders") == 1, again.summary

    async def test_an_agent_on_a_provider_from_the_same_config(self, db: AsyncSession, admin_user):
        name = _name()
        agent = {"namespace": "bots", "name": f"a{uuid.uuid4().hex[:6]}", "llmProviderName": name}
        for dry_run in (True, False):
            result = await _apply(db, admin_user, dry_run=dry_run, llmProviders=[_yaml(name)], agents=[agent])
            assert result.success, result.errors

    async def test_another_config_files_provider_is_left_alone(self, db: AsyncSession, admin_user):
        name = _name()
        assert (await _apply(db, admin_user, config_name="a", llmProviders=[_yaml(name)])).success
        result = await _apply(db, admin_user, config_name="b", llmProviders=[_yaml(name, endpoint="https://b")])
        assert result.success and any("config 'a'" in w for w in result.warnings)
        assert (await _row(db, name)).api_endpoint == "https://llm.example/v1"

    async def test_export_round_trips_and_keeps_the_key_out(self, db: AsyncSession, admin_user):
        name = _name()
        spec = _yaml(name, apiKey="sk-export-789", isDefault=True, config={"api_version": "2024"})
        assert (await _apply(db, admin_user, llmProviders=[spec])).success
        doc = yaml.safe_load(await ConfigExportService(db).export_config())["spec"]
        exported = next(p for p in doc["llmProviders"] if p["name"] == name)
        assert "apiKey" not in exported
        assert (exported["defaultModel"], exported["isDefault"], exported["config"]) == ("m-large", True, {"api_version": "2024"})
        again = await _apply(db, admin_user, llmProviders=[exported])
        assert again.success and not again.summary.updated, (again.errors, again.summary)
        with_key = yaml.safe_load(await ConfigExportService(db, include_secrets=True).export_config())["spec"]
        assert next(p for p in with_key["llmProviders"] if p["name"] == name)["apiKey"] == "sk-export-789"


class TestRest:
    async def test_crud_is_recorded_and_restorable(self, client, db: AsyncSession, admin_user):
        name, h = _name(), auth_headers(admin_user)
        body = {"name": name, "provider_type": "openai", "api_key": "sk-rest-1", "config": {"models": ["m"]}}
        r = await client.post("/api/v1/llm-providers", json=body, headers=h)
        assert r.status_code == 201, r.text
        assert "api_key" not in r.json()
        r = await client.post("/api/v1/llm-providers", json=body, headers=h)
        assert r.status_code == 400 and "already exists" in r.text
        provider_id = r_id = (await _row(db, name)).id
        r = await client.patch(f"/api/v1/llm-providers/{r_id}", json={"default_model": "m"}, headers=h)
        assert r.status_code == 200 and r.json()["default_model"] == "m"
        assert encryption_service.decrypt((await _row(db, name)).api_key) == "sk-rest-1"  # kept
        assert (await client.delete(f"/api/v1/llm-providers/{provider_id}", headers=h)).status_code == 204
        assert (await _row(db, name)).is_active is False
        r = await client.patch(f"/api/v1/llm-providers/{provider_id}", json={"is_active": True}, headers=h)
        assert r.status_code == 200 and r.json()["is_active"] is True
        assert [r.action for r in await _revisions(db, name)] == ["create", "update", "update", "update"]

    async def test_making_one_default_records_the_previous_one(self, client, db: AsyncSession, admin_user):
        a, b, h = _name(), _name(), auth_headers(admin_user)
        await client.post("/api/v1/llm-providers", json={"name": a, "provider_type": "openai", "is_default": True}, headers=h)
        await client.post("/api/v1/llm-providers", json={"name": b, "provider_type": "openai"}, headers=h)
        b_id = (await _row(db, b)).id
        assert (await client.patch(f"/api/v1/llm-providers/{b_id}", json={"is_default": True}, headers=h)).status_code == 200
        defaults = (await db.execute(select(LLMProvider.name).where(LLMProvider.is_default.is_(True)))).scalars().all()
        assert defaults == [b]
        last = (await _revisions(db, a))[-1]
        assert last.changes == {"is_default": {"from": True, "to": False}}


class TestReviewFixes:
    async def test_a_blank_key_keeps_the_stored_one(self, client, db: AsyncSession, admin_user):
        name = _name()
        assert (await _apply(db, admin_user, llmProviders=[_yaml(name, apiKey="sk-keep-1")])).success
        assert (await _apply(db, admin_user, llmProviders=[_yaml(name, apiKey="")])).success
        row = await _row(db, name)
        assert encryption_service.decrypt(row.api_key) == "sk-keep-1"
        r = await client.patch(f"/api/v1/llm-providers/{row.id}", json={"api_key": ""}, headers=auth_headers(admin_user))
        assert r.status_code == 200, r.text
        assert encryption_service.decrypt((await _row(db, name)).api_key) == "sk-keep-1"

    async def test_an_unreadable_key_fails_a_secret_export(self, db: AsyncSession, admin_user):
        import pytest

        name = _name()
        db.add(LLMProvider(name=name, provider_type="openai", api_key="not-a-fernet-token"))
        await db.flush()
        with pytest.raises(ValueError, match=name):
            await ConfigExportService(db, include_secrets=True).export_config()
        # Without secrets the export still works.
        doc = yaml.safe_load(await ConfigExportService(db).export_config())["spec"]
        assert any(p["name"] == name for p in doc["llmProviders"])

    async def test_default_changes_take_the_singleton_lock(self, db: AsyncSession, admin_user, monkeypatch):
        from app.services.resources import base

        taken = []
        original = base.lock_singleton

        async def spy(ctx, name):
            taken.append(name)
            await original(ctx, name)

        monkeypatch.setattr(base, "lock_singleton", spy)
        assert (await _apply(db, admin_user, llmProviders=[_yaml(_name(), isDefault=True)])).success
        # At the apply's start (before any row lock), and again (re-entrant)
        # where the previous default is unset.
        assert taken and set(taken) == {"default-llm-provider"}


async def test_every_promotion_takes_the_lock_before_row_locks(client, db: AsyncSession, admin_user, monkeypatch):
    """Lock order: config apply takes it at its start, REST before locking
    the row. Recorded against the row locks the appliers take."""
    from app.services.resources import base

    events = []
    original_lock, original_find = base.lock_singleton, None

    async def spy_lock(ctx, name):
        events.append(("singleton", name))
        await original_lock(ctx, name)

    monkeypatch.setattr(base, "lock_singleton", spy_lock)
    import app.api.v1.endpoints.llm_providers as endpoint

    monkeypatch.setattr(endpoint, "lock_singleton", spy_lock)
    from app.services.resources import rest

    original_locked = rest.locked

    async def spy_locked(applier, ctx, authorized):
        events.append(("row", applier.kind))
        return await original_locked(applier, ctx, authorized)

    monkeypatch.setattr(rest, "locked", spy_locked)
    name, h = _name(), auth_headers(admin_user)
    await client.post("/api/v1/llm-providers", json={"name": name, "provider_type": "openai"}, headers=h)
    events.clear()
    provider_id = (await _row(db, name)).id
    r = await client.patch(f"/api/v1/llm-providers/{provider_id}", json={"is_default": True}, headers=h)
    assert r.status_code == 200, r.text
    assert events[0] == ("singleton", "default-llm-provider")
    assert ("row", "llmProviders") in events


class TestPricing:
    """Pricing (docs/design/usage-cost.md) is part of the provider: config,
    REST and export carry it, history records it."""

    PRICING = {
        "gpt-4o": {"input_cost_per_token": 2.5e-06, "output_cost_per_token": 1e-05,
                   "cache_read_input_token_cost": 1.25e-06},
    }

    async def test_config_apply_export_round_trip_and_history(self, db: AsyncSession, admin_user):
        name = _name()
        spec = _yaml(name, pricing=self.PRICING, modelAliases={"prod-4o": "gpt-4o"}, discount=0.85)
        assert (await _apply(db, admin_user, llmProviders=[spec])).success
        row = await _row(db, name)
        assert (row.pricing, row.model_aliases, row.pricing_discount) == (self.PRICING, {"prod-4o": "gpt-4o"}, 0.85)

        doc = yaml.safe_load(await ConfigExportService(db).export_config())["spec"]
        exported = next(p for p in doc["llmProviders"] if p["name"] == name)
        assert (exported["pricing"], exported["modelAliases"], exported["discount"]) == (
            self.PRICING, {"prod-4o": "gpt-4o"}, 0.85,
        )
        again = await _apply(db, admin_user, llmProviders=[exported])
        assert again.success and not again.summary.updated, (again.errors, again.summary)

        cheaper = {"gpt-4o": {**self.PRICING["gpt-4o"], "output_cost_per_token": 8e-06}}
        assert (await _apply(db, admin_user, llmProviders=[{**spec, "pricing": cheaper}])).success
        revisions = await _revisions(db, name)
        assert [r.action for r in revisions] == ["create", "update"]
        assert revisions[0].spec["pricing"] == self.PRICING
        assert revisions[1].changes == {"pricing": {"from": self.PRICING, "to": cheaper}}

        # Left out of the YAML: the provider has no pricing any more.
        assert (await _apply(db, admin_user, llmProviders=[_yaml(name)])).success
        row = await _row(db, name)
        assert (row.pricing, row.model_aliases, row.pricing_discount) == (None, None, None)

    def test_a_provider_without_pricing_keeps_its_checksum(self):
        """Unset pricing stays out of the canonical form: providers applied
        before pricing existed aren't re-stamped or shown as changed."""
        spec = LLMProviderSpec.model_validate(_yaml("p"))
        assert not {"pricing", "model_aliases", "discount", "pricing_provider"} & set(spec.canonical())
        assert spec.checksum() == LLMProviderSpec.model_validate(_yaml("p", pricingProvider="")).checksum()
        assert spec.checksum() != LLMProviderSpec.model_validate(_yaml("p", pricingProvider="groq")).checksum()

    async def test_invalid_pricing_is_refused(self, client, db: AsyncSession, admin_user):
        name = _name()
        bad = [
            {"pricing": {"m": {"input_cost_per_tokens": 1e-06}}},  # typo
            {"pricing": {"m": {"input_cost_per_token": -1}}},
            {"pricing": {"m": {"cache_read_input_token_cost": 1e-07}}},  # neither input nor output
            {"discount": 1.5},
            {"modelAliases": {"m": ""}},
            {"pricingProvider": "Mistral"},
            {"pricingProvider": "together ai"},
            {"pricingProvider": "../openai"},
            {"pricingProvider": "x" * 65},
        ]
        for extra in bad:
            result = await _apply(db, admin_user, llmProviders=[_yaml(name, **extra)])
            assert not result.success, extra
        r = await client.post("/api/v1/llm-providers", json={
            "name": name, "provider_type": "openai", "pricing": {"m": {"input_cost_per_token": "x"}},
        }, headers=auth_headers(admin_user))
        assert r.status_code == 422

    async def test_rest_sets_patches_and_clears_pricing(self, client, db: AsyncSession, admin_user):
        name, h = _name(), auth_headers(admin_user)
        r = await client.post("/api/v1/llm-providers", json={
            "name": name, "provider_type": "azure", "pricing": self.PRICING,
            "model_aliases": {"dep": "gpt-4o"}, "discount": 0.9,
        }, headers=h)
        assert r.status_code == 201, r.text
        body = r.json()
        assert (body["pricing"], body["model_aliases"], body["discount"]) == (self.PRICING, {"dep": "gpt-4o"}, 0.9)
        provider_id = body["id"]

        # Left out: kept. discount null and {}: cleared.
        r = await client.patch(f"/api/v1/llm-providers/{provider_id}", json={"default_model": "gpt-4o"}, headers=h)
        assert r.json()["pricing"] == self.PRICING and r.json()["discount"] == 0.9
        r = await client.patch(f"/api/v1/llm-providers/{provider_id}", json={"discount": None, "model_aliases": {}}, headers=h)
        assert r.status_code == 200, r.text
        assert (r.json()["discount"], r.json()["model_aliases"], r.json()["pricing"]) == (None, {}, self.PRICING)
        revisions = await _revisions(db, name)
        assert revisions[-1].changes == {
            "discount": {"from": 0.9, "to": None}, "model_aliases": {"from": {"dep": "gpt-4o"}, "to": None},
        }


class TestPricingProvider:
    """pricingProvider: the LiteLLM provider family an OpenAI-compatible API
    of another provider is priced as. Same channels as pricing."""

    RATECARD = {
        "mistral/mistral-large-latest": {
            "input_cost_per_token": 2e-06, "output_cost_per_token": 6e-06, "litellm_provider": "mistral",
        },
    }

    @pytest.fixture(autouse=True)
    def _ratecard(self, monkeypatch):
        from app.core.config import settings
        from app.services import llm_pricing

        for setting in ("model_prices_file", "model_prices_url"):
            monkeypatch.setattr(settings, setting, None)
        monkeypatch.setattr(settings, "model_prices_json", json.dumps(self.RATECARD))
        llm_pricing.reset_cache()
        yield
        llm_pricing.reset_cache()

    async def test_config_apply_export_round_trip_and_history(self, db: AsyncSession, admin_user):
        name = _name()
        result = await _apply(db, admin_user, llmProviders=[_yaml(name, pricingProvider="mistral")])
        assert result.success and not result.warnings, (result.errors, result.warnings)
        assert (await _row(db, name)).pricing_provider == "mistral"

        doc = yaml.safe_load(await ConfigExportService(db).export_config())["spec"]
        exported = next(p for p in doc["llmProviders"] if p["name"] == name)
        assert exported["pricingProvider"] == "mistral"
        again = await _apply(db, admin_user, llmProviders=[exported])
        assert again.success and not again.summary.updated, (again.errors, again.summary)

        # Left out of the YAML: priced as the provider type again.
        assert (await _apply(db, admin_user, llmProviders=[_yaml(name)])).success
        assert (await _row(db, name)).pricing_provider is None
        doc = yaml.safe_load(await ConfigExportService(db).export_config())["spec"]
        assert "pricingProvider" not in next(p for p in doc["llmProviders"] if p["name"] == name)

        revisions = await _revisions(db, name)
        assert [r.action for r in revisions] == ["create", "update"]
        assert revisions[0].spec["pricing_provider"] == "mistral"
        assert revisions[1].changes == {"pricing_provider": {"from": "mistral", "to": None}}

    async def test_a_provider_without_it_keeps_its_stored_checksum(self, db: AsyncSession, admin_user):
        name = _name()
        assert (await _apply(db, admin_user, llmProviders=[_yaml(name)])).success
        row = await _row(db, name)
        assert row.config_checksum == LLMProviderSpec.model_validate(_yaml(name)).checksum()
        assert "pricing_provider" not in (await _revisions(db, name))[0].spec

    async def test_a_family_the_ratecard_lacks_is_applied_with_a_warning(self, db: AsyncSession, admin_user, monkeypatch):
        from app.core.config import settings
        from app.services import llm_pricing

        name = _name()
        for dry_run in (True, False):
            result = await _apply(db, admin_user, dry_run=dry_run, llmProviders=[_yaml(name, pricingProvider="groq")])
            assert result.success, result.errors
            assert len(result.warnings) == 1 and "'groq'" in result.warnings[0] and name in result.warnings[0]
        assert (await _row(db, name)).pricing_provider == "groq"

        monkeypatch.setattr(settings, "model_prices_json", None)
        llm_pricing.reset_cache()
        result = await _apply(db, admin_user, llmProviders=[_yaml(name, pricingProvider="mistral")])
        assert result.success and "empty" in result.warnings[0]

    async def test_rest_sets_and_clears_it(self, client, db: AsyncSession, admin_user):
        name, h = _name(), auth_headers(admin_user)
        r = await client.post("/api/v1/llm-providers", json={
            "name": name, "provider_type": "openai", "pricing_provider": "mistral",
        }, headers=h)
        assert r.status_code == 201, r.text
        assert r.json()["pricing_provider"] == "mistral"
        provider_id = r.json()["id"]

        r = await client.patch(f"/api/v1/llm-providers/{provider_id}", json={"default_model": "m"}, headers=h)
        assert r.json()["pricing_provider"] == "mistral"  # left out: kept
        # Not checked against the ratecard: it changes.
        r = await client.patch(f"/api/v1/llm-providers/{provider_id}", json={"pricing_provider": "groq"}, headers=h)
        assert r.status_code == 200 and r.json()["pricing_provider"] == "groq"
        r = await client.patch(f"/api/v1/llm-providers/{provider_id}", json={"pricing_provider": "Groq"}, headers=h)
        assert r.status_code == 422
        for cleared in (None, ""):
            await client.patch(f"/api/v1/llm-providers/{provider_id}", json={"pricing_provider": "groq"}, headers=h)
            r = await client.patch(f"/api/v1/llm-providers/{provider_id}", json={"pricing_provider": cleared}, headers=h)
            assert r.status_code == 200 and r.json()["pricing_provider"] is None, cleared
        assert (await _revisions(db, name))[-1].changes == {"pricing_provider": {"from": "groq", "to": None}}
