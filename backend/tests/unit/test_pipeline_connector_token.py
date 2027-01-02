"""A perUser pipeline's function step gets the run user's OAuth token for the
pipeline's own perUser.connector, as context["connector_token"].

The runs here go through the real pipeline runner, queue service, function
worker job, execution engine and in-process trusted executor, on the real
Redis; only arq's dequeue is replaced by running the job inline. So the
tests can check every place the token might end up: the queue job, Redis,
the pipeline_runs and executions rows, and the logs.
"""
import asyncio
import contextlib
import hashlib
import json
import logging
import types
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.encryption import encryption_service
from app.models import Function, Pipeline
from app.models.connector import Connector
from app.models.connector_oauth_token import ConnectorOAuthToken
from app.models.execution import Execution, ExecutionStatus
from app.models.pipeline import PipelineRun
from app.models.user import User
from app.services import pipeline_runner as pr
from app.services import queue_service as qs
from app.services.connector_service import TokenEndpointUnavailable, connector_service
from app.services.execution_engine import executor
from app.services.executor.base import ExecutionResult, ResultStatus
from app.services.executor.inprocess_trusted import InProcessTrustedExecutor

# Distinctive values, so a leak anywhere is found by a plain substring search.
TOKEN_A = "tokA-" + uuid.uuid4().hex
TOKEN_B = "tokB-" + uuid.uuid4().hex
REFRESH_B = "refB-" + uuid.uuid4().hex
REFRESHED_B = "newB-" + uuid.uuid4().hex
SECRETS = (TOKEN_A, TOKEN_B, REFRESH_B, REFRESHED_B)

# Reports which token it got by digest, so the result never holds the token.
READER_CODE = '''
import hashlib

def handler(input_data, context):
    t = context.get("connector_token")
    if t is None:
        return {"token": None, "user": context["user_id"], "item": input_data.get("item")}
    return {
        "token": hashlib.sha256(t["access_token"].encode()).hexdigest()[:16],
        "connector": t["connector"],
        "expires_at": t["expires_at"],
        "keys": sorted(t),
        "user": context["user_id"],
        "item": input_data.get("item"),
    }
'''


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


class _NestedSession:
    """The test session, where `begin()` opens a savepoint: the token refresh
    opens its own transaction, which can't nest in the test's otherwise."""

    def __init__(self, db: AsyncSession):
        self._db = db

    def begin(self):
        return self._db.begin_nested()

    def __getattr__(self, name):
        return getattr(self._db, name)


class _InlinePool:
    """arq's pool, minus the queue: each enqueued function job runs at once,
    through the real worker job, on the real Redis."""

    def __init__(self):
        self.jobs: list[dict] = []
        self.tasks: list[asyncio.Task] = []

    async def enqueue_job(self, function, *args, **kwargs):
        from app.core.redis import get_redis
        from app.queue.worker import execute_function_job

        job_kwargs = {k: v for k, v in kwargs.items() if not k.startswith("_")}
        self.jobs.append(job_kwargs)

        async def run():
            with contextlib.suppress(Exception):
                await execute_function_job({"redis": await get_redis(), "job_try": 1}, **job_kwargs)

        self.tasks.append(asyncio.create_task(run()))
        return object()


@pytest.fixture
def env(db: AsyncSession, monkeypatch):
    @contextlib.asynccontextmanager
    async def session():
        yield db

    @contextlib.asynccontextmanager
    async def nested_session():
        yield _NestedSession(db)

    monkeypatch.setattr(pr, "AsyncSessionLocal", session)
    monkeypatch.setattr("app.services.execution_engine.AsyncSessionLocal", session)
    monkeypatch.setattr("app.core.database.AsyncSessionLocal", nested_session)

    pool = _InlinePool()

    async def get_pool():
        return pool

    monkeypatch.setattr(qs, "get_arq_pool", get_pool)
    monkeypatch.setattr(settings, "shared_pool_reserve", 0)
    monkeypatch.setattr(executor, "_trusted_executor", InProcessTrustedExecutor())
    monkeypatch.setattr(executor, "_trusted_executor_resolved", True)
    return pool


@pytest.fixture
def token_endpoint(monkeypatch):
    """The provider's token endpoint: refreshes B's token, once per call."""
    calls: list[dict] = []
    state = {"fail": False}

    async def post(token_url, data, client_id, client_secret, client_auth_method,
                   response_paths=None, raise_unavailable=False):
        calls.append(dict(data))
        if state["fail"] == "down" and raise_unavailable:
            raise TokenEndpointUnavailable("HTTP 503")
        if state["fail"]:
            return None
        return {"access_token": REFRESHED_B, "expires_in": 3600, "refresh_token": "rotated"}

    async def client_secret(db, name, user_id):
        return "client-secret"

    monkeypatch.setattr(connector_service, "_post_token_request", post)
    monkeypatch.setattr(connector_service, "_resolve_secret_value", client_secret)
    return types.SimpleNamespace(calls=calls, state=state)


