"""Agent hooks, on_tool_call and on_tool_result included, validated on every write channel.

The hook lists used to be stored as written on config apply (and packages):
a misspelt list (`onToolResults`) or `onTimeout: Block` was kept and never
ran, silently — for a screening hook, an agent left unscreened. REST dropped
an unknown list without a word. Now every channel knows the four lists
(either spelling), refuses anything else, and checks each entry; export and
re-apply round-trip them; an overlay can't touch them.
"""

import uuid

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.schemas.agent import AgentCreate, AgentUpdate
from app.schemas.config import AgentConfig, SinasConfig
from app.schemas.spec.agent import AgentSpec
from app.schemas.spec.overlay import OverlaySpec
from app.services.config_apply.service import ConfigApplyService
from app.services.config_export import ConfigExportService
from app.services.config_parser import ConfigParser
from tests.conftest import auth_headers

NS = "screened"
GUARD = "tools/guard"


def _uid() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture(autouse=True)
async def guard_function(db: AsyncSession, admin_user):
    """A hook names a function that must exist."""
    from app.models.function import Function

    exists = (await db.execute(
        select(Function).where(Function.namespace == "tools", Function.name == "guard")
    )).scalar_one_or_none()
    if exists is None:
        db.add(Function(
            user_id=admin_user.id, namespace="tools", name="guard",
            code="def handler(i, c): return None", input_schema={}, output_schema={},
        ))
        await db.flush()


SCREENING = {
    "onUserMessage": [{"function": GUARD, "onTimeout": "block"}],
    "onToolCall": [{"function": GUARD, "onTimeout": "block"}],
    "onToolResult": [
        {"function": GUARD, "async": False, "onTimeout": "block"},
        {"function": GUARD, "async": True},
    ],
}
STORED = {
    "on_user_message": [{"function": GUARD, "on_timeout": "block"}],
    "on_tool_call": [{"function": GUARD, "on_timeout": "block"}],
    "on_tool_result": [
        {"function": GUARD, "async": False, "on_timeout": "block"},
        {"function": GUARD, "async": True},
    ],
}


class TestSpec:
    def test_camel_case_is_stored_as_the_runtime_reads_it(self):
        assert AgentSpec.model_validate({"name": "a", "hooks": SCREENING}).hooks == STORED

    def test_snake_case_is_the_same(self):
        assert AgentSpec.model_validate({"name": "a", "hooks": STORED}).hooks == STORED

    @pytest.mark.parametrize("hooks, problem", [
        ({"onToolResults": [{"function": GUARD}]}, "unknown hook 'onToolResults'"),
        ({"onToolCalls": [{"function": GUARD}]}, "unknown hook 'onToolCalls'"),
        ({"onToolCall": [{"function": GUARD, "onTimeout": "ask"}]}, "onTimeout must be 'block' or 'passthrough'"),
        ({"on_tool_result": [{"function": GUARD, "onTimeout": "Block"}]}, "onTimeout must be 'block' or 'passthrough'"),
        ({"on_tool_result": [{"async": True}]}, "function is required"),
        ({"on_tool_result": [{"function": GUARD, "timeout": 5}]}, "unknown field(s) timeout"),
        ({"on_tool_result": [{"function": GUARD, "async": "yes"}]}, "async must be true or false"),
        ({"on_tool_result": {"function": GUARD}}, "must be a list"),
        ({"on_tool_result": ["tools/guard"]}, "must be a map with a function"),
    ])
    def test_malformed_hooks_are_refused(self, hooks, problem):
        with pytest.raises(ValidationError) as e:
            AgentSpec.model_validate({"name": "a", "hooks": hooks})
        assert problem in str(e.value)

    def test_an_empty_list_is_fine(self):
        assert AgentSpec.model_validate({"name": "a", "hooks": {"onToolResult": None}}).hooks == {"on_tool_result": []}


