"""codeExecution without internet access, per agent.

`{"name": "codeExecution", "internet": false}` runs the agent's code in a
sandbox with no network at all; the bare "codeExecution" keeps internet
access. Covers the switch (validation, overlays), the per-backend sandbox
spec (Docker network mode, k8s label + chart policy), the routing in
`code_execution.execute` (offline never lands on the warm pool, and a
backend that can't guarantee it refuses) and what the model is told.
"""

import contextlib
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import settings
from app.schemas.agent import AgentCreate, AgentResponse, SystemToolConfig
from app.schemas.spec.agent import AgentSpec
from app.schemas.spec.overlay import OverlaySpec
from app.services import code_execution
from app.services.executor import _ephemeral_runtime, _k8s_runtime
from app.services.executor.base import OfflineSandboxUnavailable
from app.services.resources.agent_overlay import layer_agent, redundancies
from app.services.system_tool_helpers import (
    code_execution_internet,
    validate_system_tool_entries,
)

OFFLINE = {"name": "codeExecution", "internet": False}


# ---------------------------------------------------------------------------
# The switch
# ---------------------------------------------------------------------------


class TestSwitch:
    def test_bare_string_keeps_internet(self):
        assert code_execution_internet(["codeExecution"]) is True
        assert code_execution_internet([{"name": "codeExecution"}]) is True
        assert code_execution_internet([{"name": "codeExecution", "internet": True}]) is True
        assert code_execution_internet([]) is True

    def test_internet_false_is_offline(self):
        assert code_execution_internet(["workbench", OFFLINE]) is False

    def test_validation_only_looks_at_internet(self):
        assert validate_system_tool_entries(["codeExecution", OFFLINE, {"name": "x"}]) == []
        assert validate_system_tool_entries([{"name": "artifacts", "internet": False}])
        assert validate_system_tool_entries([{"name": "codeExecution", "internet": "no"}])
        assert validate_system_tool_entries([{"name": "codeExecution", "internet": None}])

    def test_api_schema(self):
        assert SystemToolConfig(**OFFLINE).internet is False
        with pytest.raises(ValidationError, match="only applies to codeExecution"):
            SystemToolConfig(name="artifacts", internet=False)
        created = AgentCreate(namespace="a", name="b", system_tools=["workbench", OFFLINE])
        assert created.model_dump()["system_tools"][1]["internet"] is False

    def test_unset_internet_is_left_out_of_stored_entries(self):
        # Existing object entries keep the shape (and checksum) they had.
        entry = SystemToolConfig(name="databaseIntrospection", connections=["built-in"])
        assert entry.model_dump() == {"name": "databaseIntrospection", "connections": ["built-in"]}

    def test_spec_validates(self):
        spec = AgentSpec.model_validate({"namespace": "a", "name": "b", "system_tools": [OFFLINE]})
        assert spec.system_tools == [OFFLINE]
        with pytest.raises(ValidationError, match="only applies to codeExecution"):
            AgentSpec.model_validate({"name": "b", "system_tools": [{"name": "workbench", "internet": False}]})
        with pytest.raises(ValidationError, match="true or false"):
            AgentSpec.model_validate({"name": "b", "system_tools": [{"name": "codeExecution", "internet": "off"}]})

    def test_config_schema_validates(self):
        from app.schemas.config import AgentConfig

        ok = AgentConfig.model_validate({"namespace": "a", "name": "b", "systemTools": [OFFLINE]})
        assert ok.systemTools == [OFFLINE]
        with pytest.raises(ValidationError, match="only applies to codeExecution"):
            AgentConfig.model_validate(
                {"namespace": "a", "name": "b", "systemTools": [{"name": "askUser", "internet": False}]}
            )

    def test_response_round_trips(self):
        import datetime

        now = datetime.datetime.now(datetime.UTC)
        response = AgentResponse.model_validate({
            "id": uuid.uuid4(), "user_id": None, "namespace": "a", "name": "b",
            "description": None, "llm_provider_id": None, "model": None, "temperature": 0.7,
            "max_tokens": None, "system_prompt": None, "initial_messages": None,
            "is_active": True, "is_default": False, "created_at": now, "updated_at": now,
            "system_tools": ["workbench", OFFLINE],
        })
        tools = response.model_dump()["system_tools"]
        assert tools[0] == "workbench" and tools[1]["internet"] is False
        assert code_execution_internet(tools) is False


