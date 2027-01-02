"""Pipeline runner — one async runner, two entry points (queued job / inline sync).

See backend/docs/adrs/2026-07-28-pipelines-triggers-and-linear-steps.md.

Key invariants:
- The cursor commits ONLY when the whole run succeeds (at-least-once delivery;
  a failed run holds the bookmark).
- Single-flight per run scope (pipeline, or pipeline+user for perUser) via a
  Redis lock; queued fires that hit a held lock leave a coalesce flag that the
  lock holder re-enqueues once on completion. Sync callers get PipelineBusyError.
- One user's failure never blocks or fails other users' runs (perUser isolation).
- Never dispatch a step with a half-resolved input: mapping errors fail the run
  before the step executes.
"""
import asyncio
import json
import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
import jsonschema
from sqlalchemy import select, update

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.redis import get_redis
from app.core.secret_refs import secret_ref_name
from app.models.connector import Connector
from app.models.database_connection import DatabaseConnection
from app.models.execution import TriggerType
from app.models.pipeline import Pipeline, PipelineCursor, PipelineRun
from app.models.query import Query
from app.models.user import User
from app.services import pipeline_mapping as pm

logger = logging.getLogger(__name__)

LOCK_PREFIX = "sinas:pipeline:lock:"
PENDING_PREFIX = "sinas:pipeline:pending:"
LOCK_MARGIN_SECONDS = 600
PENDING_TTL = 3600

# Release the lock only if we still own it (value = run_id).
_RELEASE_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


class PipelineBusyError(Exception):
    """A sync run hit the single-flight lock: another run is active."""

    def __init__(self, active_run_id: Optional[str]):
        self.active_run_id = active_run_id
        super().__init__(f"Pipeline run already in progress (run_id={active_run_id})")


