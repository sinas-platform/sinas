"""perUser failure policy: transient failures back off, auth/config ones count.

`perUser.disableAfterFailures` used to skip a user for good after N failures
in a row, whatever they were, until they re-credentialed. A short outage (a
laptop asleep, the network gone for ten minutes) then stopped polling for
that user permanently. Now each failed run is classed:

- auth (the credential was refused) and config (the setup is wrong) count
  toward the threshold; reaching it disables the user until they
  re-credential, the pipeline changes (config), or someone resets them;
- transient (connection errors, timeouts, DNS, 429, 5xx, anything
  unrecognised) never counts: the user's scheduled runs back off 1, 2, 4 ...
  minutes, at most an hour, and the first success clears it.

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
from app.models.user import Role, RolePermission, UserRole
from app.services import pipeline_runner as pr
from app.services.connector_service import (
    AUTH_UNAVAILABLE,
    ConnectorAuthError,
    TokenEndpointUnavailable,
    connector_service,
)
from tests.conftest import auth_headers

THRESHOLD = 3
# What the function steps' errors looked like when the network was down.
INCIDENT_ERRORS = [
    "Step 'directory': Function acme/directory failed: "
    "Function execution failed: users.list: ConnectionError",
    "Step 'poll': Function acme/poll failed: Function execution failed: auth.test: ConnectionError",
]


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error,code",
    [
        *[(e, None) for e in INCIDENT_ERRORS],
        ("Function acme/x failed: ReadTimeout: timed out", None),
        ("Function acme/x failed: [Errno 8] nodename nor servname provided, or not known", None),
        ("Function acme/x failed: HTTP 503 Service Unavailable", None),
        ("Function acme/x failed: 429 Too Many Requests", None),
        ("Function acme/x failed: KeyError: 'items'", None),  # unrecognised: transient
        ("Run timed out after 120s while executing step 'fetch'", None),
        ("Internal pipeline error: connection refused", None),
        ("Connector a/b/list returned 502: bad gateway", pr.UPSTREAM_STATUS_CODE),
        ("Connector a/b/list request failed: ConnectError: All connection attempts failed",
         pr.UPSTREAM_UNREACHABLE_CODE),
        # A rate limit that came as a 403 is not the credential.
        ("Connector a/b/list returned 403: API rate limit exceeded", pr.AUTH_FAILED_CODE),
        ("Agent a/b failed: rate_limited", "rate_limited"),
        ("Agent a/b failed: provider_unavailable", "provider_unavailable"),
        # Mentions of 401/403 that aren't a status.
        ("Function acme/x failed: item 4031 not found", None),
        # A function saying so outright, even in auth-sounding words.
        ("Function acme/x failed: [sinas:transient] upstream said unauthorized while degraded", None),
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
        ("Function acme/x failed: [sinas:auth] the account was disconnected", None),
    ],
)
def test_auth_failures(error, code):
    assert pr.classify_failure(error, code) == pr.FAILURE_AUTH


@pytest.mark.parametrize(
    "error,code",
    [
        ("Connector 't/x' not found or inactive", pr.CONFIG_ERROR_CODE),
        ("Step 'fetch': input mapping failed: bad path", pr.CONFIG_ERROR_CODE),
        ("Agent a/b failed: provider_not_configured", "provider_not_configured"),
        # The model provider's key: a setup problem, not the user's credential.
        ("Agent a/b failed: provider_auth_failed: unauthorized", "provider_auth_failed"),
        ("Function acme/x failed: [sinas:config] no channel configured", None),
    ],
)
def test_config_failures(error, code):
    assert pr.classify_failure(error, code) == pr.FAILURE_CONFIG


def test_transient_backoff_doubles_up_to_an_hour():
    delays = [pr.transient_backoff_delay(n) for n in range(1, 10)]
    assert delays == [timedelta(minutes=m) for m in (1, 2, 4, 8, 16, 32, 60, 60, 60)]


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
async def setup(runner_db: AsyncSession, test_user, admin_user):
    """A perUser pipeline an admin owns, over a bearer connector; test_user
    holds the private secret, so the fan-out enumerates them, and has the
    default member access to pipelines (read:own, run:own)."""
    db = runner_db
    suffix = uuid.uuid4().hex[:8]
    secret_name = f"tok-{suffix}"
    connector = Connector(
        user_id=admin_user.id, namespace="t", name=f"api-{suffix}",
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
        user_id=admin_user.id, namespace="t", name=f"poll-{suffix}",
        concurrency="parallel",
        per_user={"connector": f"t/{connector.name}", "disableAfterFailures": THRESHOLD},
        steps=[{"name": "fetch", "type": "connector",
                "connector": f"t/{connector.name}", "operation": "list"}],
    )
    db.add(pipeline)
    member = Role(name=f"member-{suffix}", description="pipeline member")
    db.add(member)
    await db.flush()
    for key in ("sinas.pipelines/*/*.read:own", "sinas.pipelines/*/*.run:own"):
        db.add(RolePermission(role_id=member.id, permission_key=key, permission_value=True))
    db.add(UserRole(role_id=member.id, user_id=test_user.id, active=True))
    await db.flush()
    return {"pipeline": pipeline, "user": test_user, "admin": admin_user,
            "secret_name": secret_name, "pipeline_id": pipeline.id}


class _FakeConnector:
    """Stands in for connector_service.execute_operation."""

    def __init__(self):
        self.outcome = "down"

    async def __call__(self, **kwargs):
        if self.outcome == "down":
            raise httpx.ConnectError("All connection attempts failed")
        if self.outcome == "token_endpoint_down":
            raise ConnectorAuthError("token endpoint down", kind=AUTH_UNAVAILABLE)
        if self.outcome == "unauthorized":
            return {"status_code": 401, "body": {"error": "invalid_token"}, "elapsed_ms": 1}
        if self.outcome == "rate_limited":
            return {"status_code": 403, "body": {"message": "API rate limit exceeded"}, "elapsed_ms": 1}
        if self.outcome == "no_operation":
            raise ValueError("Operation 'list' not found on connector")
        return {"status_code": 200, "body": {"items": []}, "elapsed_ms": 1}


@pytest.fixture
def api(monkeypatch):
    fake = _FakeConnector()
    monkeypatch.setattr(connector_service, "execute_operation", fake)
    return fake


async def _run(setup, trigger: str = "SCHEDULE") -> dict:
    return await pr.run_pipeline(
        str(setup["pipeline_id"]), {}, trigger_type=trigger, trigger_id="test",
        user_id=str(setup["user"].id), user_token="t", run_id=str(uuid.uuid4()),
    )


async def _cursor(db, setup) -> PipelineCursor:
    row = (await db.execute(select(PipelineCursor).where(
        PipelineCursor.pipeline_id == setup["pipeline_id"],
        PipelineCursor.user_id == setup["user"].id,
    ))).scalar_one()
    await db.refresh(row)
    return row


async def _fanned_out(db, setup, *, scheduled: bool = True) -> bool:
    pipeline = (await db.execute(
        select(Pipeline).where(Pipeline.id == setup["pipeline_id"])
    )).scalar_one()
    users = await pr.enumerate_connected_users(db, pipeline, honor_backoff=scheduled)
    return str(setup["user"].id) in users


def _state(row, now=None) -> str:
    return pr.user_failure_state(row, THRESHOLD, now)


async def test_transient_burst_backs_off_and_recovers_by_itself(runner_db, setup, api, clock):
    """The 26 Dec case: ten minutes of connection errors on a minute poll."""
    db = runner_db
    waits = []
    for _ in range(10):
        assert await _fanned_out(db, setup)
        outcome = await _run(setup)
        assert outcome["status"] == "failed"
        # A connection error is a step failure, with a code, not an internal error.
        assert "request failed: ConnectError" in outcome["error"]
        assert outcome["steps"][0]["errorCode"] == pr.UPSTREAM_UNREACHABLE_CODE
        row = await _cursor(db, setup)
        waits.append(row.retry_after - clock.now)
        assert _state(row, clock.now) == pr.USER_STATE_BACKING_OFF
        # Not due before the wait is over; due right after.
        clock.advance(seconds=waits[-1].total_seconds() - 1)
        assert not await _fanned_out(db, setup)
        clock.advance(seconds=2)

    assert waits == [timedelta(minutes=m) for m in (1, 2, 4, 8, 16, 32, 60, 60, 60, 60)]
    row = await _cursor(db, setup)
    assert row.consecutive_failures == 10
    assert row.permanent_failures == 0  # well past the threshold of 3, and never disabled
    assert row.failure_kind == pr.FAILURE_TRANSIENT
    assert row.disabled_at is None and row.failing_since is not None

    # The network is back: the first success clears everything.
    api.outcome = "ok"
    assert (await _run(setup))["status"] == "succeeded"
    row = await _cursor(db, setup)
    assert (
        row.consecutive_failures, row.permanent_failures, row.failure_kind,
        row.retry_after, row.last_error, row.failing_since,
    ) == (0, 0, None, None, None, None)
    assert _state(row) == pr.USER_STATE_OK
    assert await _fanned_out(db, setup)


async def test_event_fires_run_while_backing_off(runner_db, setup, api, clock):
    """Only a scheduled poll waits out the backoff; a webhook or manual
    fan-out carries an event, so it still runs for the user."""
    db = runner_db
    await _run(setup)
    assert not await _fanned_out(db, setup, scheduled=True)
    assert await _fanned_out(db, setup, scheduled=False)


async def test_auth_failure_stays_disabled_until_recredential(runner_db, setup, api, clock):
    db = runner_db
    api.outcome = "unauthorized"
    for _ in range(THRESHOLD):
        assert await _fanned_out(db, setup)  # below the threshold: still runs, no backoff
        outcome = await _run(setup)
        assert outcome["steps"][0]["errorCode"] == pr.AUTH_FAILED_CODE

    row = await _cursor(db, setup)
    assert row.failure_kind == pr.FAILURE_AUTH
    assert row.permanent_failures == THRESHOLD
    assert row.retry_after is None
    assert row.disabled_at == clock.now
    assert _state(row) == pr.USER_STATE_DISABLED

    # No amount of waiting, and no event, brings a refused credential back.
    for hours in (1, 7, 48):
        clock.advance(hours=hours)
        assert not await _fanned_out(db, setup)
        assert not await _fanned_out(db, setup, scheduled=False)

    # The user re-saves their secret: the re-credential hook clears the state.
    await pr.reset_user_failure_state(db, str(setup["user"].id), secret_name=setup["secret_name"])
    row = await _cursor(db, setup)
    assert (row.consecutive_failures, row.permanent_failures, row.disabled_at) == (0, 0, None)
    assert await _fanned_out(db, setup)


async def test_transient_failures_between_auth_failures_dont_count(runner_db, setup, api, clock):
    db = runner_db
    api.outcome = "unauthorized"
    await _run(setup)
    api.outcome = "down"
    for _ in range(5):
        await _run(setup)
        clock.advance(hours=1)
    api.outcome = "unauthorized"
    await _run(setup)
    row = await _cursor(db, setup)
    assert (row.consecutive_failures, row.permanent_failures) == (7, 2)
    assert _state(row) == pr.USER_STATE_FAILING
    assert await _fanned_out(db, setup)


async def test_config_failure_disables_until_the_pipeline_changes(runner_db, setup, api, clock):
    db = runner_db
    api.outcome = "no_operation"
    for _ in range(THRESHOLD):
        outcome = await _run(setup)
        assert outcome["steps"][0]["errorCode"] == pr.CONFIG_ERROR_CODE
    row = await _cursor(db, setup)
    assert (row.failure_kind, _state(row)) == (pr.FAILURE_CONFIG, pr.USER_STATE_DISABLED)

    # Someone fixes the pipeline: config-stopped users run again.
    await pr.reset_config_failures(db, setup["pipeline_id"])
    row = await _cursor(db, setup)
    assert _state(row) == pr.USER_STATE_OK
    assert await _fanned_out(db, setup)


async def test_auth_disabled_users_survive_a_pipeline_change(runner_db, setup, api, clock):
    db = runner_db
    api.outcome = "unauthorized"
    for _ in range(THRESHOLD):
        await _run(setup)
    await pr.reset_config_failures(db, setup["pipeline_id"])
    assert _state(await _cursor(db, setup)) == pr.USER_STATE_DISABLED


async def test_token_endpoint_outage_backs_off(runner_db, setup, api, clock):
    """An OAuth refresh that can't reach the token endpoint is an outage,
    not a refused credential (Greptile P1)."""
    db = runner_db
    api.outcome = "token_endpoint_down"
    for _ in range(THRESHOLD + 2):
        outcome = await _run(setup)
        assert outcome["steps"][0]["errorCode"] == pr.UPSTREAM_UNREACHABLE_CODE
        clock.advance(hours=1)
    row = await _cursor(db, setup)
    assert (row.failure_kind, row.permanent_failures) == (pr.FAILURE_TRANSIENT, 0)
    assert _state(row) != pr.USER_STATE_DISABLED


async def test_rate_limit_403_backs_off(runner_db, setup, api, clock):
    """A 403 that is a rate limit (GitHub answers some that way) is no
    credential refusal: it keeps the step's retries and backs off."""
    db = runner_db
    api.outcome = "rate_limited"
    outcome = await _run(setup)
    assert outcome["steps"][0]["errorCode"] == pr.UPSTREAM_STATUS_CODE
    row = await _cursor(db, setup)
    assert _state(row) == pr.USER_STATE_BACKING_OFF


