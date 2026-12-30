"""All-in-one: start-up never marks the shared workers or the sandbox pool initialized before the scheduler.

Pinned here: in the all-in-one profile the scheduler runs in the API process on the same singletons, so the
API's discover-only step at start-up must leave them alone; otherwise the scheduler's initialize() returns at
once and no worker or pool container is ever created ("No workers available"). In the split profile the API
process discovers what's running and marks them initialized, as before.
"""
import pytest

from app import main
from app.core.config import settings
from app.services.container_pool import container_pool
from app.services.shared_worker_manager import shared_worker_manager


@pytest.fixture
def docker_executors(monkeypatch):
    monkeypatch.setattr(settings, "code_execution_enabled", True)
    monkeypatch.setattr(settings, "trusted_executor", "docker_shared")
    monkeypatch.setattr(settings, "sandbox_executor", "docker_pool")
    calls = []

    async def found_workers(*a, **k):
        calls.append("workers")

    async def found_pool(*a, **k):
        calls.append("pool")

    monkeypatch.setattr(shared_worker_manager, "_discover_existing_workers", found_workers)
    monkeypatch.setattr(container_pool, "_discover_existing_containers", found_pool)
    monkeypatch.setattr(shared_worker_manager, "_initialized", False)
    monkeypatch.setattr(container_pool, "_initialized", False)
    return calls


async def test_all_in_one_leaves_initializing_to_the_scheduler(docker_executors, monkeypatch):
    monkeypatch.setattr(settings, "all_in_one", True)
    await main._discover_executor_containers()
    assert docker_executors == []
    assert shared_worker_manager._initialized is False
    assert container_pool._initialized is False


async def test_the_split_profile_discovers_and_marks_them_initialized(docker_executors, monkeypatch):
    monkeypatch.setattr(settings, "all_in_one", False)
    await main._discover_executor_containers()
    assert sorted(docker_executors) == ["pool", "workers"]
    assert shared_worker_manager._initialized is True
    assert container_pool._initialized is True