# ---------------------------------------------------------------------------
# Overlays: an org can take internet access away, never grant it
# ---------------------------------------------------------------------------


def _overlay(system_tools):
    return OverlaySpec.model_validate(
        {"target": {"package": "p", "name": "a/b"}, "systemTools": system_tools}
    )


class TestOverlay:
    def test_restrict_turns_internet_off(self):
        base = AgentSpec.model_validate({"namespace": "a", "name": "b", "system_tools": ["codeExecution", "workbench"]})
        ops = _overlay({"restrict": [OFFLINE]}).operations()
        effective = layer_agent(base, ops)
        assert effective.system_tools == [OFFLINE, "workbench"]
        assert code_execution_internet(effective.system_tools) is False
        assert redundancies(base, ops) == []
        assert redundancies(effective, ops) == ["systemTools: the package already restricts 'codeExecution' that way"]

    def test_restrict_keeps_the_entrys_other_keys(self):
        base = AgentSpec.model_validate({"namespace": "a", "name": "b", "system_tools": [{"name": "codeExecution", "x": 1}]})
        effective = layer_agent(base, _overlay({"restrict": [OFFLINE]}).operations())
        assert effective.system_tools == [{"name": "codeExecution", "x": 1, "internet": False}]

    def test_restrict_never_adds_the_tool(self):
        base = AgentSpec.model_validate({"namespace": "a", "name": "b", "system_tools": ["workbench"]})
        ops = _overlay({"restrict": [OFFLINE]}).operations()
        assert layer_agent(base, ops).system_tools == ["workbench"]
        assert redundancies(base, ops) == ["systemTools: the package has no 'codeExecution' to restrict"]

    @pytest.mark.parametrize("restrict", [
        [{"name": "codeExecution", "internet": True}],
        [{"name": "codeExecution"}],
        [{"name": "codeExecution", "internet": False, "other": 1}],
        [{"name": "workbench", "internet": False}],
        ["codeExecution"],
    ])
    def test_restrict_only_takes_away(self, restrict):
        with pytest.raises(ValidationError):
            _overlay({"restrict": restrict})

    def test_remove_only_overlay_keeps_its_form(self):
        overlay = _overlay({"remove": ["workbench"]})
        assert overlay.operations() == {"system_tools": {"remove": ["workbench"]}}
        assert overlay.to_config()["systemTools"] == {"remove": ["workbench"]}
        assert _overlay({"restrict": [OFFLINE]}).to_config()["systemTools"] == {"restrict": [OFFLINE]}


# ---------------------------------------------------------------------------
# Docker: network mode "none"
# ---------------------------------------------------------------------------


class TestDockerSpec:
    def test_online_config_unchanged(self):
        config = _ephemeral_runtime._run_config("img", "n", "sinas-sandbox")
        assert config["network"] == "sinas-sandbox"
        assert "network_mode" not in config
        assert "host.docker.internal" in config["extra_hosts"]
        assert "sinas.network" not in config["labels"]

    def test_offline_config_has_no_network(self):
        config = _ephemeral_runtime._run_config("img", "n", None, internet=False)
        assert config["network_mode"] == "none"
        assert "network" not in config
        assert "extra_hosts" not in config
        assert config["labels"]["sinas.network"] == "none"
        # Same hardening as the online sandbox otherwise.
        online = _ephemeral_runtime._run_config("img", "n", "net")
        for key in ("cap_drop", "security_opt", "pids_limit", "tmpfs", "environment", "mem_limit"):
            assert config[key] == online[key]

    def test_verify_offline(self):
        class _Container:
            name = "c"

            def __init__(self, mode, networks):
                self.attrs = {"HostConfig": {"NetworkMode": mode}, "NetworkSettings": {"Networks": networks}}

            def reload(self):
                pass

        _ephemeral_runtime.verify_offline(_Container("none", {"none": {}}))
        _ephemeral_runtime.verify_offline(_Container("none", {}))
        with pytest.raises(OfflineSandboxUnavailable):
            _ephemeral_runtime.verify_offline(_Container("sinas-sandbox", {"sinas-sandbox": {}}))
        with pytest.raises(OfflineSandboxUnavailable):
            _ephemeral_runtime.verify_offline(_Container("none", {"none": {}, "bridge": {}}))

    @pytest.mark.asyncio
    async def test_container_that_is_not_offline_is_removed_and_refused(self, monkeypatch):
        import sys
        import types

        removed = []

        class _Container:
            name = "c"
            attrs = {"HostConfig": {"NetworkMode": "bridge"}, "NetworkSettings": {"Networks": {"bridge": {}}}}

            def reload(self):
                pass

            def remove(self, force):
                removed.append(force)

        async def _image(db):
            return "img"

        monkeypatch.setitem(sys.modules, "docker", types.SimpleNamespace(from_env=lambda: object()))
        monkeypatch.setattr("app.services.sandbox_image.current_sandbox_image", _image)
        monkeypatch.setattr(_ephemeral_runtime, "_create", lambda client, config: _Container())
        monkeypatch.setattr(_ephemeral_runtime, "_ensure_network", lambda client: pytest.fail("no network for offline"))
        with pytest.raises(OfflineSandboxUnavailable):
            await _ephemeral_runtime.create_ephemeral_container(None, execution_id="e", internet=False)
        assert removed == [True]


