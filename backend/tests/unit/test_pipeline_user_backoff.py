"""perUser failure policy: back off on transient failures, disable on auth.

`perUser.disableAfterFailures` used to skip a user for good after N
consecutive failures, until they re-credentialed. A short outage (a laptop
asleep, the network gone for a while) then stopped polling for that user
permanently. Now, past the threshold:

- a failure that is the user's credential being rejected (401/403, a revoked
  or missing token) still disables the user until they re-credential;
- anything else backs off (15 min, 1 h, then 6 h) and clears on the first
  success.

These tests drive real runs (run_pipeline with a connector step whose HTTP
call is faked) and the fan-out (enumerate_connected_users), with the clock
moved forward instead of waited for.
"""
import contextlib
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import encryption_service
from app.models import Pipeline
from app.models.connector import Connector
from app.models.pipeline import PipelineCursor, PipelineRun
from app.models.secret import Secret
from app.services import pipeline_runner as pr
from tests.conftest import auth_headers

THRESHOLD = 3
# What a function step's error looked like when the network was down.
INCIDENT_ERROR = (
    "Step 'directory': Function acme/directory failed: "
    "Function execution failed: users.list: ConnectionError"
)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error,code",
    [
        (INCIDENT_ERROR, None),
        ("Step 'poll': Function acme/poll failed: notifications: ConnectionError", None),
        ("Function acme/x failed: ReadTimeout: timed out", None),
        ("Function acme/x failed: [Errno 8] nodename nor servname provided, or not known", None),
        ("Function acme/x failed: HTTP 503 Service Unavailable", None),
        ("Function acme/x failed: 429 Too Many Requests", None),
        ("Run timed out after 120s while executing step 'fetch'", None),
        ("Internal pipeline error: connection refused", None),
        ("Connector a/b/list returned 502: bad gateway", pr.UPSTREAM_STATUS_CODE),
        ("Connector a/b/list request failed: ConnectError: All connection attempts failed",
         pr.UPSTREAM_UNREACHABLE_CODE),
        # A rate limit that came as a 403 is not the credential.
        ("Connector a/b/list returned 403: API rate limit exceeded", pr.AUTH_FAILED_CODE),
        # The model provider's key: re-crediting the connector would not fix it.
        ("Agent a/b failed: provider_auth_failed: unauthorized", "provider_auth_failed"),
        # Mentions of 401/403 that aren't a status.
        ("Function acme/x failed: item 4031 not found", None),
    ],
)
def test_transient_failures(error, code):
    assert pr.classify_failure(error, code) == pr.FAILURE_TRANSIENT


@pytest.mark.parametrize(
    "error,code",
    [
        ("Connector a/b/list returned 401: {'error': 'invalid_token'}", pr.AUTH_FAILED_CODE),
        ("This connector is not connected for your account", pr.AUTH_FAILED_CODE),
        ("Function acme/x failed: users.list: invalid_auth", None),
        ("Function acme/x failed: GitHub API: 401 Bad credentials", None),
        ("Function acme/x failed: status_code=403", None),
        ("Function acme/x failed: HTTP 401", None),
        ("Function acme/x failed: token_revoked", None),
        ("Function acme/x failed: Unauthorized", None),
        ("Function acme/x failed: invalid_grant: refresh token expired", None),
    ],
)
def test_auth_failures(error, code):
    assert pr.classify_failure(error, code) == pr.FAILURE_AUTH


def test_backoff_schedule_grows_then_caps():
    delays = [pr.user_backoff_delay(n, THRESHOLD) for n in range(THRESHOLD, THRESHOLD + 5)]
    assert delays == [
        timedelta(minutes=15), timedelta(hours=1), timedelta(hours=6),
        timedelta(hours=6), timedelta(hours=6),
    ]