async def test_user_stopped_under_the_old_rule_runs_again(runner_db, setup, clock):
    """A row written before failures were classed (no permanent count),
    past the threshold: due on the next fire, not stuck."""
    db = runner_db
    db.add(PipelineCursor(
        pipeline_id=setup["pipeline_id"], user_id=setup["user"].id,
        consecutive_failures=10, last_error=INCIDENT_ERRORS[1],
    ))
    await db.flush()
    assert await _fanned_out(db, setup)


async def _pipeline(db, setup) -> Pipeline:
    return (await db.execute(
        select(Pipeline).where(Pipeline.id == setup["pipeline_id"])
    )).scalar_one()


async def test_invalid_run_input_leaves_the_user_alone(runner_db, setup, api, clock):
    """A run whose caller-supplied input fails the inputSchema says nothing
    about the user's credential or the setup: with a threshold of 1, a bad
    manual payload must not stop the user's scheduled runs (Greptile)."""
    db = runner_db
    pipeline = await _pipeline(db, setup)
    pipeline.per_user = {**pipeline.per_user, "disableAfterFailures": 1}
    pipeline.input_schema = {
        "type": "object", "properties": {"since": {"type": "string"}}, "required": ["since"],
    }
    await db.flush()
    api.outcome = "ok"
    outcome = await _run(setup, trigger="MANUAL")
    assert outcome["status"] == "failed"
    assert "Run input validation failed" in outcome["error"]
    row = (await db.execute(select(PipelineCursor).where(
        PipelineCursor.pipeline_id == setup["pipeline_id"],
        PipelineCursor.user_id == setup["user"].id,
    ))).scalar_one_or_none()
    assert row is None or (row.consecutive_failures, row.permanent_failures) == (0, 0)
    assert await _fanned_out(db, setup)
    # The run record still keeps the failure.
    run = (await db.execute(select(PipelineRun).where(
        PipelineRun.pipeline_id == setup["pipeline_id"]
    ))).scalar_one()
    assert run.status == "failed" and "input validation" in run.error


