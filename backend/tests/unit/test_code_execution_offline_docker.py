"""End to end: an offline codeExecution run in a real Docker container.

Opt-in: needs a Docker daemon and an executor image, named by
SINAS_SANDBOX_E2E_IMAGE (build one with
`docker build -f Dockerfile.executor -t sinas-executor:e2e .`). The image is
used as is (no baked-image build), and the online control run uses a
throwaway sandbox network that is removed afterwards.
"""

import os
import uuid

import pytest

from app.core.config import settings
from app.services import code_execution

IMAGE = os.environ.get("SINAS_SANDBOX_E2E_IMAGE")
pytestmark = pytest.mark.skipif(not IMAGE, reason="SINAS_SANDBOX_E2E_IMAGE not set")

PROBE = '''
import socket, os
# IPv4 routes (the header line left out): none at all without a network.
with open("/proc/net/route") as f:
    out = {"routes": len(f.read().splitlines()) - 1}
try:
    socket.getaddrinfo("example.com", 443)
    out["dns"] = "resolved"
except OSError as e:
    out["dns"] = "failed"
try:
    socket.create_connection(("1.1.1.1", 443), timeout=3).close()
    out["connect"] = "connected"
except OSError as e:
    out["connect"] = "failed"
out
'''


@pytest.fixture
def sandbox(monkeypatch):
    async def _image(db):
        return IMAGE

    async def _no_meter(*a, **k):
        return None

    network = f"sinas-sandbox-e2e-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr("app.services.sandbox_image.current_sandbox_image", _image)
    monkeypatch.setattr("app.services.metering.record", _no_meter)
    monkeypatch.setattr(settings, "code_execution_enabled", True)
    monkeypatch.setattr(settings, "sandbox_network", network)
    monkeypatch.setattr("app.services.executor._ephemeral_runtime._network_ready", False)
    yield
    import docker

    try:
        docker.from_env().networks.get(network).remove()
    except docker.errors.NotFound:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["docker_ephemeral", "docker_pool"])
async def test_offline_run_has_no_network(sandbox, monkeypatch, backend):
    monkeypatch.setattr(settings, "sandbox_executor", backend)
    res = await code_execution.execute(PROBE, internet=False)
    assert res.get("error") is None, res
    assert res["result"] == {"routes": 0, "dns": "failed", "connect": "failed"}


@pytest.mark.asyncio
async def test_online_control_reaches_a_network(sandbox, monkeypatch):
    """The probe can tell: the same code online has a route out and connects."""
    monkeypatch.setattr(settings, "sandbox_executor", "docker_ephemeral")
    res = await code_execution.execute(PROBE, internet=True)
    assert res.get("error") is None, res
    assert res["result"]["routes"] > 0
    assert res["result"]["connect"] == "connected"


@pytest.mark.asyncio
async def test_workbench_lazy_fetch_works_offline(sandbox):
    """The pause channel runs over docker exec, not the network."""
    import base64
    import hashlib
    import time

    from app.services.executor._ephemeral_runtime import (
        create_ephemeral_container,
        remove_ephemeral_container,
    )

    execution_id = str(uuid.uuid4())
    content = b"offline but fetched"
    served = []

    async def fetch(path):
        served.append(path)
        return {
            "path": path,
            "content_b64": base64.b64encode(content).decode(),
            "sha256": hashlib.sha256(content).hexdigest(),
        }

    payload = {
        "action": "execute_inline",
        "function_code": code_execution._build_wrapper("open('big.txt').read()", workbench=True),
        "execution_id": execution_id,
        "function_namespace": "_code_execution",
        "function_name": "handler",
        "timeout": 60,
        "input_data": {"workbench_files": [], "workbench_lazy": [{"path": "big.txt"}], "workbench_limits": {}},
        "context": {"user_id": "", "user_email": "", "access_token": "", "execution_id": execution_id,
                    "trigger_type": "code_execution", "chat_id": "c1"},
    }
    _client, container, name = await create_ephemeral_container(None, execution_id=execution_id, internet=False)
    try:
        res = await code_execution._run_code_payload(
            container, payload, execution_id, 60, time.time(), fetch_handler=fetch
        )
    finally:
        await remove_ephemeral_container(container, name)
    assert res.get("error") is None, res
    assert res["result"] == content.decode()
    assert served == ["big.txt"]