# ---------------------------------------------------------------------------
# Runs and fan-out
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self):
        self.now = datetime.now(timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(pr, "_now", c)
    return c


@pytest.fixture
def runner_db(db: AsyncSession, monkeypatch):
    """Every AsyncSessionLocal() in the runner is the test's session."""

    @contextlib.asynccontextmanager
    async def fake_session():
        yield db

    monkeypatch.setattr(pr, "AsyncSessionLocal", fake_session)
    return db


@pytest.fixture
async def setup(runner_db: AsyncSession, test_user):
    """A perUser pipeline over a bearer connector; test_user holds the
    private secret, so the fan-out enumerates them."""
    db = runner_db
    suffix = uuid.uuid4().hex[:8]
    secret_name = f"tok-{suffix}"
    connector = Connector(
        user_id=test_user.id, namespace="t", name=f"api-{suffix}",
        base_url="https://api.example.invalid",
        auth={"type": "bearer", "secret": secret_name},
        operations=[{"name": "list", "method": "GET", "path": "/items"}],
    )
    db.add(connector)
    db.add(Secret(
        user_id=test_user.id, name=secret_name, visibility="private",
        encrypted_value=encryption_service.encrypt("user-token"),
    ))
    pipeline = Pipeline(
        user_id=test_user.id, namespace="t", name=f"poll-{suffix}",
        concurrency="parallel",
        per_user={"connector": f"t/{connector.name}", "disableAfterFailures": THRESHOLD},
        steps=[{"name": "fetch", "type": "connector",
                "connector": f"t/{connector.name}", "operation": "list"}],
    )
    db.add(pipeline)
    await db.flush()
    return {"pipeline": pipeline, "user": test_user, "secret_name": secret_name,
            "pipeline_id": pipeline.id}


class _FakeConnector:
    """Stands in for connector_service.execute_operation."""

    def __init__(self):
        self.outcome = "down"

    async def __call__(self, **kwargs):
        if self.outcome == "down":
            raise httpx.ConnectError("All connection attempts failed")
        if self.outcome == "unauthorized":
            return {"status_code": 401, "body": {"error": "invalid_token"}, "elapsed_ms": 1}
        if self.outcome == "rate_limited":
            return {"status_code": 403, "body": {"message": "API rate limit exceeded"}, "elapsed_ms": 1}
        return {"status_code": 200, "body": {"items": []}, "elapsed_ms": 1}


@pytest.fixture
def api(monkeypatch):
    from app.services.connector_service import connector_service

    fake = _FakeConnector()
    monkeypatch.setattr(connector_service, "execute_operation", fake)
    return fake


async def _run(setup) -> dict:
    return await pr.run_pipeline(
        str(setup["pipeline_id"]), {}, trigger_type="SCHEDULE", trigger_id="test",
        user_id=str(setup["user"].id), user_token="t", run_id=str(uuid.uuid4()),
    )


async def _cursor(db, setup) -> PipelineCursor:
    row = (await db.execute(select(PipelineCursor).where(
        PipelineCursor.pipeline_id == setup["pipeline_id"],
        PipelineCursor.user_id == setup["user"].id,
    ))).scalar_one()
    await db.refresh(row)
    return row


async def _fanned_out(db, setup) -> bool:
    pipeline = (await db.execute(
        select(Pipeline).where(Pipeline.id == setup["pipeline_id"])
    )).scalar_one()
    return str(setup["user"].id) in await pr.enumerate_connected_users(db, pipeline)


async def test_transient_burst_backs_off_and_recovers_by_itself(runner_db, setup, api, clock):
    db = runner_db
    for _ in range(THRESHOLD):
        assert await _fanned_out(db, setup)
        outcome = await _run(setup)
        assert outcome["status"] == "failed"
        # A connection error is a step failure now, with a code, not an internal error.
        assert "request failed: ConnectError" in outcome["error"]
        assert outcome["steps"][0]["errorCode"] == pr.UPSTREAM_UNREACHABLE_CODE

    row = await _cursor(db, setup)
    assert row.consecutive_failures == THRESHOLD
    assert row.failure_kind == pr.FAILURE_TRANSIENT
    assert row.retry_after == clock.now + timedelta(minutes=15)
    assert pr.user_failure_state(row, THRESHOLD) == pr.USER_STATE_BACKING_OFF

    # Skipped while backing off, due once the wait is over.
    clock.advance(minutes=14)
    assert not await _fanned_out(db, setup)
    clock.advance(minutes=2)
    assert await _fanned_out(db, setup)

    # Still down: the next wait is longer.
    await _run(setup)
    row = await _cursor(db, setup)
    assert row.retry_after == clock.now + timedelta(hours=1)
    clock.advance(minutes=59)
    assert not await _fanned_out(db, setup)
    clock.advance(minutes=2)
    assert await _fanned_out(db, setup)

    # The network is back: the first success clears everything.
    api.outcome = "ok"
    assert (await _run(setup))["status"] == "succeeded"
    row = await _cursor(db, setup)
    assert (row.consecutive_failures, row.failure_kind, row.retry_after, row.last_error) == (
        0, None, None, None
    )
    assert pr.user_failure_state(row, THRESHOLD) == pr.USER_STATE_OK
    assert await _fanned_out(db, setup)


async def test_auth_failure_stays_disabled_until_recredential(runner_db, setup, api, clock):
    db = runner_db
    api.outcome = "unauthorized"
    for _ in range(THRESHOLD):
        outcome = await _run(setup)
        assert outcome["steps"][0]["errorCode"] == pr.AUTH_FAILED_CODE

    row = await _cursor(db, setup)
    assert row.failure_kind == pr.FAILURE_AUTH
    assert row.retry_after is None
    assert pr.user_failure_state(row, THRESHOLD) == pr.USER_STATE_DISABLED

    # No amount of waiting brings a rejected credential back.
    for hours in (1, 7, 48):
        clock.advance(hours=hours)
        assert not await _fanned_out(db, setup)

    # The user re-saves their secret: the re-credential hook clears the state.
    await pr.reset_user_failure_state(db, str(setup["user"].id), secret_name=setup["secret_name"])
    row = await _cursor(db, setup)
    assert (row.consecutive_failures, row.failure_kind, row.retry_after) == (0, None, None)
    assert await _fanned_out(db, setup)


async def test_auth_failure_during_backoff_disables(runner_db, setup, api, clock):
    """Backing off from an outage, then the retry finds the token revoked."""
    db = runner_db
    for _ in range(THRESHOLD):
        await _run(setup)
    clock.advance(minutes=16)
    api.outcome = "unauthorized"
    await _run(setup)
    row = await _cursor(db, setup)
    assert pr.user_failure_state(row, THRESHOLD) == pr.USER_STATE_DISABLED
    clock.advance(hours=24)
    assert not await _fanned_out(db, setup)


async def test_rate_limit_403_backs_off(runner_db, setup, api, clock):
    """A 403 that is a rate limit (GitHub answers some that way) is no
    credential refusal: it keeps the step's retries and backs off."""
    db = runner_db
    api.outcome = "rate_limited"
    for _ in range(THRESHOLD):
        outcome = await _run(setup)
        assert outcome["steps"][0]["errorCode"] == pr.UPSTREAM_STATUS_CODE
    row = await _cursor(db, setup)
    assert pr.user_failure_state(row, THRESHOLD) == pr.USER_STATE_BACKING_OFF


async def test_failures_below_threshold_still_run(runner_db, setup, api, clock):
    db = runner_db
    for _ in range(THRESHOLD - 1):
        await _run(setup)
    row = await _cursor(db, setup)
    assert pr.user_failure_state(row, THRESHOLD) == pr.USER_STATE_FAILING
    assert row.retry_after is None
    assert await _fanned_out(db, setup)


async def test_user_skipped_under_the_old_rule_runs_again(runner_db, setup, clock):
    """A row written before failures were classified (no kind, no retry
    time), past the threshold: due on the next fire, not stuck."""
    db = runner_db
    db.add(PipelineCursor(
        pipeline_id=setup["pipeline_id"], user_id=setup["user"].id,
        consecutive_failures=10, last_error=INCIDENT_ERROR,
    ))
    await db.flush()
    assert await _fanned_out(db, setup)


async def test_api_lists_state_and_resets(runner_db, setup, api, clock, client, admin_user):
    db = runner_db
    api.outcome = "unauthorized"
    for _ in range(THRESHOLD):
        await _run(setup)
    p = setup["pipeline"]
    base = f"/pipelines/{p.namespace}/{p.name}/users"

    resp = await client.get(base, params={"failing": "true"}, headers=auth_headers(admin_user))
    assert resp.status_code == 200, resp.text
    (state,) = resp.json()
    assert state["user_id"] == str(setup["user"].id)
    assert state["user_email"] == setup["user"].email
    assert state["state"] == "disabled"
    assert state["consecutive_failures"] == THRESHOLD
    assert "returned 401" in state["last_error"]

    resp = await client.post(f"{base}/{setup['user'].id}/reset", headers=auth_headers(admin_user))
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "ok"
    assert await _fanned_out(db, setup)

    resp = await client.post(f"{base}/{uuid.uuid4()}/reset", headers=auth_headers(admin_user))
    assert resp.status_code == 404


async def test_run_records_keep_the_failure(runner_db, setup, api, clock):
    """The run history shows each failed run with its error (the console's
    Recent runs), alongside the per-user state."""
    db = runner_db
    for _ in range(THRESHOLD):
        await _run(setup)
    runs = (await db.execute(select(PipelineRun).where(
        PipelineRun.pipeline_id == setup["pipeline_id"]
    ))).scalars().all()
    assert len(runs) == THRESHOLD
    assert all(r.status == "failed" and "ConnectError" in r.error for r in runs)