async def _user(db: AsyncSession) -> User:
    user = User(email=f"u-{uuid.uuid4().hex[:8]}@example.com")
    db.add(user)
    await db.flush()
    return user


async def _connector(db, owner, auth_type="oauth2_authorization_code") -> Connector:
    auth = {"type": auth_type, "secret": "MAIL_CLIENT_SECRET"}
    if auth_type == "oauth2_authorization_code":
        auth.update(token_url="https://auth.example.test/token", client_id="cid",
                    authorize_url="https://auth.example.test/authorize")
    connector = Connector(
        user_id=owner.id, namespace="tok", name=f"mail-{uuid.uuid4().hex[:6]}",
        base_url="https://mail.example.test", auth=auth, operations=[],
    )
    db.add(connector)
    await db.flush()
    return connector


async def _token(db, connector, user, access, *, expires_in=3600, refresh=None):
    db.add(ConnectorOAuthToken(
        connector_id=connector.id,
        user_id=user.id,
        encrypted_access_token=encryption_service.encrypt(access),
        encrypted_refresh_token=encryption_service.encrypt(refresh) if refresh else None,
        expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
    ))
    await db.flush()


async def _function(db, owner, *, shared_pool=True) -> Function:
    fn = Function(
        user_id=owner.id, namespace="tok", name=f"reader-{uuid.uuid4().hex[:6]}",
        code=READER_CODE, input_schema={}, output_schema={}, is_active=True,
        shared_pool=shared_pool,
    )
    db.add(fn)
    await db.flush()
    return fn


async def _pipeline(db, owner, fn, connector=None) -> Pipeline:
    step = {"name": "read", "type": "function", "function": f"tok/{fn.name}"}
    pipeline = Pipeline(
        user_id=owner.id, namespace="tok", name=f"p-{uuid.uuid4().hex[:6]}",
        steps=[step],
        per_user={"connector": f"tok/{connector.name}"} if connector else None,
    )
    db.add(pipeline)
    await db.flush()
    return pipeline


async def _run(db, pipeline, user, run_input=None):
    outcome = await pr.run_pipeline(
        str(pipeline.id), run_input or {}, trigger_type="MANUAL", trigger_id="t",
        user_id=str(user.id), user_token="sinas-jwt", sync=True,
    )
    return outcome


@pytest.fixture
async def world(db, env):
    """Users A and B connected to an OAuth connector (B's token expired),
    user C not connected, and a perUser pipeline whose function reads it."""
    a, b, c = await _user(db), await _user(db), await _user(db)
    connector = await _connector(db, a)
    await _token(db, connector, a, TOKEN_A)
    await _token(db, connector, b, TOKEN_B, expires_in=-60, refresh=REFRESH_B)
    fn = await _function(db, a)
    pipeline = await _pipeline(db, a, fn, connector)
    return types.SimpleNamespace(a=a, b=b, c=c, connector=connector, fn=fn, pipeline=pipeline)


# ---------------------------------------------------------------------------


async def test_each_user_gets_only_their_own_token(db, world, token_endpoint):
    run_a = await _run(db, world.pipeline, world.a)
    run_b = await _run(db, world.pipeline, world.b)

    assert run_a["status"] == "succeeded", run_a
    assert run_a["output"]["token"] == _digest(TOKEN_A)
    assert run_a["output"]["user"] == str(world.a.id)
    assert run_a["output"]["connector"] == f"tok/{world.connector.name}"
    assert run_a["output"]["keys"] == ["access_token", "connector", "expires_at"]

    assert run_b["status"] == "succeeded", run_b
    assert run_b["output"]["token"] == _digest(REFRESHED_B)
    assert run_b["output"]["token"] not in (_digest(TOKEN_A), _digest(TOKEN_B))


async def test_expired_token_is_refreshed_before_the_function_runs(db, world, token_endpoint):
    run = await _run(db, world.pipeline, world.b)

    assert run["status"] == "succeeded", run
    assert token_endpoint.calls == [{"grant_type": "refresh_token", "refresh_token": REFRESH_B}]
    assert run["output"]["token"] == _digest(REFRESHED_B)
    # The new expiry, not the stale one the expired row had.
    expires_at = datetime.fromisoformat(run["output"]["expires_at"])
    assert expires_at > datetime.now(UTC) + timedelta(minutes=50)

    # A second run uses the stored token: no second refresh.
    again = await _run(db, world.pipeline, world.b)
    assert again["output"]["token"] == _digest(REFRESHED_B)
    assert len(token_endpoint.calls) == 1