class StepError(Exception):
    """A step failed after exhausting its retries.

    `code`: a short machine-readable reason. For agent steps, the error code
    the turn failed with (budget_exceeded, rate_limited,
    provider_not_configured, ...; app/providers/errors.py); for connector and
    function steps, one of the codes set by their executors (upstream_status,
    upstream_unreachable, connector_auth, config_error, ...). `status_code`: the HTTP status of a
    connector response that failed the step. forEach steps record only these
    two, never the message, which may quote a response body.
    """

    def __init__(
        self, message: str, code: Optional[str] = None, status_code: Optional[int] = None
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# perUser failure policy
#
# Each failed run is classed:
# - AUTH: the user's credential was refused (401/403, a revoked or missing
#   token). Counts toward perUser.disableAfterFailures.
# - CONFIG: the pipeline or connector setup is wrong (a missing connector,
#   operation, secret or provider; a bad input mapping). Counts too.
# - TRANSIENT: anything else, unrecognised errors included (connection
#   refused, DNS, timeouts, 429, 5xx). Never counts: the user's scheduled
#   runs back off instead (1, 2, 4 ... minutes, at most an hour) until a run
#   succeeds.
# Past the threshold of AUTH/CONFIG failures the user is DISABLED until they
# re-credential, an admin resets them, or (CONFIG) the pipeline is changed.
# Only a recognised AUTH/CONFIG failure counts, since a wrong "permanent"
# stops the user's runs while a wrong "transient" costs one run an hour.
#
# A function step says which it was by putting a marker in its error
# message: [sinas:auth], [sinas:config] or [sinas:transient]. Without one
# the runner reads the error text (see _AUTH_TEXT_RE).
# ---------------------------------------------------------------------------

FAILURE_AUTH = "auth"
FAILURE_CONFIG = "config"
FAILURE_TRANSIENT = "transient"
PERMANENT_FAILURES = (FAILURE_AUTH, FAILURE_CONFIG)

# StepError codes the runner sets: the credential was refused (401/403, no
# usable token); the setup is wrong; another error status; unreachable
# (connection, DNS, timeout, a token endpoint that is down).
AUTH_FAILED_CODE = "connector_auth"
CONFIG_ERROR_CODE = "config_error"
UPSTREAM_STATUS_CODE = "upstream_status"
UPSTREAM_UNREACHABLE_CODE = "upstream_unreachable"
# The run's own input doesn't match the pipeline's inputSchema. When a caller
# supplied that input (manual, API, webhook, agent tool call) it says nothing
# about the credential or the setup, so it leaves the failure state alone: a
# bad manual payload must not stop the user's scheduled runs. Input the setup
# supplies (a schedule's inputData, a database trigger's change set) is part
# of the setup: a mismatch there is a config_error and counts, shared or
# perUser, so a broken schedule still reaches disableAfterFailures.
INPUT_INVALID_CODE = "input_invalid"
_SETUP_INPUT_TRIGGERS = frozenset({TriggerType.SCHEDULE.value, TriggerType.CDC.value})
# What a config failure is put down to (pipeline_cursors.failure_source): the
# schedule or database trigger whose input failed the inputSchema, else the
# pipeline itself. Changing that schedule or trigger clears only its own.
FAILURE_SOURCE_PIPELINE = "pipeline"


def setup_input_source(trigger_type: str, trigger_id: Any) -> str:
    """The failure source of a schedule's or database trigger's input:
    "schedule:<id>", "cdc:<id>"."""
    return f"{str(trigger_type).lower()}:{trigger_id}"

# Agent-turn codes (app/providers/errors.py) that mean the setup is wrong.
# Every other agent code (rate_limited, provider_unavailable, job_timeout,
# budget_exceeded, ...) is transient: it can pass without anyone acting.
_CONFIG_AGENT_CODES = frozenset({
    "provider_auth_failed", "provider_not_configured", "model_not_found",
    "invalid_request", "streaming_required",
})

# Transient backoff: 1, 2, 4, ... minutes after each transient failure in a
# row, at most an hour.
TRANSIENT_BACKOFF_BASE_SECONDS = 60
TRANSIENT_BACKOFF_MAX_SECONDS = 60 * 60

USER_STATE_OK = "ok"                    # no failures
USER_STATE_FAILING = "failing"          # failures, but runs (below the threshold, or backoff over)
USER_STATE_BACKING_OFF = "backing_off"  # transient failures: scheduled runs wait until retry_after
USER_STATE_DISABLED = "disabled"        # auth/config failures reached the threshold: no runs

_MARKER_RE = re.compile(r"\[sinas:(auth|config|transient)\]", re.I)
# A rate limit is never the credential, whatever status it came with (GitHub
# answers some with a 403).
_RATE_LIMIT_RE = re.compile(r"\b429\b|rate[ _-]?limit|too many requests|ratelimited", re.I)
# Error text (a function step's message) that says the credential was
# refused. Deliberately narrow: an HTTP 401/403 named as a status, or the
# standard phrasings (OAuth 2.0's invalid_grant / invalid_token, and the
# common "bad/invalid/revoked/expired credentials or token").
_AUTH_TEXT_RE = re.compile(
    r"\b(?:returned|status(?:[ _]?code)?|http(?:/\d(?:\.\d)?)?)\s*[:=]?\s*40[13]\b"
    r"|\b401\s+unauthori[sz]ed\b|\b403\s+forbidden\b|\bunauthori[sz]ed\b"
    r"|\binvalid[_ ]auth\b|\bnot[_ ]authed\b|\bbad credentials\b|\binvalid_grant\b"
    r"|\binvalid[_ ](?:api[_ ]?key|access[_ ]token|token|credentials?)\b"
    r"|\btoken[_ ](?:revoked|expired)\b|\baccount_inactive\b",
    re.I,
)


def classify_failure(error: Optional[str], code: Optional[str] = None) -> str:
    """The class of a failed run: FAILURE_AUTH, FAILURE_CONFIG or
    FAILURE_TRANSIENT (the default, for anything unrecognised).

    In order: a [sinas:...] marker in the error says it outright; a rate
    limit is transient; a structured `code` (the failing step's StepError
    code) decides when there is one; otherwise the text is read for a
    refused credential.
    """
    text = error or ""
    marker = _MARKER_RE.search(text)
    if marker:
        return marker.group(1).lower()
    if _RATE_LIMIT_RE.search(text):
        return FAILURE_TRANSIENT
    if code:
        if code == AUTH_FAILED_CODE:
            return FAILURE_AUTH
        if code == CONFIG_ERROR_CODE or code in _CONFIG_AGENT_CODES:
            return FAILURE_CONFIG
        return FAILURE_TRANSIENT
    return FAILURE_AUTH if _AUTH_TEXT_RE.search(text) else FAILURE_TRANSIENT


def transient_backoff_delay(transient_failures: int) -> timedelta:
    """The wait after the n-th transient failure in a row (n >= 1)."""
    exponent = max(0, transient_failures - 1)
    seconds = TRANSIENT_BACKOFF_BASE_SECONDS * (2 ** min(exponent, 16))
    return timedelta(seconds=min(seconds, TRANSIENT_BACKOFF_MAX_SECONDS))


def user_failure_state(
    cursor: Optional[PipelineCursor], threshold: Optional[int], now: Optional[datetime] = None
) -> str:
    """One user's state on a perUser pipeline (USER_STATE_*).

    A row from before failures were classed (no permanent count, no retry
    time) is "failing": it runs on the next fire.
    """
    failures = (cursor.consecutive_failures or 0) if cursor is not None else 0
    if failures == 0:
        return USER_STATE_OK
    if threshold and (cursor.permanent_failures or 0) >= threshold:
        return USER_STATE_DISABLED
    if (
        cursor.failure_kind == FAILURE_TRANSIENT
        and cursor.retry_after is not None
        and cursor.retry_after > (now or _now())
    ):
        return USER_STATE_BACKING_OFF
    return USER_STATE_FAILING


def _lock_key(pipeline: Pipeline, user_id: str) -> str:
    if pipeline.per_user:
        return f"{LOCK_PREFIX}{pipeline.id}:{user_id}"
    return f"{LOCK_PREFIX}{pipeline.id}"


def _pending_key(pipeline: Pipeline, user_id: str) -> str:
    if pipeline.per_user:
        return f"{PENDING_PREFIX}{pipeline.id}:{user_id}"
    return f"{PENDING_PREFIX}{pipeline.id}"


# Step errors a retry can't fix: the budget is spent, the run user's
# credential for the connector was refused or is missing, or the setup is
# wrong. Each retry would repeat the same failure and wait for nothing.
_NOT_RETRIED = frozenset({"budget_exceeded", AUTH_FAILED_CODE, CONFIG_ERROR_CODE})


def _backoff_delay(attempt: int, strategy: str) -> float:
    if strategy == "exponential":
        return min(2**attempt * 0.5, 30.0)
    if strategy == "linear":
        return min((attempt + 1) * 1.0, 30.0)
    return 0.0


def _split_ref(ref: str) -> tuple[str, str]:
    namespace, name = ref.split("/", 1)
    return namespace, name


def _summarize(value: Any, limit: int = 2000) -> str:
    try:
        text = value if isinstance(value, str) else json.dumps(value, default=str)
    except Exception:
        text = str(value)
    return text[:limit]


# ---------------------------------------------------------------------------
# Step executors. Each returns the step's context output on success and raises
# StepError on failure. They receive the *resolved* input.
# ---------------------------------------------------------------------------


async def _execute_connector_step(
    step: dict[str, Any], step_input: Any, *, user_id: str, user_token: Optional[str]
) -> Any:
    from app.services.connector_service import (
        AUTH_NOT_SET_UP,
        AUTH_UNAVAILABLE,
        ConnectorAuthError,
        connector_service,
    )

    namespace, name = _split_ref(step["connector"])
    operation = step["operation"]

    async with AsyncSessionLocal() as db:
        connector = await Connector.get_by_name(db, namespace, name)
        if not connector or not connector.is_active:
            raise StepError(
                f"Connector '{namespace}/{name}' not found or inactive", code=CONFIG_ERROR_CODE
            )
        params = step_input if isinstance(step_input, dict) else {}
        try:
            result = await connector_service.execute_operation(
                db=db,
                connector=connector,
                operation_name=operation,
                parameters=params,
                user_token=user_token,
                user_id=user_id,
            )
        except ConnectorAuthError as e:
            code = {
                AUTH_UNAVAILABLE: UPSTREAM_UNREACHABLE_CODE,
                AUTH_NOT_SET_UP: CONFIG_ERROR_CODE,
            }.get(getattr(e, "kind", None), AUTH_FAILED_CODE)
            raise StepError(str(e), code=code)
        except ValueError as e:  # the operation doesn't exist on the connector
            raise StepError(str(e), code=CONFIG_ERROR_CODE)
        except httpx.HTTPError as e:
            # Unreachable, timed out, connection dropped: a step failure (so
            # the step's retry applies), not an internal error.
            raise StepError(
                f"Connector {namespace}/{name}/{operation} request failed: "
                f"{type(e).__name__}: {e}",
                code=UPSTREAM_UNREACHABLE_CODE,
            ) from e

    status_code = result.get("status_code", 0)
    allowed = step.get("allowStatuses") or []
    if not (200 <= status_code < 300) and status_code not in allowed:
        body = _summarize(result.get("body"), 500)
        refused = status_code in (401, 403) and not _RATE_LIMIT_RE.search(body)
        raise StepError(
            f"Connector {namespace}/{name}/{operation} returned {status_code}: {body}",
            code=AUTH_FAILED_CODE if refused else UPSTREAM_STATUS_CODE,
            status_code=status_code,
        )
    return {
        "statusCode": status_code,
        "body": result.get("body"),
        "elapsedMs": result.get("elapsed_ms"),
    }


async def _execute_function_step(
    step: dict[str, Any], step_input: Any, *,
    user_id: str, run_id: str, depth: int, summary: dict[str, Any],
    cancel_on_abort: bool = False,
) -> Any:
    """Run the function as a queued job and wait for its result.

    `cancel_on_abort` (forEach items): when the wait ends without a result
    (it timed out, or the run was cancelled), cancel the job so that, if it
    is still queued, it never starts. A job that already runs can't be
    stopped; it finishes on its own.
    """
    from app.services.queue_service import queue_service

    namespace, name = _split_ref(step["function"])
    execution_id = str(uuid.uuid4())
    summary["executionId"] = execution_id

    async def _cancel_job() -> None:
        try:
            await queue_service.cancel_job(execution_id)
        except Exception:  # best effort: not found, Redis down
            logger.warning(f"Could not cancel function job {execution_id}", exc_info=True)

    try:
        return await queue_service.enqueue_and_wait(
            function_namespace=namespace,
            function_name=name,
            input_data=step_input if isinstance(step_input, dict) else {"input": step_input},
            execution_id=execution_id,
            trigger_type=TriggerType.PIPELINE.value,
            trigger_id=run_id,
            user_id=user_id,
            depth=depth,
        )
    except asyncio.CancelledError:
        if cancel_on_abort:
            # Shielded: a second cancel of this task must not skip it.
            await asyncio.shield(_cancel_job())
        raise
    except TimeoutError as e:
        if cancel_on_abort:
            await _cancel_job()
        raise StepError(f"Function {namespace}/{name} timed out: {e}", code="timeout")
    except Exception as e:
        raise StepError(
            f"Function {namespace}/{name} failed: {e}",
            code=getattr(e, "code", None) or "function_error",
        )


class ConnectorTokenUnavailableError(Exception):
    """A perUser function step needs the run user's OAuth token for the
    pipeline's connector, and the user has none that works. The message names
    the connector only; it never carries a token or a provider response."""

    code = AUTH_FAILED_CODE

    def __init__(self, message: str, code: Optional[str] = None):
        super().__init__(message)
        if code:
            self.code = code


async def function_connector_token(
    db, *, run_id: str, user_id: str
) -> Optional[dict[str, Any]]:
    """The `connector_token` a perUser pipeline's function step receives in its
    context: the run user's access token for the pipeline's own
    perUser.connector, fetched (and refreshed if expired) right before the
    function runs.

        {"connector": "<ns>/<name>", "access_token": "...", "expires_at": "<iso>" | None}

    Returns None, and the function gets no token, unless the run `run_id` is
    still running, belongs to `user_id`, and its pipeline is perUser over an
    active oauth2_authorization_code connector. Everything is read from the
    run itself, so the queue job needs no field beyond its trigger id, and a
    function only ever receives the token of the user it runs as.

    Raises ConnectorTokenUnavailableError when the token applies but the user has
    none that works (not connected, or expired and the refresh failed): the
    step fails with `connector_auth`, like a connector step would, instead of
    running a source function blind. When the token endpoint did not answer
    (no answer, 429 or 5xx on the refresh) it fails with `upstream_unreachable`
    instead, as a connector step would: transient, so it is retried and the
    user backs off rather than counting toward being stopped.
    """
    from app.services.connector_service import TokenEndpointUnavailable, connector_service

    run = (
        await db.execute(select(PipelineRun).where(PipelineRun.run_id == str(run_id)))
    ).scalar_one_or_none()
    if run is None or str(run.user_id) != str(user_id) or run.status != "running":
        return None
    pipeline = (
        await db.execute(select(Pipeline).where(Pipeline.id == run.pipeline_id))
    ).scalar_one_or_none()
    ref = ((pipeline.per_user or {}).get("connector") or "") if pipeline else ""
    if "/" not in ref:
        return None
    namespace, name = _split_ref(ref)
    connector = await Connector.get_by_name(db, namespace, name)
    if not connector or not connector.is_active:
        return None
    if (connector.auth or {}).get("type") != "oauth2_authorization_code":
        return None

    try:
        got = await connector_service.get_user_access_token(db, connector, user_id)
    except TokenEndpointUnavailable:
        raise ConnectorTokenUnavailableError(
            f"The token endpoint for connector {ref} did not answer the refresh of the "
            "run's user's OAuth token. The run is retried later.",
            code=UPSTREAM_UNREACHABLE_CODE,
        )
    if got is None:
        raise ConnectorTokenUnavailableError(
            f"The run's user has no usable OAuth token for connector {ref}: it is not "
            "connected for their account, or its authorization expired and could not be "
            "refreshed. Reconnect the connector and try again."
        )
    access_token, expires_at = got
    return {
        "connector": ref,
        "access_token": access_token,
        "expires_at": expires_at.isoformat() if expires_at else None,
    }


async def _execute_query_step(
    step: dict[str, Any], step_input: Any, *, user_id: str
) -> Any:
    from app.services.database_pool import DatabasePoolManager

    namespace, name = _split_ref(step["query"])
    async with AsyncSessionLocal() as db:
        query = await Query.get_by_name(db, namespace, name)
        if not query or not query.is_active:
            raise StepError(
                f"Query '{namespace}/{name}' not found or inactive", code=CONFIG_ERROR_CODE
            )

        params = dict(step_input) if isinstance(step_input, dict) else {}
        params.setdefault("user_id", str(user_id))
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        if user:
            params.setdefault("user_email", user.email)

        try:
            result = await DatabasePoolManager.get_instance().execute_query(
                db=db,
                connection_id=str(query.database_connection_id),
                sql=query.sql,
                params=params,
                operation=query.operation,
                timeout_ms=query.timeout_ms,
                max_rows=query.max_rows,
            )
        except Exception as e:
            raise StepError(f"Query {namespace}/{name} failed: {e}")

    return {
        "rows": result.get("rows"),
        "rowCount": result.get("row_count"),
        "affectedRows": result.get("affected_rows"),
    }


async def _execute_agent_step(
    step: dict[str, Any], step_input: Any, *,
    user_id: str, user_token: str, run_id: str, agent_depth: int,
    pipeline_label: str, summary: dict[str, Any],
) -> Any:
    from app.models.agent import Agent
    from app.models.chat import Chat
    from app.providers.attribution import new_chat_attribution
    from app.services.queue_service import queue_service
    from app.services.stream_relay import stream_relay

    namespace, name = _split_ref(step["agent"])

    async with AsyncSessionLocal() as db:
        agent = await Agent.get_by_name(db, namespace, name)
        if not agent:
            raise StepError(
                f"Agent '{namespace}/{name}' not found or inactive", code=CONFIG_ERROR_CODE
            )

        input_data = step_input if isinstance(step_input, dict) else {}
        chat = Chat(
            user_id=user_id,
            agent_id=agent.id,
            agent_namespace=agent.namespace,
            agent_name=agent.name,
            title=f"pipeline:{pipeline_label} — {_now().strftime('%Y-%m-%d %H:%M')}",
            chat_metadata={"agent_input": input_data} if input_data else None,
            job_timeout=agent.default_job_timeout,
            attribution=await new_chat_attribution(db, user_id),
        )
        db.add(chat)
        await db.commit()
        await db.refresh(chat)
        chat_id = str(chat.id)
        output_schema = agent.output_schema or {}
        agent_timeout = agent.default_job_timeout or settings.agent_delegate_timeout

    summary["chatId"] = chat_id

    # Message: explicit template/expression, else the JSON-serialized input.
    if "message" in step or "message.$" in step:
        message = step.get("message")
        if message is None:
            message = step_input  # resolved from message.$ upstream
        if not isinstance(message, str):
            message = json.dumps(message, default=str)
    else:
        message = json.dumps(input_data, default=str) if input_data else "Run your task."

    channel_id = str(uuid.uuid4())
    await queue_service.enqueue_agent_message(
        chat_id=chat_id,
        user_id=user_id,
        user_token=user_token,
        content=message,
        channel_id=channel_id,
        agent=f"{namespace}/{name}",
        trigger_type=TriggerType.PIPELINE.value.lower(),
        depth=agent_depth,
    )

    final_content = ""
    got_terminal = False
    async for event in stream_relay.subscribe(channel_id, timeout=agent_timeout):
        if event.get("type") == "input_required":
            # A pipeline step runs unattended: nobody is there to answer, and
            # the answer would resume the chat on a channel this step does
            # not follow. Fail now with the question rather than time out.
            # (A round parked on a background run resumes on this channel,
            # so that one is simply waited for.)
            raise StepError(
                f"Agent {namespace}/{name} asked the user a question (ask_user), which an "
                f"unattended pipeline step cannot answer: {event.get('question')!r}. The chat "
                f"{chat_id} stays open for an answer; to run this agent in a pipeline, give it "
                "everything it needs in the step's message or remove askUser from its system tools."
            )
        if event.get("content"):
            final_content += event["content"]
        if event.get("type") in ("done", "error"):
            got_terminal = True
            if event.get("type") == "error":
                raise StepError(
                    f"Agent {namespace}/{name} failed: {event.get('error', 'unknown error')}",
                    code=event.get("code"),
                )
            break

    if not got_terminal:
        raise StepError(f"Agent {namespace}/{name} did not respond within {agent_timeout}s")

    if output_schema.get("properties"):
        try:
            parsed = json.loads(final_content)
        except json.JSONDecodeError as e:
            raise StepError(
                f"Agent {namespace}/{name} reply is not valid JSON despite outputSchema: {e}. "
                f"Reply started with: {final_content[:200]!r}"
            )
        try:
            jsonschema.validate(instance=parsed, schema=output_schema)
        except jsonschema.ValidationError as e:
            raise StepError(f"Agent {namespace}/{name} reply violates outputSchema: {e.message}")
        return parsed
    return final_content


# ---------------------------------------------------------------------------
# Retries and forEach
# ---------------------------------------------------------------------------


async def _with_retries(
    call, *, max_attempts: int, backoff: str, describe, log_prefix: str
) -> Any:
    """Await `call()` up to max_attempts times; raise the last StepError.

    `describe(err)` renders an error for the retry log line, so forEach can
    log codes instead of messages that may quote a response body.
    """
    last_err: Optional[StepError] = None
    for attempt in range(max_attempts):
        try:
            return await call()
        except StepError as e:
            last_err = e
            if e.code in _NOT_RETRIED:
                break  # retrying can't help until the budget / credential / setup does
            if attempt < max_attempts - 1:
                delay = _backoff_delay(attempt, backoff)
                logger.warning(
                    f"{log_prefix} attempt {attempt + 1}/{max_attempts} failed: "
                    f"{describe(e)}; retrying in {delay:.1f}s"
                )
                if delay > 0:
                    await asyncio.sleep(delay)
    assert last_err is not None
    raise last_err


def _error_label(err: StepError) -> str:
    """A body-free description of a step error: its code and status only."""
    code = err.code or "error"
    if err.status_code is not None:
        return f"{code} {err.status_code}"
    return code


def _distinct(items: list[Any]) -> list[Any]:
    """Drop repeated items, keeping the first occurrence (and input order)."""
    seen: set[str] = set()
    out = []
    for item in items:
        key = json.dumps(item, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


class _ForEachStopError(Exception):
    """Internal: stops the forEach workers (fail mode, or output overflow)."""

    def __init__(self, error: StepError):
        self.error = error


async def _execute_foreach_step(
    step: dict[str, Any],
    *,
    context: dict[str, Any],
    run_item,
    summary: dict[str, Any],
    log_prefix: str,
) -> list[Any]:
    """Run a connector/function step once per item of `forEach.items.$`.

    `run_item(step_input)` executes the step for one resolved input. Each item
    gets the step's `retry` separately. Returns the per-item results in input
    order (skipped items left out), each with its `index`. The summary gets
    counts and error codes only: item inputs, outputs and error messages are
    never recorded, since they carry the content this step exists to keep
    out of Sinas.

    When an item stops the step (fail mode, or output overflow), no new items
    start. Connector items still in flight are cancelled. Function items are
    waited for instead: a queued function job can't be stopped once it runs,
    so the step only reports failure once none of its functions are still
    changing data. A function item whose wait ends early (timeout, or the run
    is cancelled) cancels its job, so a job still queued never starts.
    """
    cfg = step["forEach"]
    try:
        items = pm.evaluate_expression(cfg["items.$"], context)
    except Exception as e:
        # JMESPath type errors quote the offending value: name the error only.
        raise StepError(
            f"forEach.items.$ mapping failed ({type(e).__name__})", code="input_mapping"
        ) from None
    if items is None:
        items = []
    if not isinstance(items, list):
        raise StepError(
            f"forEach.items.$ must resolve to an array, got {type(items).__name__}",
            code="items_not_array",
        )

    summary["itemCount"] = len(items)
    if cfg.get("distinct"):
        items = _distinct(items)
        summary["distinctCount"] = len(items)

    # The env cap also applies at run time, in case it was lowered after save.
    max_items = min(cfg["maxItems"], settings.pipeline_foreach_max_items)
    if len(items) > max_items:
        raise StepError(
            f"forEach got {len(items)} items, more than maxItems ({max_items}). The whole "
            "list must be handled in one run, so the step fails instead of dropping items. "
            "Page the list step to at most maxItems and take the cursor from the last item.",
            code="too_many_items",
        )

    concurrency = min(
        cfg.get("concurrency") or settings.pipeline_foreach_default_concurrency,
        settings.pipeline_foreach_max_concurrency,
    )
    if concurrency < 1:  # Settings refuses this; never "succeed" with no workers
        raise StepError(
            f"forEach concurrency resolved to {concurrency}; check "
            "PIPELINE_FOREACH_DEFAULT_CONCURRENCY and PIPELINE_FOREACH_MAX_CONCURRENCY",
            code="bad_concurrency",
        )
    drain_on_stop = step["type"] == "function"
    skip = cfg.get("onItemError", "fail") == "skip"
    retry_cfg = step.get("retry") or {}
    max_attempts = retry_cfg.get("maxAttempts", 1)
    backoff = retry_cfg.get("backoff", "none")
    max_bytes = settings.pipeline_foreach_max_output_bytes

    skipped_marker = object()
    results: list[Any] = [skipped_marker] * len(items)
    error_codes: dict[str, int] = {}
    status_codes: dict[str, int] = {}
    output_bytes = 2  # the enclosing []
    next_index = 0
    stop_error: Optional[StepError] = None

    def _record(err: StepError) -> None:
        code = err.code or "error"
        error_codes[code] = error_codes.get(code, 0) + 1
        if err.status_code is not None:
            key = str(err.status_code)
            status_codes[key] = status_codes.get(key, 0) + 1

    async def _one(index: int) -> None:
        nonlocal output_bytes
        item_context = {**context, "item": items[index], "index": index}
        try:
            try:
                step_input = pm.resolve_field(step, "input", item_context, default={})
            except Exception as e:
                raise StepError(
                    f"input mapping failed ({type(e).__name__})", code="input_mapping"
                ) from None
            result = await _with_retries(
                lambda: run_item(step_input),
                max_attempts=max_attempts,
                backoff=backoff,
                describe=_error_label,
                log_prefix=f"{log_prefix} item {index}",
            )
        except StepError as e:
            _record(e)
            if skip:
                return
            raise _ForEachStopError(StepError(
                f"forEach item {index} of {len(items)} failed: {_error_label(e)}",
                code=e.code,
                status_code=e.status_code,
            )) from None

        # Each element carries its item's position (after distinct), so later
        # steps can line results up with the list even when items were skipped.
        if step["type"] == "connector":
            result = {"index": index, **result}
        else:  # a function may return any value
            result = {"index": index, "output": result}
        size = len(json.dumps(result, default=str).encode()) + 1
        output_bytes += size
        if output_bytes > max_bytes:
            raise _ForEachStopError(StepError(
                f"forEach output passed {max_bytes} bytes (PIPELINE_FOREACH_MAX_OUTPUT_BYTES) "
                f"at item {index} of {len(items)}. The output is never truncated; lower "
                "maxItems and the list step's page size, or fetch less per item.",
                code="output_too_large",
            ))
        results[index] = result

    async def _worker() -> None:
        nonlocal next_index, stop_error
        while next_index < len(items) and stop_error is None:
            index = next_index
            next_index += 1
            try:
                await _one(index)
            except _ForEachStopError as e:
                if stop_error is None:
                    stop_error = e.error
                if not drain_on_stop:
                    raise  # the wait below cancels the other connector items
                return  # function items: let the others finish, start no more

    workers = [asyncio.create_task(_worker()) for _ in range(min(concurrency, len(items)))]
    try:
        if workers:
            done, _ = await asyncio.wait(workers, return_when=asyncio.FIRST_EXCEPTION)
            if stop_error is not None:
                raise stop_error
            failed = [t for t in done if not t.cancelled() and t.exception() is not None]
            if failed:
                raise failed[0].exception()
    finally:
        # Cancel connector items still in flight after a stop, and any item
        # when the run itself is cancelled (sync timeout).
        for task in workers:
            if not task.done():
                task.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        succeeded = sum(1 for r in results if r is not skipped_marker)
        summary["succeededCount"] = succeeded
        summary["skippedCount"] = sum(error_codes.values()) if skip else 0
        summary["concurrency"] = concurrency
        if error_codes:
            summary["errorCodes"] = error_codes
        if status_codes:
            summary["statusCodes"] = status_codes

    return [r for r in results if r is not skipped_marker]


def _quote_table(table: str) -> str:
    parts = table.split(".")
    return ".".join(f'"{p}"' for p in parts)


async def _execute_load_step(
    step: dict[str, Any], *, context: dict[str, Any], user_id: str, per_user: bool
) -> Any:
    from app.services.database_pool import DatabasePoolManager

    items = pm.evaluate_expression(step["items.$"], context)
    if items is None:
        items = []
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        raise StepError("load: items.$ must resolve to an array (or single object)")

    async with AsyncSessionLocal() as db:
        conn_model = await DatabaseConnection.get_by_name(db, step["connection"])
        if not conn_model:
            raise StepError(f"Database connection '{step['connection']}' not found")
        pool = await DatabasePoolManager.get_instance().get_pool(db, str(conn_model.id))

    table_sql = _quote_table(step["table"])
    rows: list[tuple] = []
    for i, item in enumerate(items):
        pk = pm.evaluate_expression(step["primaryKey.$"], {**context, "item": item})
        if pk is None:
            raise StepError(f"load: primaryKey.$ resolved to null for item {i}")
        rows.append((str(pk), json.dumps(item, default=str)))

    async with pool.acquire() as conn:
        async with conn.transaction():
            if per_user:
                await conn.execute(
                    f"CREATE TABLE IF NOT EXISTS {table_sql} ("
                    f"user_id uuid NOT NULL, pk text NOT NULL, payload jsonb NOT NULL, "
                    f"synced_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (user_id, pk))"
                )
                await conn.executemany(
                    f"INSERT INTO {table_sql} (user_id, pk, payload) VALUES ($1, $2, $3::jsonb) "
                    f"ON CONFLICT (user_id, pk) DO UPDATE SET payload = EXCLUDED.payload, synced_at = now()",
                    [(uuid.UUID(str(user_id)), pk, payload) for pk, payload in rows],
                )
            else:
                await conn.execute(
                    f"CREATE TABLE IF NOT EXISTS {table_sql} ("
                    f"pk text PRIMARY KEY, payload jsonb NOT NULL, "
                    f"synced_at timestamptz NOT NULL DEFAULT now())"
                )
                await conn.executemany(
                    f"INSERT INTO {table_sql} (pk, payload) VALUES ($1, $2::jsonb) "
                    f"ON CONFLICT (pk) DO UPDATE SET payload = EXCLUDED.payload, synced_at = now()",
                    rows,
                )

    return {"upserted": len(rows), "table": step["table"]}


# ---------------------------------------------------------------------------
# Cursor state
# ---------------------------------------------------------------------------


async def _read_cursor(pipeline: Pipeline, user_id: str) -> Optional[str]:
    if not pipeline.per_user:
        return pipeline.cursor_value
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                select(PipelineCursor).where(
                    PipelineCursor.pipeline_id == pipeline.id,
                    PipelineCursor.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        return row.cursor_value if row else None


# A user's failure state with nothing failing (the cursor is not part of it).
CLEARED_FAILURE_STATE: dict[str, Any] = {
    "consecutive_failures": 0,
    "permanent_failures": 0,
    "last_error": None,
    "failure_kind": None,
    "failure_source": None,
    "retry_after": None,
    "failing_since": None,
    "disabled_at": None,
}


async def _finalize_success(
    pipeline: Pipeline, user_id: str, new_cursor: Optional[str]
) -> None:
    """Commit the cursor (if any) and reset failure counters for the run scope."""
    async with AsyncSessionLocal() as db:
        if pipeline.per_user:
            row = (
                await db.execute(
                    select(PipelineCursor).where(
                        PipelineCursor.pipeline_id == pipeline.id,
                        PipelineCursor.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = PipelineCursor(pipeline_id=pipeline.id, user_id=user_id)
                db.add(row)
            if new_cursor is not None:
                row.cursor_value = new_cursor
            if row.consecutive_failures:
                logger.info(
                    f"Pipeline {pipeline.namespace}/{pipeline.name}: user {user_id} "
                    f"recovered after {row.consecutive_failures} failed run(s) in a row"
                )
            for field, value in CLEARED_FAILURE_STATE.items():
                setattr(row, field, value)
        else:
            values: dict[str, Any] = {"consecutive_failures": 0, "error_message": None}
            if new_cursor is not None:
                values["cursor_value"] = new_cursor
            await db.execute(update(Pipeline).where(Pipeline.id == pipeline.id).values(**values))
        await db.commit()


async def _finalize_failure(
    pipeline: Pipeline, user_id: str, error: str, error_code: Optional[str] = None,
    failure_source: Optional[str] = None,
) -> None:
    """Hold the cursor, bump failure counters, apply auto-disable/skip policy.

    perUser (see "perUser failure policy"): an auth/config failure counts
    toward the threshold and disables the user on reaching it; a transient
    one sets the backoff instead.
    """
    async with AsyncSessionLocal() as db:
        if pipeline.per_user:
            row = (
                await db.execute(
                    select(PipelineCursor).where(
                        PipelineCursor.pipeline_id == pipeline.id,
                        PipelineCursor.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = PipelineCursor(pipeline_id=pipeline.id, user_id=user_id)
                db.add(row)
            now = _now()
            kind = classify_failure(error, error_code)
            row.consecutive_failures = (row.consecutive_failures or 0) + 1
            row.last_error = error[:2000]
            row.failure_kind = kind
            row.failure_source = (
                (failure_source or FAILURE_SOURCE_PIPELINE) if kind == FAILURE_CONFIG else None
            )
            row.failing_since = row.failing_since or now
            label = f"{pipeline.namespace}/{pipeline.name}"
            if kind == FAILURE_TRANSIENT:
                transient = row.consecutive_failures - (row.permanent_failures or 0)
                delay = transient_backoff_delay(transient)
                row.retry_after = now + delay
                logger.warning(
                    f"Pipeline {label}: user {user_id} backing off after a transient "
                    f"failure ({transient} in a row: {error[:300]}); next scheduled run "
                    f"after {row.retry_after.isoformat(timespec='seconds')} "
                    f"(in {int(delay.total_seconds() // 60)} min)"
                )
            else:
                row.retry_after = None
                before = row.permanent_failures or 0
                row.permanent_failures = before + 1
                threshold = (pipeline.per_user or {}).get("disableAfterFailures")
                if not threshold or row.permanent_failures < threshold:
                    row.disabled_at = None  # a date left from a lower threshold
                elif row.disabled_at is None or before < threshold:
                    row.disabled_at = now
                    cause = (
                        "the service refused the credential; runs resume when the user "
                        "reconnects or updates their secret"
                        if kind == FAILURE_AUTH else
                        "the pipeline or connector setup is wrong; runs resume when it is "
                        "changed, the user re-credentials, or an admin resets the user"
                    )
                    logger.warning(
                        f"Pipeline {label}: user {user_id} disabled after "
                        f"{row.permanent_failures} {kind} failure(s): {cause} "
                        f"(last error: {error[:300]})"
                    )
        else:
            db_pipeline = (
                await db.execute(select(Pipeline).where(Pipeline.id == pipeline.id))
            ).scalar_one_or_none()
            if db_pipeline:
                db_pipeline.consecutive_failures = (db_pipeline.consecutive_failures or 0) + 1
                db_pipeline.error_message = error[:2000]
                threshold = db_pipeline.disable_after_failures
                if threshold and db_pipeline.consecutive_failures >= threshold:
                    db_pipeline.is_active = False
                    logger.warning(
                        f"Pipeline {db_pipeline.namespace}/{db_pipeline.name} deactivated "
                        f"after {db_pipeline.consecutive_failures} consecutive failures"
                    )
        await db.commit()


async def reset_user_failure_state(
    db, user_id: str, *, connector_id: Any = None, secret_name: Optional[str] = None
) -> None:
    """Reset per-user failure counters when a user re-credentials.

    Called from the OAuth callback (fresh token stored, pass connector_id) and
    private-secret create/update (pass secret_name) — the natural recovery
    points for skip-until-re-credential. Matches pipelines whose
    perUser.connector resolves to the affected connector(s). Best-effort:
    failures here must never break the credential operation itself.
    """
    try:
        refs: set[str] = set()
        if connector_id is not None:
            connector = (
                await db.execute(select(Connector).where(Connector.id == connector_id))
            ).scalar_one_or_none()
            if connector:
                refs.add(f"{connector.namespace}/{connector.name}")
        if secret_name:
            connectors = (
                await db.execute(select(Connector).where(Connector.is_active == True))  # noqa: E712
            ).scalars().all()
            refs.update(
                f"{c.namespace}/{c.name}"
                for c in connectors
                if secret_ref_name((c.auth or {}).get("secret")) == secret_name
            )
        if not refs:
            return

        pipelines = (
            await db.execute(select(Pipeline).where(Pipeline.per_user.isnot(None)))
        ).scalars().all()
        ids = [p.id for p in pipelines if (p.per_user or {}).get("connector") in refs]
        if not ids:
            return
        await db.execute(
            update(PipelineCursor)
            .where(PipelineCursor.pipeline_id.in_(ids), PipelineCursor.user_id == user_id)
            .values(**CLEARED_FAILURE_STATE)
        )
    except Exception:
        logger.exception("Failed to reset pipeline failure state on re-credential")


async def reset_pipeline_user_state(db, pipeline: Pipeline, user_id: str) -> bool:
    """Clear one user's failure state on a perUser pipeline (an admin's or the
    user's own "try again now"). The cursor is kept. False: no state to clear."""
    result = await db.execute(
        update(PipelineCursor)
        .where(PipelineCursor.pipeline_id == pipeline.id, PipelineCursor.user_id == user_id)
        .values(**CLEARED_FAILURE_STATE)
    )
    return bool(result.rowcount)


async def reset_config_failures(db, pipeline_id: Any, source: Optional[str] = None) -> None:
    """Clear the users whose last failure was a setup error, when the setup
    changes: the change may be the fix. Their next run says. Without a
    `source` (the pipeline changed) every one; with one (a schedule or
    database trigger changed), only those its own input stopped."""
    query = update(PipelineCursor).where(
        PipelineCursor.pipeline_id == pipeline_id,
        PipelineCursor.failure_kind == FAILURE_CONFIG,
    )
    if source is not None:
        query = query.where(PipelineCursor.failure_source == source)
    await db.execute(query.values(**CLEARED_FAILURE_STATE))


async def reset_config_failures_of(
    db, namespace: Optional[str], name: Optional[str], source: str
) -> None:
    """reset_config_failures for the pipeline named ns/name, when there is one,
    limited to `source`: the schedule or database trigger that feeds it
    changed what it is given (its input, when it failed the inputSchema, was
    a setup error of its own)."""
    if not namespace or not name:
        return
    pipeline_id = (
        await db.execute(
            select(Pipeline.id).where(Pipeline.namespace == namespace, Pipeline.name == name)
        )
    ).scalar_one_or_none()
    if pipeline_id is not None:
        await reset_config_failures(db, pipeline_id, source)


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------


async def run_pipeline(
    pipeline_id: str,
    run_input: Optional[dict[str, Any]],
    *,
    trigger_type: str,
    trigger_id: Optional[str],
    user_id: str,
    user_token: str,
    run_id: Optional[str] = None,
    exec_depth: int = 0,
    agent_depth: int = 0,
    sync: bool = False,
) -> dict[str, Any]:
    """Execute one pipeline run for one user scope. Returns the run outcome:

        {"run_id", "status", "output", "error", "steps", "duration_ms"}

    status: succeeded | failed | timed_out | skipped (queued fire coalesced).
    Raises PipelineBusyError for sync callers when the single-flight lock is held.
    """
    async with AsyncSessionLocal() as db:
        pipeline = (
            await db.execute(select(Pipeline).where(Pipeline.id == pipeline_id))
        ).scalar_one_or_none()
        if pipeline is None:
            raise ValueError(f"Pipeline {pipeline_id} not found")
        if not pipeline.is_active:
            raise ValueError(f"Pipeline {pipeline.namespace}/{pipeline.name} is inactive")
        db.expunge(pipeline)

        # A run id that already has a record ran already: the run job came
        # again (a re-fire's deterministic ids, a re-delivery). Report that
        # run; don't take the lock or run it twice.
        existing = (
            await db.execute(select(PipelineRun).where(PipelineRun.run_id == run_id))
        ).scalar_one_or_none() if run_id else None
        if existing is not None:
            logger.info(f"Pipeline run {run_id} already exists ({existing.status}); not running it again")
            return {
                "run_id": run_id,
                "status": existing.status,
                "output": existing.output,
                "error": existing.error,
                "steps": existing.steps or [],
                "duration_ms": existing.duration_ms or 0,
            }

    label = f"{pipeline.namespace}/{pipeline.name}"
    # Queued runs arrive with a pre-allocated id (the one their enqueue
    # response promised); sync runs mint their own.
    run_id = run_id or str(uuid.uuid4())
    redis = await get_redis()

    # --- single-flight ---
    lock_key = _lock_key(pipeline, user_id)
    lock_ttl = pipeline.sync_timeout_seconds + LOCK_MARGIN_SECONDS
    use_lock = pipeline.effective_concurrency() == "single"
    if use_lock:
        acquired = await redis.set(lock_key, run_id, nx=True, ex=lock_ttl)
        if not acquired:
            active = await redis.get(lock_key)
            if sync:
                raise PipelineBusyError(active)
            # Coalesce: remember the latest fire so the lock holder re-runs once.
            await redis.set(
                _pending_key(pipeline, user_id),
                json.dumps({
                    "input": run_input,
                    "trigger_type": trigger_type,
                    "trigger_id": trigger_id,
                    "user_id": str(user_id),
                }),
                ex=PENDING_TTL,
            )
            logger.info(f"Pipeline {label}: run in progress ({active}), coalesced this fire")
            return {"run_id": run_id, "status": "skipped", "output": None,
                    "error": None, "steps": [], "duration_ms": 0}

    started = _now()
    t0 = time.monotonic()
    try:
        cursor_before = await _read_cursor(pipeline, user_id)

        # Create the run record up front (it doubles as the dead-letter record).
        async with AsyncSessionLocal() as db:
            db.add(PipelineRun(
                pipeline_id=pipeline.id,
                run_id=run_id,
                user_id=user_id,
                trigger_type=TriggerType(trigger_type),
                trigger_id=trigger_id,
                status="running",
                input=run_input,
                steps=[],
                cursor_before=cursor_before,
                started_at=started,
            ))
            await db.commit()
    except BaseException:
        # Not started (e.g. a duplicate run_id that raced the check above):
        # don't leave a single-concurrency pipeline locked until the TTL.
        if use_lock:
            try:
                await redis.eval(_RELEASE_LUA, 1, lock_key, run_id)
            except Exception:
                logger.warning(f"Pipeline {label}: could not release the lock of run {run_id}", exc_info=True)
        raise

    context: dict[str, Any] = {
        "input": run_input or {},
        "steps": {},
        "cursor": cursor_before,
        "run": {
            "id": run_id,
            "triggerType": trigger_type,
            "firedAt": started.isoformat(),
            "userId": str(user_id),
        },
    }
    step_summaries: list[dict[str, Any]] = []
    status = "failed"
    error: Optional[str] = None
    error_code: Optional[str] = None
    failure_source: Optional[str] = None  # a config failure's cause, when it isn't the pipeline
    output: Any = None
    new_cursor: Optional[str] = None

    try:
        # Validate run input against the pipeline's input schema.
        if pipeline.input_schema and pipeline.input_schema.get("properties"):
            try:
                jsonschema.validate(instance=run_input or {}, schema=pipeline.input_schema)
            except jsonschema.ValidationError as e:
                if trigger_type in _SETUP_INPUT_TRIGGERS:
                    failure_source = setup_input_source(trigger_type, trigger_id)
                raise StepError(
                    f"Run input validation failed: {e.message}",
                    code=(
                        CONFIG_ERROR_CODE if trigger_type in _SETUP_INPUT_TRIGGERS
                        else INPUT_INVALID_CODE
                    ),
                )

        cursor_step_name = None
        cursor_path = None

        for step in pipeline.steps:
            name = step["name"]
            step_type = step["type"]
            summary: dict[str, Any] = {
                "name": name, "type": step_type, "status": "running",
                "startedAt": _now().isoformat(),
            }
            step_summaries.append(summary)
            step_t0 = time.monotonic()
            for_each = step.get("forEach")

            if for_each:
                # forEach: the input is resolved per item, with `item` and
                # `index` in the context; retries apply per item.
                if step_type == "connector":
                    async def run_item(item_input, _step=step):
                        return await _execute_connector_step(
                            _step, item_input, user_id=user_id, user_token=user_token
                        )
                else:
                    async def run_item(item_input, _step=step):
                        # Item execution ids aren't recorded: counts only.
                        return await _execute_function_step(
                            _step, item_input, user_id=user_id, run_id=run_id,
                            depth=exec_depth, summary={}, cancel_on_abort=True,
                        )
                try:
                    result = await _execute_foreach_step(
                        step, context=context, run_item=run_item, summary=summary,
                        log_prefix=f"Pipeline {label} step '{name}'",
                    )
                except StepError as e:
                    summary["durationMs"] = round((time.monotonic() - step_t0) * 1000)
                    summary["status"] = "failed"
                    summary["error"] = str(e)[:2000]  # body-free by construction
                    if e.code:
                        summary["errorCode"] = e.code
                    raise StepError(f"Step '{name}': {e}", code=e.code)
                summary["durationMs"] = round((time.monotonic() - step_t0) * 1000)
                summary["status"] = "succeeded"
                context["steps"][name] = {"output": result}
                continue

            # Resolve input (mapping failure must fail the run BEFORE dispatch).
            try:
                step_input = pm.resolve_field(step, "input", context, default={})
                if step_type == "agent" and "message.$" in step:
                    # Pre-resolve message.$ so the executor sees the final string.
                    step = {**step, "message": pm.evaluate_expression(step["message.$"], context)}
            except Exception as e:
                raise StepError(
                    f"Step '{name}': input mapping failed: {e}", code=CONFIG_ERROR_CODE
                )

            # Cursor injection
            cursor_cfg = step.get("cursor")
            if cursor_cfg:
                cursor_step_name = name
                cursor_path = cursor_cfg["path"]
                param = cursor_cfg["param"]
                if isinstance(step_input, dict) and param not in step_input:
                    value = context["cursor"]
                    if value is None:
                        if "initial.$" in cursor_cfg:
                            value = pm.evaluate_expression(cursor_cfg["initial.$"], context)
                        elif "initial" in cursor_cfg:
                            value = cursor_cfg["initial"]
                    if value is not None:
                        step_input[param] = value

            retry_cfg = step.get("retry") or {}
            max_attempts = retry_cfg.get("maxAttempts", 1)
            if step_type == "agent":
                max_attempts = 1  # agent steps are never retried by the runner (v1)
            backoff = retry_cfg.get("backoff", "none")

            async def dispatch(step=step, step_type=step_type, step_input=step_input,
                               summary=summary):
                if step_type == "connector":
                    return await _execute_connector_step(
                        step, step_input, user_id=user_id, user_token=user_token
                    )
                if step_type == "function":
                    return await _execute_function_step(
                        step, step_input, user_id=user_id, run_id=run_id,
                        depth=exec_depth, summary=summary,
                    )
                if step_type == "query":
                    return await _execute_query_step(step, step_input, user_id=user_id)
                if step_type == "agent":
                    return await _execute_agent_step(
                        step, step_input, user_id=user_id, user_token=user_token,
                        run_id=run_id, agent_depth=agent_depth,
                        pipeline_label=label, summary=summary,
                    )
                if step_type == "load":
                    return await _execute_load_step(
                        step, context=context, user_id=user_id,
                        per_user=bool(pipeline.per_user),
                    )
                raise StepError(  # unreachable post-validation
                    f"Unknown step type '{step_type}'", code=CONFIG_ERROR_CODE
                )

            result: Any = None
            last_err: Optional[StepError] = None
            try:
                result = await _with_retries(
                    dispatch, max_attempts=max_attempts, backoff=backoff, describe=str,
                    log_prefix=f"Pipeline {label} step '{name}'",
                )
            except StepError as e:
                last_err = e

            summary["durationMs"] = round((time.monotonic() - step_t0) * 1000)
            if last_err is not None:
                summary["status"] = "failed"
                summary["error"] = str(last_err)[:2000]
                code = getattr(last_err, "code", None)
                if code:
                    summary["errorCode"] = code
                raise StepError(f"Step '{name}': {last_err}", code=code)

            summary["status"] = "succeeded"
            context["steps"][name] = {"output": result}

            # Candidate cursor: read right after the cursor step succeeds.
            if cursor_cfg and cursor_path:
                candidate = pm.evaluate_expression(cursor_path, {**context, "steps": context["steps"]})
                if candidate is not None:
                    new_cursor = str(candidate)
                # None → leave the bookmark unchanged (never regress on "no data").

        # Final output
        if pipeline.output_mapping:
            output = pm.resolve_field(pipeline.output_mapping, "output", context)
        elif pipeline.steps:
            last_name = pipeline.steps[-1]["name"]
            output = context["steps"].get(last_name, {}).get("output")

        status = "succeeded"

    except StepError as e:
        error = str(e)
        error_code = e.code
        logger.error(f"Pipeline {label} run {run_id} failed: {error}")
    except asyncio.CancelledError:
        # Sync caller's wait_for timed out (or the job was cancelled).
        status = "timed_out"
        running = [s["name"] for s in step_summaries if s.get("status") == "running"]
        error = (
            f"Run timed out after {pipeline.sync_timeout_seconds}s"
            + (f" while executing step '{running[0]}'" if running else "")
            + f". Completed steps had side effects; see run {run_id}."
        )
        for s in step_summaries:
            if s.get("status") == "running":
                s["status"] = "timed_out"
        await _persist_outcome(
            pipeline, user_id, run_id, status, error, None, step_summaries,
            new_cursor=None, t0=t0, use_lock=use_lock, lock_key=lock_key, redis=redis,
        )
        raise
    except Exception as e:  # defensive: mapping/DB bugs must still finalize the run
        error = f"Internal pipeline error: {e}"
        logger.exception(f"Pipeline {label} run {run_id} internal error")

    duration_ms = await _persist_outcome(
        pipeline, user_id, run_id, status, error, output, step_summaries,
        new_cursor=new_cursor if status == "succeeded" else None,
        t0=t0, use_lock=use_lock, lock_key=lock_key, redis=redis,
        error_code=error_code, failure_source=failure_source,
    )

    return {
        "run_id": run_id,
        "status": status,
        "output": output if status == "succeeded" else None,
        "error": error,
        "steps": step_summaries,
        "duration_ms": duration_ms,
    }


async def _persist_outcome(
    pipeline: Pipeline,
    user_id: str,
    run_id: str,
    status: str,
    error: Optional[str],
    output: Any,
    step_summaries: list[dict[str, Any]],
    *,
    new_cursor: Optional[str],
    t0: float,
    use_lock: bool,
    lock_key: str,
    redis,
    error_code: Optional[str] = None,
    failure_source: Optional[str] = None,
) -> int:
    """Finalize the run record, commit/hold cursor state, release the lock, and
    re-enqueue one coalesced fire if any arrived while we ran."""
    duration_ms = round((time.monotonic() - t0) * 1000)
    try:
        if status == "succeeded":
            await _finalize_success(pipeline, user_id, new_cursor)
        elif error_code != INPUT_INVALID_CODE:
            await _finalize_failure(pipeline, user_id, error or status, error_code, failure_source)

        async with AsyncSessionLocal() as db:
            await db.execute(
                update(PipelineRun)
                .where(PipelineRun.run_id == run_id)
                .values(
                    status=status,
                    error=error,
                    output=output if status == "succeeded" else None,
                    steps=step_summaries,
                    cursor_after=new_cursor,
                    completed_at=_now(),
                    duration_ms=duration_ms,
                )
            )
            await db.commit()
    finally:
        if use_lock:
            try:
                await redis.eval(_RELEASE_LUA, 1, lock_key, run_id)
                pending_key = _pending_key(pipeline, user_id)
                pending = await redis.get(pending_key)
                if pending:
                    await redis.delete(pending_key)
                    data = json.loads(pending)
                    from app.services.queue_service import queue_service

                    await queue_service.enqueue_pipeline_run(
                        pipeline_id=str(pipeline.id),
                        run_input=data.get("input"),
                        trigger_type=data.get("trigger_type", TriggerType.API.value),
                        trigger_id=data.get("trigger_id"),
                        user_id=data.get("user_id", str(user_id)),
                    )
                    logger.info(
                        f"Pipeline {pipeline.namespace}/{pipeline.name}: re-enqueued coalesced fire"
                    )
            except Exception:
                logger.exception("Pipeline lock release/coalesce failed")
    return duration_ms


# ---------------------------------------------------------------------------
# Fan-out ("fire"): expand a trigger firing into per-user runs.
# ---------------------------------------------------------------------------


async def _sync_disabled_dates(
    pipeline: Pipeline, rows: list[PipelineCursor], disabled: list[PipelineCursor], now: datetime
) -> None:
    """Keep `disabled_at` in step with the current threshold: a user the
    threshold stops without a failure having recorded it (the threshold was
    lowered) is stopped from now; a user it no longer stops (raised) has no
    stop date. Written through its own session, so the caller's stays read-only."""
    stopped = {r.id for r in disabled}
    start = [r.id for r in disabled if r.disabled_at is None]
    clear = [r.id for r in rows if r.id not in stopped and r.disabled_at is not None]
    if not start and not clear:
        return
    async with AsyncSessionLocal() as db:
        if start:
            await db.execute(
                update(PipelineCursor).where(PipelineCursor.id.in_(start)).values(disabled_at=now)
            )
        if clear:
            await db.execute(
                update(PipelineCursor).where(PipelineCursor.id.in_(clear)).values(disabled_at=None)
            )
        await db.commit()
    for r in disabled:
        if r.disabled_at is None:
            r.disabled_at = now
    logger.info(
        f"Pipeline {pipeline.namespace}/{pipeline.name}: stop date set for {len(start)} "
        f"user(s), cleared for {len(clear)} (disableAfterFailures changed)"
    )


async def enumerate_connected_users(
    db, pipeline: Pipeline, *, honor_backoff: bool = True
) -> list[str]:
    """Users connected to the perUser source connector, minus skip-listed ones
    (disabled users; with `honor_backoff`, users backing off).

    Enumeration depends on the connector's auth type:
    - oauth2_authorization_code → users with a connector_oauth_tokens row;
    - secret-based auth → users holding a PRIVATE Secret named auth.secret;
    - none/sinas_token → rejected at validation, empty here.
    """
    from app.models.connector_oauth_token import ConnectorOAuthToken
    from app.models.secret import Secret

    per_user = pipeline.per_user or {}
    ref = per_user.get("connector", "")
    if "/" not in ref:
        return []
    namespace, name = _split_ref(ref)
    connector = await Connector.get_by_name(db, namespace, name)
    if not connector:
        logger.warning(f"perUser connector '{ref}' not found for pipeline {pipeline.namespace}/{pipeline.name}")
        return []

    auth_type = (connector.auth or {}).get("type", "none")
    if auth_type == "oauth2_authorization_code":
        rows = await db.execute(
            select(ConnectorOAuthToken.user_id).where(
                ConnectorOAuthToken.connector_id == connector.id
            )
        )
        user_ids = [str(r[0]) for r in rows.all()]
    elif auth_type in ("bearer", "basic", "api_key", "oauth2_client_credentials"):
        secret_name = secret_ref_name((connector.auth or {}).get("secret"))
        if not secret_name:
            return []
        rows = await db.execute(
            select(Secret.user_id).where(
                Secret.name == secret_name, Secret.visibility == "private"
            )
        )
        user_ids = [str(r[0]) for r in rows.all() if r[0] is not None]
    else:
        return []

    # Skip users who are disabled (auth/config failures reached the
    # threshold) and, for scheduled fires, users backing off after transient
    # failures. A fire carrying an event (webhook, manual) still runs for a
    # backing-off user, so the event isn't lost.
    if user_ids:
        threshold = per_user.get("disableAfterFailures")
        rows = (
            await db.execute(
                select(PipelineCursor).where(
                    PipelineCursor.pipeline_id == pipeline.id,
                    PipelineCursor.consecutive_failures > 0,
                )
            )
        ).scalars().all()
        now = _now()
        connected = set(user_ids)
        rows = [r for r in rows if str(r.user_id) in connected]
        disabled = [r for r in rows if user_failure_state(r, threshold, now) == USER_STATE_DISABLED]
        waiting = [
            r for r in rows
            if honor_backoff and user_failure_state(r, threshold, now) == USER_STATE_BACKING_OFF
        ]
        if disabled or waiting:
            parts = []
            if disabled:
                parts.append(
                    f"{len(disabled)} disabled after auth/setup failures (until they "
                    "re-credential or are reset)"
                )
            if waiting:
                soonest = min(r.retry_after for r in waiting)
                parts.append(
                    f"{len(waiting)} backing off after transient failures (soonest due "
                    f"{soonest.isoformat(timespec='seconds')})"
                )
            logger.info(
                f"Pipeline {pipeline.namespace}/{pipeline.name}: skipping user(s): "
                + ", ".join(parts)
            )
            skipped = {str(r.user_id) for r in disabled + waiting}
            user_ids = [u for u in user_ids if u not in skipped]
        await _sync_disabled_dates(pipeline, rows, disabled, now)

    return user_ids


async def fire_pipeline(
    namespace: str,
    name: str,
    run_input: Optional[dict[str, Any]],
    *,
    trigger_type: str,
    trigger_id: Optional[str],
    fire_id: Optional[str] = None,
) -> list[str]:
    """Expand a trigger firing into queued run(s). Returns enqueued run job ids.

    Shared pipelines → one run as the pipeline owner. perUser pipelines → one
    run per connected user, each executing as that user (the run job mints the
    user's JWT worker-side, so tokens never sit in Redis job payloads).

    `fire_id` (the fire job's id): each run's ids derive from it and the
    user, so firing again with the same id (the fire job re-run after Redis
    was full mid fan-out) enqueues only the runs that are missing.
    """
    from app.services.queue_service import queue_service

    async with AsyncSessionLocal() as db:
        pipeline = await Pipeline.get_by_name(db, namespace, name)
        if not pipeline or not pipeline.is_active:
            logger.warning(f"fire_pipeline: '{namespace}/{name}' not found or inactive")
            return []

        if pipeline.per_user:
            # Only a scheduled poll waits out a user's backoff: its next fire
            # picks up from the cursor. Other triggers carry an event.
            user_ids = await enumerate_connected_users(
                db, pipeline, honor_backoff=trigger_type == TriggerType.SCHEDULE.value
            )
        else:
            user_ids = [str(pipeline.user_id)]

        job_ids = []
        for uid in user_ids:
            job_id = await queue_service.enqueue_pipeline_run(
                pipeline_id=str(pipeline.id),
                run_input=run_input,
                trigger_type=trigger_type,
                trigger_id=trigger_id,
                user_id=uid,
                dedup_key=f"{fire_id}:{uid}" if fire_id else None,
            )
            job_ids.append(job_id)

    logger.info(f"Pipeline {namespace}/{name}: fired {len(job_ids)} run(s) ({trigger_type})")
    return job_ids


async def mint_run_token(user_id: str) -> Optional[str]:
    """Mint a short-lived JWT for the run's user (scheduler/webhook pattern)."""
    from app.core.auth import create_access_token

    async with AsyncSessionLocal() as db:
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        if not user:
            return None
        return create_access_token(user_id=str(user.id), email=user.email)