async def test_a_schedules_bad_input_counts_as_config(runner_db, setup, api, clock):
    """A schedule's inputData is part of the setup: if it fails the
    inputSchema, every scheduled run fails the same way, so it counts as a
    config failure and stops the user at the threshold."""
    db = runner_db
    pipeline = await _pipeline(db, setup)
    pipeline.input_schema = {
        "type": "object", "properties": {"since": {"type": "string"}}, "required": ["since"],
    }
    await db.flush()
    api.outcome = "ok"
    for _ in range(THRESHOLD):
        outcome = await _run(setup)  # scheduled
        assert "Run input validation failed" in outcome["error"]
    row = await _cursor(db, setup)
    assert (row.failure_kind, row.permanent_failures) == (pr.FAILURE_CONFIG, THRESHOLD)
    assert _state(row) == pr.USER_STATE_DISABLED
    assert not await _fanned_out(db, setup)


_NEEDS_SINCE = {"type": "object", "properties": {"since": {"type": "string"}}, "required": ["since"]}


async def _stop_by(db, setup, trigger_type: str, trigger_id) -> None:
    """Stop the user: THRESHOLD runs from a schedule or database trigger whose
    input fails the inputSchema."""
    for _ in range(THRESHOLD):
        await pr.run_pipeline(
            str(setup["pipeline_id"]), {}, trigger_type=trigger_type, trigger_id=str(trigger_id),
            user_id=str(setup["user"].id), user_token="t", run_id=str(uuid.uuid4()),
        )
    row = await _cursor(db, setup)
    assert _state(row) == pr.USER_STATE_DISABLED
    assert row.failure_source == pr.setup_input_source(trigger_type, trigger_id)