async def test_user_without_a_token_fails_the_step_with_connector_auth(db, world, token_endpoint):
    run = await _run(db, world.pipeline, world.c)

    assert run["status"] == "failed"
    step = run["steps"][0]
    assert step["errorCode"] == "connector_auth"
    assert f"tok/{world.connector.name}" in step["error"]
    assert "Reconnect the connector" in step["error"]

    execution = (await db.execute(
        select(Execution).where(Execution.execution_id == step["executionId"])
    )).scalar_one()
    await db.refresh(execution)
    assert execution.status == ExecutionStatus.FAILED  # final: not retried


async def test_failed_refresh_fails_the_step_with_connector_auth(db, world, token_endpoint):
    token_endpoint.state["fail"] = True
    run = await _run(db, world.pipeline, world.b)

    assert run["status"] == "failed"
    assert run["steps"][0]["errorCode"] == "connector_auth"
    assert len(token_endpoint.calls) == 1


async def test_token_endpoint_outage_fails_the_step_as_transient(db, world, token_endpoint):
    """The refresh got no answer (503): an outage, not a refused credential.
    The step fails with upstream_unreachable, as a connector step would, so it
    is retried and the user backs off instead of counting toward a stop."""
    token_endpoint.state["fail"] = "down"
    run = await _run(db, world.pipeline, world.b)

    assert run["status"] == "failed"
    step = run["steps"][0]
    assert step["errorCode"] == pr.UPSTREAM_UNREACHABLE_CODE
    assert "did not answer" in step["error"]
    assert pr.classify_failure(step["error"], step["errorCode"]) == pr.FAILURE_TRANSIENT


async def test_shared_pipeline_gets_no_token(db, world, token_endpoint):
    pipeline = await _pipeline(db, world.a, world.fn, connector=None)
    run = await _run(db, pipeline, world.a)

    assert run["status"] == "succeeded", run
    assert run["output"]["token"] is None


async def test_non_oauth_per_user_connector_gets_no_token(db, world, token_endpoint):
    bearer = await _connector(db, world.a, auth_type="bearer")
    pipeline = await _pipeline(db, world.a, world.fn, bearer)
    run = await _run(db, pipeline, world.a)

    assert run["status"] == "succeeded", run
    assert run["output"]["token"] is None


async def test_sandboxed_function_gets_no_token(db, world, token_endpoint, monkeypatch):
    calls = []

    class Sandbox:
        async def execute(self, **kwargs):
            calls.append(kwargs)
            return ExecutionResult(ResultStatus.COMPLETED, result={"ok": True}, duration_ms=1)

    monkeypatch.setattr(executor, "_sandbox_executor", Sandbox())
    monkeypatch.setattr(executor, "_sandbox_executor_resolved", True)
    fn = await _function(db, world.a, shared_pool=False)
    pipeline = await _pipeline(db, world.a, fn, world.connector)
    run = await _run(db, pipeline, world.a)

    assert run["status"] == "succeeded", run
    assert len(calls) == 1
    assert "extra_context" not in calls[0]
    assert TOKEN_A not in json.dumps(calls[0], default=str)


async def test_token_is_never_stored_queued_or_logged(
    db, world, env, token_endpoint, caplog, capfd
):
    caplog.set_level(logging.DEBUG)
    runs = [
        await _run(db, world.pipeline, world.a),
        await _run(db, world.pipeline, world.b),  # refresh
        await _run(db, world.pipeline, world.c),  # no token
    ]
    assert [r["status"] for r in runs] == ["succeeded", "succeeded", "failed"]

    # The queue jobs (the Redis job payloads): one per run.
    assert len(env.jobs) == 3
    places = {"queue jobs": json.dumps(env.jobs, default=str)}

    rows = (await db.execute(select(PipelineRun).where(
        PipelineRun.pipeline_id == world.pipeline.id
    ))).scalars().all()
    assert len(rows) == 3
    for row in rows:
        await db.refresh(row)
    places["pipeline_runs"] = json.dumps([
        {c.name: getattr(r, c.name) for c in PipelineRun.__table__.columns} for r in rows
    ], default=str)

    executions = (await db.execute(
        select(Execution).where(Execution.user_id.in_([world.a.id, world.b.id, world.c.id]))
    )).scalars().all()
    assert len(executions) == 3
    for e in executions:
        await db.refresh(e)
    places["executions"] = json.dumps([
        {c.name: getattr(e, c.name) for c in Execution.__table__.columns} for e in executions
    ], default=str)

    places["run outcomes"] = json.dumps(runs, default=str)

    from app.core.redis import get_redis

    redis = await get_redis()
    dump = []
    for key in await redis.keys("*"):
        kind = await redis.type(key)
        if kind == "string":
            dump.append(await redis.get(key))
        elif kind == "list":
            dump.extend(await redis.lrange(key, 0, -1))
        elif kind == "hash":
            dump.append(json.dumps(await redis.hgetall(key)))
        elif kind == "zset":
            dump.extend(await redis.zrange(key, 0, -1))
        dump.append(key)
    places["redis"] = "\n".join(str(d) for d in dump)

    out, err = capfd.readouterr()
    places["logs"] = caplog.text + out + err

    for place, text in places.items():
        for secret in SECRETS:
            assert secret not in text, f"a token leaked into {place}"