# ---------------------------------------------------------------------------
# k8s: a label the chart's deny-all policy selects
# ---------------------------------------------------------------------------


class TestK8sSpec:
    def test_offline_pod_is_labelled(self):
        online = _k8s_runtime._pod_manifest("n", "img", deadline_seconds=1)
        offline = _k8s_runtime._pod_manifest("n", "img", deadline_seconds=1, internet=False)
        assert "sinas.network" not in online["metadata"]["labels"]
        assert offline["metadata"]["labels"]["sinas.network"] == "none"
        assert offline["metadata"]["labels"]["sinas.type"] == "sandbox-executor"
        assert offline["spec"] == online["spec"]

    @pytest.mark.asyncio
    async def test_refused_without_the_policy(self, monkeypatch):
        monkeypatch.setattr(settings, "k8s_sandbox_offline_network_policy", False)
        monkeypatch.setattr(_k8s_runtime, "_get_clients", lambda: pytest.fail("no pod may be created"))
        with pytest.raises(OfflineSandboxUnavailable, match="not run"):
            await _k8s_runtime.create_sandbox_pod(None, execution_id="e", internet=False)

    @pytest.mark.asyncio
    async def test_offline_pod_skips_dependency_install(self, monkeypatch):
        created, execs = [], []

        class _Api:
            def create_namespaced_pod(self, namespace, body):
                created.append(body)

        async def _specs(db):
            return ["numpy==2.0"]

        monkeypatch.setattr(settings, "k8s_sandbox_offline_network_policy", True)
        monkeypatch.setattr(settings, "k8s_sandbox_install_dependencies", True)
        monkeypatch.setattr(_k8s_runtime, "_get_clients", lambda: (_Api(), None))
        monkeypatch.setattr(_k8s_runtime, "_wait_ready_blocking", lambda *a, **k: None)
        monkeypatch.setattr(_k8s_runtime, "_exec_blocking", lambda *a, **k: execs.append(a) or ("", "", 0))
        monkeypatch.setattr("app.services.sandbox_image._dependency_specs", _specs)
        await _k8s_runtime.create_sandbox_pod(None, execution_id="e", internet=False)
        assert created[0]["metadata"]["labels"]["sinas.network"] == "none"
        assert execs == []  # pip would need the network it doesn't have

        await _k8s_runtime.create_sandbox_pod(None, execution_id="f", internet=True)
        assert "sinas.network" not in created[1]["metadata"]["labels"]
        assert execs and execs[0][2][:2] == ["pip", "install"]


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_chart_offline_policy():
    """Offline pods get the deny-all policy and are left out of the internet one."""
    import yaml

    chart = Path(__file__).resolve().parents[3] / "charts" / "sinas"

    def render(*extra):
        out = subprocess.run(
            ["helm", "template", "t", str(chart), "--set", "secrets.secretKey=x",
             "--set", "secrets.encryptionKey=x", "--set", "postgres.password=x", *extra],
            check=True, capture_output=True, text=True,
        ).stdout
        return [d for d in yaml.safe_load_all(out) if d]

    docs = render()
    policies = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "NetworkPolicy"}
    offline = policies["t-sandbox-offline"]
    assert offline["podSelector"]["matchLabels"] == {"sinas.type": "sandbox-executor", "sinas.network": "none"}
    assert offline["egress"] == [] and offline["ingress"] == []
    assert set(offline["policyTypes"]) == {"Ingress", "Egress"}

    offline_labels = {"sinas.type": "sandbox-executor", "sinas.network": "none"}

    def selects(selector):
        if any(offline_labels.get(k) != v for k, v in (selector.get("matchLabels") or {}).items()):
            return False
        for expr in selector.get("matchExpressions") or []:
            value = offline_labels.get(expr["key"])
            if expr["operator"] == "NotIn" and value in expr["values"]:
                return False
            if expr["operator"] == "In" and value not in expr["values"]:
                return False
        return True

    # Policies add up: no other policy may select an offline pod.
    assert [n for n, s in policies.items() if selects(s["podSelector"])] == ["t-sandbox-offline"]

    def env_value(docs):
        for d in docs:
            if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("backend"):
                env = d["spec"]["template"]["spec"]["containers"][0]["env"]
                return next(e["value"] for e in env if e["name"] == "K8S_SANDBOX_OFFLINE_NETWORK_POLICY")

    assert env_value(docs) == "true"
    assert env_value(render("--set", "networkPolicy.enabled=false")) == "false"