class TestRestSchema:
    def test_create_and_update_take_both_tool_hooks(self):
        entry = [{"function": GUARD, "on_timeout": "block"}]
        body = {"name": "a", "hooks": {"on_tool_call": entry, "on_tool_result": entry}}
        for schema in (AgentCreate, AgentUpdate):
            hooks = schema.model_validate(body).hooks
            for hook_list in (hooks.on_tool_call, hooks.on_tool_result):
                assert hook_list[0].function == GUARD and hook_list[0].on_timeout == "block"

    def test_a_misspelt_list_is_refused_not_dropped(self):
        with pytest.raises(ValidationError):
            AgentCreate.model_validate({"name": "a", "hooks": {"on_tool_results": [{"function": GUARD}]}})
        with pytest.raises(ValidationError):
            AgentCreate.model_validate({"name": "a", "hooks": {"on_tool_result": [{"function": GUARD, "ontimeout": "block"}]}})

    async def test_rest_round_trip(self, client, db: AsyncSession, admin_user):
        name, h = f"a{_uid()}", auth_headers(admin_user)
        entry = [{"function": GUARD, "on_timeout": "block"}]
        body = {"namespace": NS, "name": name, "hooks": {"on_tool_call": entry, "on_tool_result": entry}}
        r = await client.post("/api/v1/agents", json=body, headers=h)
        assert r.status_code == 201, r.text
        for hook_list in ("on_tool_call", "on_tool_result"):
            assert r.json()["hooks"][hook_list] == [{"function": GUARD, "async": False, "on_timeout": "block"}]
        # What the console sends back (the agent as read) saves unchanged.
        again = await client.put(f"/api/v1/agents/{NS}/{name}", json={"hooks": r.json()["hooks"]}, headers=h)
        assert again.status_code == 200, again.text
        assert again.json()["hooks"] == r.json()["hooks"]
        bad = await client.put(
            f"/api/v1/agents/{NS}/{name}", json={"hooks": {"on_tool_results": []}}, headers=h
        )
        assert bad.status_code == 422


def _config(**spec) -> dict:
    return {"apiVersion": "sinas.co/v1", "kind": "SinasConfig", "metadata": {"name": "cfg"}, "spec": spec}


async def _apply(db, owner, **spec):
    svc = ConfigApplyService(db, "cfg", owner_user_id=str(owner.id), managed_by="config", auto_commit=False)
    return await svc.apply_config(SinasConfig.model_validate(_config(**spec)), dry_run=False)


class TestConfigAndPackages:
    def test_the_config_schema_refuses_a_misspelt_list(self):
        with pytest.raises(ValidationError) as e:
            AgentConfig.model_validate({"name": "a", "hooks": {"onToolResults": [{"function": GUARD}]}})
        assert "unknown hook 'onToolResults'" in str(e.value)

    async def test_validate_reports_it(self):
        doc = _config(agents=[{"namespace": NS, "name": "a", "hooks": {"onToolResult": [{"function": GUARD, "onTimeout": "never"}]}}])
        config, validation = await ConfigParser.parse_and_validate(yaml.safe_dump(doc), db=None, strict=False)
        assert config is None and not validation.is_valid
        assert "onTimeout must be 'block' or 'passthrough'" in validation.errors[0].message

    async def test_a_package_with_a_misspelt_list_is_refused(self):
        doc = {
            "apiVersion": "sinas.co/v1", "kind": "SinasPackage",
            "package": {"name": "screening", "version": "1.0.0"},
            "spec": {"agents": [{"namespace": NS, "name": "a", "hooks": {"onToolResults": [{"function": GUARD}]}}]},
        }
        config, validation = await ConfigParser.parse_and_validate(yaml.safe_dump(doc), db=None, strict=False)
        assert config is None and "unknown hook 'onToolResults'" in validation.errors[0].message

    async def test_apply_export_reapply_round_trips(self, db: AsyncSession, admin_user):
        name = f"a{_uid()}"
        result = await _apply(db, admin_user, agents=[{"namespace": NS, "name": name, "hooks": SCREENING}])
        assert result.success, result.errors
        row = (await db.execute(select(Agent).where(Agent.namespace == NS, Agent.name == name))).scalar_one()
        await db.refresh(row)
        assert row.hooks == STORED

        doc = yaml.safe_load(await ConfigExportService(db).export_config())["spec"]
        exported = next(a for a in doc["agents"] if a["name"] == name)
        assert exported["hooks"]["on_tool_result"] == STORED["on_tool_result"]
        assert exported["hooks"]["on_tool_call"] == STORED["on_tool_call"]
        again = await _apply(db, admin_user, agents=[exported])
        assert again.success and not again.summary.updated, (again.errors, again.summary)

    async def test_apply_refuses_a_hook_function_that_doesnt_exist(self, db: AsyncSession, admin_user):
        result = await _apply(db, admin_user, agents=[
            {"namespace": NS, "name": f"a{_uid()}", "hooks": {"onToolResult": [{"function": "tools/nope"}]}}
        ])
        assert not result.success
        assert "tools/nope" in " ".join(str(e) for e in result.errors)


class TestOverlay:
    def test_an_overlay_cant_adapt_hooks(self):
        """Screening is the package author's: an org's overlay can't drop it."""
        with pytest.raises(ValidationError) as e:
            OverlaySpec.model_validate({
                "target": {"package": "support", "name": "support/triage"},
                "hooks": {"onToolCall": [], "onToolResult": []},
            })
        assert "not adaptable by an overlay: hooks" in str(e.value)