async def test_queue_job_carries_no_token(db, world, env, token_endpoint):
    await _run(db, world.pipeline, world.a)

    assert len(env.jobs) == 1
    job = env.jobs[0]
    assert job["trigger_type"] == "PIPELINE"
    assert "connector_token" not in job
    for secret in SECRETS:
        assert secret not in json.dumps(job, default=str)


# ---------------------------------------------------------------------------
# function_connector_token: what decides whether a function gets a token
# ---------------------------------------------------------------------------


async def _run_row(db, pipeline, user, status="running") -> PipelineRun:
    row = PipelineRun(
        pipeline_id=pipeline.id, run_id=str(uuid.uuid4()), user_id=user.id,
        trigger_type="MANUAL", status=status, steps=[],
        started_at=datetime.now(UTC),
    )
    db.add(row)
    await db.flush()
    return row


async def test_a_run_only_yields_its_own_users_token(db, world):
    run = await _run_row(db, world.pipeline, world.a)

    got = await pr.function_connector_token(db, run_id=run.run_id, user_id=str(world.a.id))
    assert got["access_token"] == TOKEN_A
    # Asked as another user (a forged or mixed-up job): nothing.
    assert await pr.function_connector_token(
        db, run_id=run.run_id, user_id=str(world.b.id)
    ) is None


async def test_a_finished_run_yields_no_token(db, world):
    run = await _run_row(db, world.pipeline, world.a, status="succeeded")
    assert await pr.function_connector_token(
        db, run_id=run.run_id, user_id=str(world.a.id)
    ) is None


async def test_an_unknown_run_or_inactive_connector_yields_no_token(db, world):
    assert await pr.function_connector_token(
        db, run_id="no-such-run", user_id=str(world.a.id)
    ) is None
    run = await _run_row(db, world.pipeline, world.a)
    world.connector.is_active = False
    await db.flush()
    assert await pr.function_connector_token(
        db, run_id=run.run_id, user_id=str(world.a.id)
    ) is None


# A missing or unrefreshable token is not something a retry fixes: a step with
# retry.maxAttempts > 1 fails on the first connector_auth, with no second
# execution, no second refresh and no backoff wait.

async def test_a_retried_function_step_fails_once_on_connector_auth(db, world, token_endpoint):
    world.pipeline.steps = [{**world.pipeline.steps[0], "retry": {"maxAttempts": 3, "backoff": "linear"}}]
    await db.flush()
    token_endpoint.state["fail"] = True
    run = await _run(db, world.pipeline, world.b)

    assert run["status"] == "failed"
    assert run["steps"][0]["errorCode"] == "connector_auth"
    assert len(token_endpoint.calls) == 1  # one refresh, not three
    executions = (await db.execute(
        select(Execution).where(Execution.function_name == world.fn.name)
    )).scalars().all()  # fmt: skip
    assert len(executions) == 1


async def test_a_retried_connector_step_fails_once_on_connector_auth(db, world, monkeypatch):
    from app.services.connector_service import ConnectorAuthError

    calls = []

    async def refuse(**kwargs):
        calls.append(kwargs["operation_name"])
        raise ConnectorAuthError("no usable token for this connector")

    monkeypatch.setattr(connector_service, "execute_operation", refuse)
    world.pipeline.steps = [{
        "name": "read", "type": "connector", "connector": f"tok/{world.connector.name}",
        "operation": "list", "retry": {"maxAttempts": 3, "backoff": "linear"},
    }]  # fmt: skip
    await db.flush()
    run = await _run(db, world.pipeline, world.c)

    assert run["status"] == "failed"
    assert run["steps"][0]["errorCode"] == "connector_auth"
    assert calls == ["list"]