# ---------------------------------------------------------------------------
# Routing in code_execution.execute
# ---------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _no_session():
    yield None


@pytest.fixture
def route(monkeypatch):
    """Record which sandbox each execution gets, without Docker or k8s."""
    calls = []

    async def _no_meter(*a, **k):
        return None

    async def _create_container(db, *, execution_id, internet=True, **kw):
        calls.append(("docker_ephemeral", internet))
        return None, object(), "name"

    async def _remove_container(container, name):
        return None

    async def _run(container, payload, *a, **k):
        return {"stdout": "", "stderr": "", "result": 1, "duration_ms": 0}

    async def _create_pod(db, *, execution_id, internet=True, **kw):
        calls.append(("k8s_pod", internet))
        if not internet and not settings.k8s_sandbox_offline_network_policy:
            raise OfflineSandboxUnavailable("no policy")
        return "pod", "ns"

    async def _delete_pod(name, namespace):
        return None

    async def _run_pod(*a, **k):
        return {"status": "completed", "result": {"status": "completed", "stdout": "", "result": 1}}

    class _Pool:
        async def acquire(self, chat_id=None):
            calls.append(("docker_pool", True))
            raise RuntimeError("stop here")

    monkeypatch.setattr("app.services.metering.record", _no_meter)
    monkeypatch.setattr("app.core.database.AsyncSessionLocal", _no_session)
    monkeypatch.setattr(_ephemeral_runtime, "create_ephemeral_container", _create_container)
    monkeypatch.setattr(_ephemeral_runtime, "remove_ephemeral_container", _remove_container)
    monkeypatch.setattr(code_execution, "_run_code_payload", _run)
    monkeypatch.setattr(_k8s_runtime, "create_sandbox_pod", _create_pod)
    monkeypatch.setattr(_k8s_runtime, "delete_sandbox_pod", _delete_pod)
    monkeypatch.setattr(_k8s_runtime, "run_payload_in_pod", _run_pod)
    monkeypatch.setattr("app.services.container_pool.container_pool", _Pool())
    monkeypatch.setattr(settings, "code_execution_enabled", True)
    return calls