async def test_fixing_the_schedules_input_lets_the_user_run_again(
    runner_db, setup, api, clock, client
):
    """The schedule, not the pipeline, was wrong: correcting its inputData
    clears the users it stopped (Greptile); a change that leaves what the
    pipeline is given alone (its time) doesn't."""
    db = runner_db
    api.outcome = "ok"
    pipeline = await _pipeline(db, setup)
    pipeline.input_schema = _NEEDS_SINCE
    await db.flush()
    headers, name = auth_headers(setup["admin"]), f"poll-{uuid.uuid4().hex[:8]}"
    resp = await client.post("/api/v1/schedules", json={
        "name": name, "schedule_type": "pipeline", "target_namespace": pipeline.namespace,
        "target_name": pipeline.name, "cron_expression": "*/5 * * * *", "input_data": {},
    }, headers=headers)
    assert resp.status_code == 201, resp.text
    await _stop_by(db, setup, "SCHEDULE", resp.json()["id"])

    resp = await client.patch(
        f"/api/v1/schedules/{name}", json={"cron_expression": "*/10 * * * *"}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    assert _state(await _cursor(db, setup)) == pr.USER_STATE_DISABLED

    resp = await client.patch(
        f"/api/v1/schedules/{name}", json={"input_data": {"since": "2027-01-01"}}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    row = await _cursor(db, setup)
    assert _state(row) == pr.USER_STATE_OK and row.failure_source is None
    assert await _fanned_out(db, setup)


def _trigger_applier(db):
    from app.services.resources.base import ApplyContext
    from app.services.resources.database_triggers import DatabaseTriggerApplier

    ctx = ApplyContext.__new__(ApplyContext)
    ctx.db = db
    return DatabaseTriggerApplier(), ctx


def _trigger_spec(pipeline, name):
    from app.schemas.spec.database_trigger import DatabaseTriggerSpec

    return DatabaseTriggerSpec(
        name=name, connection_name="reporting", table_name=name, poll_column="id",
        target_type="pipeline", target_namespace=pipeline.namespace, target_name=pipeline.name,
    )


async def test_changing_a_database_trigger_lets_the_user_run_again(runner_db, setup, api, clock):
    """A database trigger's change set is setup input too: changing the
    trigger clears the users its input stopped; switching it off or on alone
    doesn't."""
    from app.models.database_trigger import DatabaseTrigger

    db = runner_db
    api.outcome = "ok"
    pipeline = await _pipeline(db, setup)
    pipeline.input_schema = _NEEDS_SINCE
    await db.flush()
    row = DatabaseTrigger(id=uuid.uuid4(), database_connection_id=uuid.uuid4())
    await _stop_by(db, setup, "CDC", row.id)
    applier, ctx = _trigger_applier(db)
    spec = _trigger_spec(pipeline, "orders")

    await applier.write_row(row, spec.model_copy(update={"is_active": False}), ctx, current=spec)
    assert _state(await _cursor(db, setup)) == pr.USER_STATE_DISABLED

    await applier.write_row(row, spec.model_copy(update={"table_name": "orders_v2"}), ctx, current=spec)
    assert _state(await _cursor(db, setup)) == pr.USER_STATE_OK


async def test_changing_one_trigger_leaves_users_another_stopped(runner_db, setup, api, clock):
    """Two triggers feed one pipeline: changing one clears only the users its
    own input stopped, not those the other's input stopped, nor a setup error
    of the pipeline itself (Greptile). A pipeline change clears them all."""
    from app.models.database_trigger import DatabaseTrigger

    db = runner_db
    api.outcome = "ok"
    pipeline = await _pipeline(db, setup)
    pipeline.input_schema = _NEEDS_SINCE
    await db.flush()
    first = DatabaseTrigger(id=uuid.uuid4(), database_connection_id=uuid.uuid4())
    second = DatabaseTrigger(id=uuid.uuid4(), database_connection_id=uuid.uuid4())
    await _stop_by(db, setup, "CDC", second.id)  # the second trigger's input stopped them
    applier, ctx = _trigger_applier(db)
    spec = _trigger_spec(pipeline, "orders")

    await applier.write_row(first, spec.model_copy(update={"table_name": "orders_v2"}), ctx, current=spec)
    row = await _cursor(db, setup)
    assert _state(row) == pr.USER_STATE_DISABLED
    assert row.failure_source == pr.setup_input_source("CDC", second.id)

    # A setup error of the pipeline itself (a missing operation) is its own too.
    await pr.reset_config_failures(db, setup["pipeline_id"])
    (await _pipeline(db, setup)).input_schema = {}
    await db.flush()
    api.outcome = "no_operation"
    for _ in range(THRESHOLD):
        await _run(setup)
    row = await _cursor(db, setup)
    assert (_state(row), row.failure_source) == (pr.USER_STATE_DISABLED, pr.FAILURE_SOURCE_PIPELINE)
    await applier.write_row(second, spec.model_copy(update={"table_name": "orders_v3"}), ctx, current=spec)
    assert _state(await _cursor(db, setup)) == pr.USER_STATE_DISABLED

    # The pipeline changes: every config failure on it is cleared.
    await pr.reset_config_failures(db, setup["pipeline_id"])
    assert _state(await _cursor(db, setup)) == pr.USER_STATE_OK


async def test_a_shared_schedule_with_bad_input_is_deactivated(runner_db, admin_user, clock):
    """A shared (not perUser) pipeline whose schedule input fails the
    inputSchema counts each failure and is deactivated at
    disableAfterFailures, with the error on the pipeline (Greptile)."""
    db = runner_db
    pipeline = Pipeline(
        user_id=admin_user.id, namespace="t", name=f"shared-{uuid.uuid4().hex[:8]}",
        disable_after_failures=2,
        input_schema={
            "type": "object", "properties": {"since": {"type": "string"}}, "required": ["since"],
        },
        steps=[{"name": "noop", "type": "query", "query": "t/none"}],
    )
    db.add(pipeline)
    await db.flush()
    pipeline_id = pipeline.id

    async def run(trigger):
        return await pr.run_pipeline(
            str(pipeline_id), {}, trigger_type=trigger, trigger_id="test",
            user_id=str(admin_user.id), user_token="t", run_id=str(uuid.uuid4()),
        )

    async def current() -> Pipeline:
        row = (await db.execute(select(Pipeline).where(Pipeline.id == pipeline_id))).scalar_one()
        await db.refresh(row)
        return row

    # A bad manual payload is the caller's: it leaves the pipeline alone.
    await run("MANUAL")
    row = await current()
    assert (row.consecutive_failures or 0, row.is_active) == (0, True)

    for expected in (1, 2):
        outcome = await run("SCHEDULE")
        assert "Run input validation failed" in outcome["error"]
        row = await current()
        assert row.consecutive_failures == expected
        assert "Run input validation failed" in (row.error_message or "")
    assert row.is_active is False


async def _set_threshold(db, setup, n) -> None:
    pipeline = await _pipeline(db, setup)
    pipeline.per_user = {**pipeline.per_user, "disableAfterFailures": n}
    await db.flush()


async def test_a_lowered_threshold_dates_the_stop(runner_db, setup, api, clock):
    """Lowering the threshold stops a user no failure recorded a date for:
    the fan-out that first skips them dates the stop (Greptile)."""
    db = runner_db
    api.outcome = "unauthorized"
    for _ in range(2):
        await _run(setup)
    row = await _cursor(db, setup)
    assert (row.permanent_failures, row.disabled_at) == (2, None)

    await _set_threshold(db, setup, 2)
    clock.advance(minutes=5)
    assert not await _fanned_out(db, setup)
    row = await _cursor(db, setup)
    assert row.disabled_at == clock.now
    assert pr.user_failure_state(row, 2) == pr.USER_STATE_DISABLED


async def test_a_raised_threshold_clears_the_stop_date(runner_db, setup, api, clock):
    """Raising the threshold past a stopped user's failures runs them again
    and leaves no stop date behind; stopping them later dates it anew."""
    db = runner_db
    api.outcome = "unauthorized"
    for _ in range(THRESHOLD):
        await _run(setup)
    stopped_at = (await _cursor(db, setup)).disabled_at
    assert stopped_at == clock.now

    await _set_threshold(db, setup, THRESHOLD + 1)
    clock.advance(hours=1)
    assert await _fanned_out(db, setup)
    assert (await _cursor(db, setup)).disabled_at is None

    clock.advance(hours=1)
    await _run(setup)  # the (THRESHOLD + 1)th refusal
    row = await _cursor(db, setup)
    assert row.disabled_at == clock.now != stopped_at


async def test_a_failure_below_a_raised_threshold_drops_an_old_date(runner_db, setup, api, clock):
    """A run not coming through the fan-out (manual, webhook) also drops a
    stop date a raised threshold left."""
    db = runner_db
    api.outcome = "unauthorized"
    for _ in range(THRESHOLD):
        await _run(setup)
    await _set_threshold(db, setup, THRESHOLD + 5)
    await _run(setup)
    row = await _cursor(db, setup)
    assert row.disabled_at is None
    assert pr.user_failure_state(row, THRESHOLD + 5) == pr.USER_STATE_FAILING


async def test_run_records_keep_the_failure(runner_db, setup, api, clock):
    db = runner_db
    for _ in range(THRESHOLD):
        await _run(setup)
        clock.advance(hours=1)
    runs = (await db.execute(select(PipelineRun).where(
        PipelineRun.pipeline_id == setup["pipeline_id"]
    ))).scalars().all()
    assert len(runs) == THRESHOLD
    assert all(r.status == "failed" and "ConnectError" in r.error for r in runs)


# ---------------------------------------------------------------------------
# Token requests: an unavailable endpoint is told apart from a refusal
# ---------------------------------------------------------------------------


class _TokenClient:
    def __init__(self, outcome):
        self.outcome = outcome

    async def post(self, *a, **kw):
        if self.outcome == "down":
            raise httpx.ConnectError("no route to host")
        return httpx.Response(self.outcome, json={"error": "invalid_grant"})


@pytest.mark.parametrize("outcome", ["down", 503, 429])
async def test_token_request_unavailable_raises(monkeypatch, outcome):
    monkeypatch.setattr(connector_service, "_get_client", lambda: _TokenClient(outcome))
    with pytest.raises(TokenEndpointUnavailable):
        await connector_service._post_token_request(
            "https://idp.example.invalid/token", {"grant_type": "refresh_token"},
            "cid", "secret", "body", raise_unavailable=True,
        )
    # Callers that don't ask (the OAuth callback's code exchange) still get None.
    assert await connector_service._post_token_request(
        "https://idp.example.invalid/token", {}, "cid", "secret", "body",
    ) is None


async def test_token_request_refusal_is_not_unavailable(monkeypatch):
    monkeypatch.setattr(connector_service, "_get_client", lambda: _TokenClient(400))
    assert await connector_service._post_token_request(
        "https://idp.example.invalid/token", {}, "cid", "secret", "body", raise_unavailable=True,
    ) is None


async def test_resolve_auth_reports_an_unavailable_token_endpoint(db, monkeypatch):
    async def down(*a, **kw):
        raise TokenEndpointUnavailable("HTTP 503")

    monkeypatch.setattr(connector_service, "_get_authorization_code_token", down)
    with pytest.raises(ConnectorAuthError) as exc:
        await connector_service._resolve_auth(
            db, {"type": "oauth2_authorization_code"}, None,
            user_id=str(uuid.uuid4()), connector_id=uuid.uuid4(),
        )
    assert exc.value.kind == AUTH_UNAVAILABLE


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


async def test_admin_lists_and_resets(runner_db, setup, api, clock, client):
    db = runner_db
    api.outcome = "unauthorized"
    for _ in range(THRESHOLD):
        await _run(setup)
    p, admin = setup["pipeline"], setup["admin"]
    base = f"/pipelines/{p.namespace}/{p.name}/users"

    resp = await client.get(base, params={"failing": "true"}, headers=auth_headers(admin))
    assert resp.status_code == 200, resp.text
    (state,) = resp.json()
    assert state["user_id"] == str(setup["user"].id)
    assert state["user_email"] == setup["user"].email
    assert state["state"] == "disabled"
    assert state["error_class"] == "auth"
    assert (state["consecutive_failures"], state["permanent_failures"]) == (THRESHOLD, THRESHOLD)
    assert state["disable_after_failures"] == THRESHOLD
    assert state["disabled_at"] and state["failing_since"]
    assert "returned 401" in state["last_error"]

    resp = await client.post(f"{base}/{setup['user'].id}/reset", headers=auth_headers(admin))
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "ok"
    assert await _fanned_out(db, setup)

    resp = await client.post(f"{base}/{uuid.uuid4()}/reset", headers=auth_headers(admin))
    assert resp.status_code == 404


async def test_member_reads_own_state_on_an_admin_pipeline(runner_db, setup, api, clock, client):
    """read:own on a pipeline someone else owns: the caller's own row, not a
    403 (Greptile P1). This is what a service shows its user."""
    db = runner_db
    p, user = setup["pipeline"], setup["user"]
    base = f"/pipelines/{p.namespace}/{p.name}/users"

    resp = await client.get(f"{base}/me", headers=auth_headers(user))
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "ok" and resp.json()["consecutive_failures"] == 0

    api.outcome = "unauthorized"
    for _ in range(THRESHOLD):
        await _run(setup)
    resp = await client.get(f"{base}/me", headers=auth_headers(user))
    assert resp.status_code == 200, resp.text
    me = resp.json()
    assert (me["state"], me["error_class"]) == ("disabled", "auth")
    assert me["disabled_at"]

    # Another user's failing row exists too; read:own lists only mine.
    db.add(PipelineCursor(pipeline_id=p.id, user_id=setup["admin"].id, consecutive_failures=1))
    await db.flush()
    resp = await client.get(base, headers=auth_headers(user))
    assert resp.status_code == 200, resp.text
    assert [s["user_id"] for s in resp.json()] == [str(user.id)]

    # run:own: may reset themselves, not someone else.
    resp = await client.post(f"{base}/{setup['admin'].id}/reset", headers=auth_headers(user))
    assert resp.status_code == 403
    resp = await client.post(f"{base}/{user.id}/reset", headers=auth_headers(user))
    assert resp.status_code == 200 and resp.json()["state"] == "ok"


async def test_reset_hides_another_users_data_without_read_all(
    runner_db, setup, api, clock, client
):
    """run:all without read:all may reset another user but not read their
    email, cursor or error text (Greptile P2)."""
    db = runner_db
    p, user = setup["pipeline"], setup["user"]
    operator = setup["admin"].__class__(email=f"op-{uuid.uuid4().hex[:6]}@example.com")
    db.add(operator)
    role = Role(name=f"op-{uuid.uuid4().hex[:6]}", description="operator")
    db.add(role)
    await db.flush()
    db.add(RolePermission(role_id=role.id, permission_key="sinas.pipelines/*/*.run:all",
                          permission_value=True))
    db.add(UserRole(role_id=role.id, user_id=operator.id, active=True))
    db.add(PipelineCursor(pipeline_id=p.id, user_id=user.id, consecutive_failures=2,
                          cursor_value="secret-ish", last_error="boom"))
    await db.flush()

    resp = await client.post(
        f"/pipelines/{p.namespace}/{p.name}/users/{user.id}/reset", headers=auth_headers(operator)
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["state"] == "ok"
    assert (body["user_email"], body["cursor_value"], body["last_error"]) == (None, None, None)