class TestRouting:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", ["docker_pool", "docker_ephemeral"])
    async def test_offline_docker_runs_in_a_network_less_container(self, route, monkeypatch, backend):
        monkeypatch.setattr(settings, "sandbox_executor", backend)
        res = await code_execution.execute("1", internet=False)
        assert res.get("error") is None
        assert route == [("docker_ephemeral", False)]  # never the warm pool

    @pytest.mark.asyncio
    async def test_online_pool_is_unchanged(self, route, monkeypatch):
        monkeypatch.setattr(settings, "sandbox_executor", "docker_pool")
        with pytest.raises(RuntimeError, match="stop here"):
            await code_execution.execute("1", internet=True)
        assert route == [("docker_pool", True)]

    @pytest.mark.asyncio
    async def test_offline_k8s(self, route, monkeypatch):
        monkeypatch.setattr(settings, "sandbox_executor", "k8s_pod")
        monkeypatch.setattr(settings, "k8s_sandbox_offline_network_policy", True)
        assert (await code_execution.execute("1", internet=False)).get("error") is None
        monkeypatch.setattr(settings, "k8s_sandbox_offline_network_policy", False)
        res = await code_execution.execute("1", internet=False)
        assert "no policy" in res["error"]
        assert route == [("k8s_pod", False), ("k8s_pod", False)]

    @pytest.mark.asyncio
    async def test_other_backends_refuse_offline(self, route, monkeypatch):
        monkeypatch.setattr(settings, "sandbox_executor", "something_else")
        res = await code_execution.execute("1", internet=False)
        assert "can't guarantee" in res["error"]
        assert route == []

    @pytest.mark.asyncio
    async def test_unreadable_agent_settings_refuse(self, route, monkeypatch):
        async def _boom(chat_id):
            raise ConnectionError("db down")

        monkeypatch.setattr(settings, "sandbox_executor", "docker_pool")
        monkeypatch.setattr(code_execution, "_agent_allows_internet", _boom)
        res = await code_execution.execute("1", chat_id=str(uuid.uuid4()))
        assert "was not run" in res["error"]
        assert route == []

    @pytest.mark.asyncio
    async def test_setting_comes_from_the_chats_agent(self, db, test_user, monkeypatch):
        from app.models.agent import Agent
        from app.models.chat import Chat

        @contextlib.asynccontextmanager
        async def _test_session():
            yield db

        monkeypatch.setattr("app.core.database.AsyncSessionLocal", _test_session)

        async def _chat(system_tools):
            agent = Agent(namespace="test", name=f"ce-{uuid.uuid4().hex[:6]}", user_id=test_user.id,
                          system_tools=system_tools)
            db.add(agent)
            await db.flush()
            chat = Chat(user_id=test_user.id, agent_id=agent.id, title="t")
            db.add(chat)
            await db.flush()
            return str(chat.id)

        assert await code_execution._agent_allows_internet(await _chat([OFFLINE])) is False
        assert await code_execution._agent_allows_internet(await _chat(["codeExecution"])) is True
        assert await code_execution._agent_allows_internet(None) is True
        assert await code_execution._agent_allows_internet(str(uuid.uuid4())) is True


# ---------------------------------------------------------------------------
# What the model is told
# ---------------------------------------------------------------------------


class TestDescription:
    @pytest.mark.asyncio
    async def test_offline_description(self, db, monkeypatch):
        monkeypatch.setattr(settings, "sandbox_executor", "docker_ephemeral")
        online = (await code_execution.get_tool_definition(db))["function"]["description"]
        offline = (await code_execution.get_tool_definition(db, internet=False))["function"]["description"]
        assert "with internet access" in online and "fetch them by URL" in online
        assert "WITHOUT network access" in offline
        assert "fetch them by URL" not in offline and "with internet access" not in offline

    @pytest.mark.asyncio
    async def test_offline_k8s_has_no_installed_packages(self, db, monkeypatch):
        import datetime

        from app.models.dependency import Dependency

        db.add(Dependency(
            package_name=f"pkg{uuid.uuid4().hex[:6]}",
            installed_at=datetime.datetime.now(datetime.UTC),
        ))
        await db.flush()
        monkeypatch.setattr(settings, "sandbox_executor", "k8s_pod")
        monkeypatch.setattr(settings, "k8s_sandbox_install_dependencies", True)
        assert "Installed packages" in (await code_execution.get_tool_definition(db))["function"]["description"]
        offline = (await code_execution.get_tool_definition(db, internet=False))["function"]["description"]
        assert "Installed packages" not in offline and "standard library" in offline
        monkeypatch.setattr(settings, "sandbox_executor", "docker_ephemeral")  # baked image: packages there
        assert "Installed packages" in (await code_execution.get_tool_definition(db, internet=False))["function"]["description"]
