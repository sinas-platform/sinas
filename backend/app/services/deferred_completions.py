"""Deferred tool rounds — suspend a tool round on completions that arrive later.

The unifying abstraction behind three previously bespoke pause/resume
mechanisms: a tool round can suspend with one or more *pending completions*,
each owned by a pluggable *completer*, and resumes when the last completion
lands (or its deadline passes). One `PendingCompletion` row checkpoints the
whole round.

Completers own three things about an entry: who supplies the result
(a finishing sub-agent job, a human answering over the API, the expiry
sweep), what tool-message `name` the result is recorded under, and what the
result content is when the entry times out. The core is completer-agnostic:
`complete()` persists the tool result, decrements the outstanding count,
and — on the last completion — enqueues the round-resume job
(`execute_agent_delegate_resume_job`, which re-enters
`MessageService._stream_followup_after_tools`).

Kinds today:
- ``sub_agent``  — suspend-on-delegate (issue #90); completed by the child
  agent job's terminal handler via `delegation.on_child_complete`.
- ``human_input`` — the `ask_user` system tool; completed by
  `POST /chats/{id}/pending-input/{tool_call_id}`.
- ``tool_result_review`` — a tool result an on_tool_result hook holds for
  the person's decision; asked and answered like an ask_user question
  (approve / decline, or the tool approval endpoint). Approve: the result
  as the hooks left it; decline or no decision by the deadline: a notice.

Invariants the resume path must keep (verified by tests):
- every tool_call in the suspended assistant message ends up with a tool
  result row before the round resumes — completions and timeouts both write
  the result *first*, in the same transaction that decrements the count;
- the checkpoint outlives the resume enqueue: it is deleted only once the
  resume job is queued (under an idempotent job id), so a failed enqueue is
  retried by the expiry sweep instead of stranding the round.
"""

from __future__ import annotations

import asyncio

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from sqlalchemy import select

logger = logging.getLogger(__name__)

# Enqueueing a finished round's resume: tries while the completing caller's
# token is at hand, before leaving it to the expiry sweep.
_ENQUEUE_ATTEMPTS = 3
_ENQUEUE_BACKOFF_SECONDS = 0.5

# Stream event type announcing any suspension (superset of the older
# delegation_pending event, which is still emitted for delegation rounds).
ROUND_SUSPENDED = "round_suspended"
# Event types after which the enclosing agent job must NOT publish "done" /
# terminate — a resume job owns the rest of the conversation.
SUSPENSION_EVENT_TYPES = frozenset({ROUND_SUSPENDED, "delegation_pending"})
# Published on a suspended round's channel when the round resumes on another
# one ({"type": ROUND_MOVED, "channel_id": <new>}): stream relays follow it.
ROUND_MOVED = "round_moved"

SUB_AGENT = "sub_agent"
HUMAN_INPUT = "human_input"
BACKGROUND_JOB = "background_job"
TOOL_RESULT_REVIEW = "tool_result_review"
# Kinds a person completes: listed as pending inputs, answered over the API.
PERSON_KINDS = frozenset({HUMAN_INPUT, TOOL_RESULT_REVIEW})
REVIEW_OPTIONS = ["approve", "decline"]


@dataclass(frozen=True)
class Completer:
    """How one kind of deferred completion behaves.

    `tool_message_name` names the tool-result Message row (providers echo it
    back); `timeout_content` is the tool result written when the entry's
    deadline passes — the round then resumes with that error, it never hangs.
    """

    kind: str
    tool_message_name: Callable[[dict[str, Any]], Optional[str]]
    timeout_content: Callable[[str, dict[str, Any]], str]


def _sub_agent_name(entry: dict[str, Any]) -> Optional[str]:
    agent = entry.get("agent")
    return f"call_agent_{agent.replace('/', '__')}" if agent else None


_COMPLETERS: dict[str, Completer] = {}


def register_completer(completer: Completer) -> None:
    _COMPLETERS[completer.kind] = completer


def get_completer(kind: str) -> Completer:
    """Look up a completer; unknown kinds degrade to a generic one so a
    checkpoint written by newer code never wedges an older worker."""
    return _COMPLETERS.get(kind) or Completer(
        kind=kind,
        tool_message_name=lambda entry: None,
        timeout_content=lambda tc_id, entry: json.dumps(
            {"error": "Deferred tool call timed out before a result arrived"}
        ),
    )


register_completer(
    Completer(
        kind=SUB_AGENT,
        tool_message_name=_sub_agent_name,
        timeout_content=lambda tc_id, entry: json.dumps(
            {
                "error": "Sub-agent did not report back before the deadline",
                "chat_id": entry.get("sub_chat_id"),
            }
        ),
    )
)

register_completer(
    Completer(
        kind=HUMAN_INPUT,
        tool_message_name=lambda entry: "ask_user",
        timeout_content=lambda tc_id, entry: json.dumps(
            {
                "error": (
                    "The user did not answer within the time limit. Continue "
                    "with the information you have, state the assumption you "
                    "are making, or finish and let the user follow up."
                ),
                "timed_out": True,
            }
        ),
    )
)


register_completer(
    Completer(
        kind=BACKGROUND_JOB,
        tool_message_name=lambda entry: "run_in_background",
        timeout_content=lambda tc_id, entry: json.dumps(
            {
                "error": (
                    "The background run did not finish before the deadline. "
                    "Check background_job_status for a late result, or run it again."
                ),
                "job_id": entry.get("job_id"),
                "timed_out": True,
            }
        ),
    )
)


register_completer(
    Completer(
        kind=TOOL_RESULT_REVIEW,
        tool_message_name=lambda entry: entry.get("tool_name"),
        # No decision by the deadline: declined, as an approval expires.
        timeout_content=lambda tc_id, entry: entry.get("notice") or "Tool result withheld",
    )
)


def result_review_entry(
    *, tool_name: str, arguments: Any, content: str, reason: Optional[str], notice: str
) -> dict[str, Any]:
    """The pending entry for a tool result held for the person's decision.
    `content` is what the model sees on approval, `notice` otherwise."""
    from app.core.config import settings

    question = f"Share the result of {tool_name} with the agent?"
    if reason:
        question += f" {reason}"
    entry: dict[str, Any] = {
        "completer": TOOL_RESULT_REVIEW,
        "question": question,
        "options": list(REVIEW_OPTIONS),
        "reason": reason,
        "tool_name": tool_name,
        "arguments": arguments,
        "result": content,
        "notice": notice,
    }
    deadline = deadline_from_now(settings.tool_approval_timeout_seconds)
    if deadline:
        entry["expires_at"] = deadline
    return entry


def review_event(tool_call_id: str, entry: dict[str, Any]) -> dict[str, Any]:
    """The input_required event announcing a held result."""
    return {
        "type": "input_required",
        "kind": "tool_result",
        "tool_call_id": tool_call_id,
        "question": entry["question"],
        "options": entry["options"],
        "expires_at": entry.get("expires_at"),
        "reason": entry.get("reason"),
        "tool_name": entry.get("tool_name"),
        "result": entry.get("result"),
    }


def review_decision(answer: Any) -> Optional[bool]:
    """approve → True, decline → False, anything else → None."""
    if isinstance(answer, bool):
        return answer
    value = str(answer or "").strip().lower()
    if value in ("approve", "approved", "yes"):
        return True
    if value in ("decline", "declined", "reject", "rejected", "no"):
        return False
    return None


def _review_content(entry: dict[str, Any], content: str) -> str:
    """What a review's completion puts before the model: the held result
    when the person approved ({"answer": "approve"}), else the notice."""
    try:
        answer = json.loads(content).get("answer")
    except (ValueError, TypeError, AttributeError):
        answer = None
    if review_decision(answer) is True:
        return entry.get("result") or ""
    return entry.get("notice") or "Tool result withheld"


def entry_kind(entry: dict[str, Any]) -> str:
    """Completer kind of a pending entry. Checkpoint rows written before the
    unification carry no "completer" key — they were all delegations."""
    return entry.get("completer") or SUB_AGENT


def _min_entry_expiry(pending: dict[str, Any]) -> Optional[datetime]:
    deadlines = []
    for entry in (pending or {}).values():
        raw = entry.get("expires_at")
        if raw:
            try:
                deadlines.append(datetime.fromisoformat(raw))
            except ValueError:
                logger.warning("Unparseable entry expires_at %r — ignoring", raw)
    return min(deadlines) if deadlines else None


def deadline_from_now(timeout_seconds: int) -> Optional[str]:
    """ISO deadline `timeout_seconds` from now; None disables expiry (<= 0)."""
    if not timeout_seconds or timeout_seconds <= 0:
        return None
    return (datetime.now(timezone.utc) + timedelta(seconds=timeout_seconds)).isoformat()


async def suspend_round(
    db,
    *,
    chat_id: str,
    user_id: str,
    channel_id: str,
    entries: dict[str, dict[str, Any]],
    conversation_context: dict[str, Any],
):
    """Persist a checkpoint for a suspending tool round.

    `entries`: {tool_call_id: {"completer": kind, ...payload,
    "expires_at": iso-datetime?}}. The row must exist before any completer
    is started (e.g. before child jobs are enqueued) — a fast completion
    must never race a checkpoint that isn't there yet. Returns the row.
    """
    from app.models.pending_completion import PendingCompletion

    row = PendingCompletion(
        chat_id=chat_id,
        user_id=user_id,
        channel_id=channel_id,
        pending=entries,
        results={},
        remaining=len(entries),
        conversation_context=conversation_context,
        expires_at=_min_entry_expiry(entries),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    logger.info(
        "Suspended chat %s on %d pending completion(s) [%s] (pending_completion=%s)",
        chat_id,
        len(entries),
        ", ".join(sorted({entry_kind(e) for e in entries.values()})),
        row.id,
    )
    return row


async def _screened_content(pending_completion_id: str, tool_call_id: str, content: str):
    """`content` as the agent's on_tool_result hooks leave it (a
    ResultVerdict, or None when there is nothing to screen) — before the
    locked write, so a slow hook never holds the checkpoint row. A
    completion that turns out not to be pending, or a held result's
    decision, is left alone."""
    from app.core.database import AsyncSessionLocal
    from app.models.chat import Message
    from app.models.pending_completion import PendingCompletion
    from app.services.hook_service import ToolResultScreen

    try:
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    select(PendingCompletion).where(PendingCompletion.id == pending_completion_id)
                )
            ).scalar_one_or_none()
            entry = (row.pending or {}).get(tool_call_id) if row else None
            if entry is None or entry_kind(entry) == TOOL_RESULT_REVIEW:
                return None
            screen = await ToolResultScreen.for_chat(db, row.chat_id, row.user_id)
            if screen is None:
                return None
            tool_name = get_completer(entry_kind(entry)).tool_message_name(entry) or ""
            # The call's arguments, from the assistant message that made it.
            arguments: Any = {}
            calls = await db.execute(
                select(Message.tool_calls)
                .where(
                    Message.chat_id == row.chat_id,
                    Message.role == "assistant",
                    Message.tool_calls.isnot(None),
                )
                .order_by(Message.created_at.desc())
                .limit(10)
            )
            for tool_calls in calls.scalars():
                call = next((tc for tc in tool_calls or [] if tc.get("id") == tool_call_id), None)
                if call is not None:
                    arguments = (call.get("function") or {}).get("arguments", "")
                    tool_name = (call.get("function") or {}).get("name") or tool_name
                    break
    except Exception:
        logger.exception("Could not prepare on_tool_result hooks for %s", tool_call_id)
        return None
    verdict = await screen.screen(tool_call_id, tool_name, arguments, content)
    verdict.tool_name = tool_name
    verdict.arguments = arguments
    return verdict


async def complete(
    pending_completion_id: str,
    tool_call_id: str,
    content: str,
    *,
    user_token: str,
    resume_channel_id: Optional[str] = None,
    screen: bool = True,
) -> dict[str, Any]:
    """Record one finished completion; when it is the last, resume the round.

    Writes the result as the parent's tool-role Message row (the source the
    follow-up LLM turn is rebuilt from) in the same transaction that
    decrements the outstanding count, then — on the last completion —
    enqueues the resume job (idempotent job id), deleting the checkpoint only
    once it is queued; if queueing fails, the expiry sweep retries it. Concurrency-safe via
    SELECT ... FOR UPDATE on the checkpoint row; a completion for an entry
    that is no longer pending (double delivery, already expired) is a no-op.

    `resume_channel_id`: publish the resumed conversation to this fresh
    channel instead of the suspended round's original one — for completions
    arriving over the API long after the original stream closed (mirrors the
    approval flow's reconnect contract).

    `screen`: run the agent's on_tool_result hooks over `content` first (a
    sub-agent's reply, a background run's output, an answer); False for
    the notices Sinas writes itself (a deadline passing).

    Returns {"status": "completed" | "held" | "not_found" | "unknown_tool_call",
    "resumed": bool, "channel_id": the resume channel when resumed}. "held":
    an on_tool_result hook holds the result for the person's decision — the
    entry now waits on that (see TOOL_RESULT_REVIEW).
    """
    from app.core.database import AsyncSessionLocal
    from app.models.chat import Message
    from app.models.pending_completion import PendingCompletion

    verdict = await _screened_content(pending_completion_id, tool_call_id, content) if screen else None
    if verdict is not None:
        content = verdict.content

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(PendingCompletion)
            .where(PendingCompletion.id == pending_completion_id)
            .with_for_update()
        )
        row = result.scalar_one_or_none()
        if not row:
            logger.warning(
                "PendingCompletion %s not found for tool_call %s — round already resumed or cleaned up",
                pending_completion_id,
                tool_call_id,
            )
            return {"status": "not_found", "resumed": False}

        entry = (row.pending or {}).get(tool_call_id)
        if entry is None:
            logger.warning(
                "tool_call %s is not pending on completion %s — duplicate delivery or already expired",
                tool_call_id,
                pending_completion_id,
            )
            return {"status": "unknown_tool_call", "resumed": False}

        completer = get_completer(entry_kind(entry))
        tool_name = completer.tool_message_name(entry)

        if verdict is not None and verdict.held:
            # An on_tool_result hook holds this result for the person: the
            # entry becomes a review (the round keeps waiting on it), asked
            # on the round's channel like an ask_user question.
            review = result_review_entry(
                tool_name=verdict.tool_name or tool_name or "",
                arguments=verdict.arguments or "",
                content=verdict.content,
                reason=verdict.reason,
                notice=verdict.notice,
            )
            pending = dict(row.pending or {})
            pending[tool_call_id] = review
            row.pending = pending
            row.expires_at = _min_entry_expiry(pending)
            row_id, channel_id = str(row.id), row.channel_id
            await db.commit()
            try:
                from app.services.stream_relay import stream_relay

                await stream_relay.publish(
                    channel_id, {**review_event(tool_call_id, review), "pending_completion_id": row_id}
                )
                # What the round waits on now, so a stream following it
                # knows when that is the person alone.
                await stream_relay.publish(channel_id, {
                    "type": ROUND_SUSPENDED,
                    "pending_completion_id": row_id,
                    "tool_call_ids": list(pending),
                    "channel_id": channel_id,
                })
            except Exception:
                logger.debug("Could not publish the held result's question to %s", channel_id)
            return {"status": "held", "resumed": False, "channel_id": channel_id}

        if entry_kind(entry) == TOOL_RESULT_REVIEW:
            # The person's decision on a held result: the result, or the notice.
            content = _review_content(entry, content)

        # Persist the tool result on the parent conversation NOW, in this
        # transaction — the resume job rebuilds messages from the DB, and an
        # assistant tool_calls message must never be left without results.
        db.add(
            Message(
                chat_id=row.chat_id,
                role="tool",
                content=content,
                tool_call_id=tool_call_id,
                name=tool_name,
            )
        )

        # JSON columns need reassignment (in-place mutation isn't tracked).
        results = dict(row.results or {})
        results[tool_call_id] = content
        row.results = results
        pending = dict(row.pending or {})
        pending.pop(tool_call_id, None)
        row.pending = pending
        row.remaining = row.remaining - 1
        row.expires_at = _min_entry_expiry(pending)

        is_last = row.remaining <= 0
        ctx = row.conversation_context
        chat_id, user_id, channel_id = str(row.chat_id), str(row.user_id), row.channel_id
        row_id = str(row.id)
        resume_channel = None
        if is_last:
            # A delegated child in "block" mode has its parent waiting on the
            # child's ORIGINAL channel for the reply and `done`: resume there,
            # whatever fresh channel the completing caller offered (the answer
            # API returns the channel actually used). A "suspend"-mode child
            # reports to its parent's checkpoint instead, so a fresh channel
            # is fine.
            blocking_parent = (ctx or {}).get("delegation_depth", 0) > 0 and not (
                ctx or {}
            ).get("parent_pending_delegation_id")
            resume_channel = (
                channel_id if blocking_parent else (resume_channel_id or channel_id)
            )
            # The checkpoint stays (nothing left pending) until the resume is
            # queued: if queueing fails, the expiry sweep retries it — an
            # answer is never stranded with no continuation.
            row.channel_id = resume_channel
        await db.commit()

    # Progressive UX: close this tool call on the suspended round's stream
    # now, even though the conversation only continues on the last landing.
    try:
        from app.services.stream_relay import stream_relay

        await stream_relay.publish(
            channel_id,
            {
                "type": "tool_end",
                "tool_call_id": tool_call_id,
                "name": tool_name,
                "result": content,
            },
        )
    except Exception:
        logger.debug("Could not publish deferred tool_end to %s", channel_id)

    if is_last and resume_channel != channel_id:
        # The round continues on another channel (an answer's fresh one):
        # tell whoever still reads the round's own channel — a stream kept
        # open on a round that also waited on background work — to move
        # over, rather than wait for a reply that will never arrive here.
        try:
            from app.services.stream_relay import stream_relay

            await stream_relay.publish(
                channel_id, {"type": ROUND_MOVED, "channel_id": resume_channel}
            )
        except Exception:
            logger.debug("Could not announce the resume channel on %s", channel_id)

    if not is_last:
        return {"status": "completed", "resumed": False}

    # A few quick tries while this caller's token is still at hand: the
    # sweep's retry has none (like an expiry), so tools needing the user's
    # token fail in a round it resumes.
    for attempt in range(_ENQUEUE_ATTEMPTS):
        if attempt:
            await asyncio.sleep(_ENQUEUE_BACKOFF_SECONDS * attempt)
        if await _enqueue_resume(row_id, chat_id, user_id, user_token, resume_channel, ctx):
            logger.info(
                "All pending completions landed for chat %s — resume job enqueued", chat_id
            )
            return {"status": "completed", "resumed": True, "channel_id": resume_channel}
    # Not queued yet: the expiry sweep retries it, on the same channel.
    return {
        "status": "completed",
        "resumed": False,
        "resume_pending": True,
        "channel_id": resume_channel,
    }


async def _enqueue_resume(
    row_id: str, chat_id: str, user_id: str, user_token: str, channel_id: str, ctx
) -> bool:
    """Queue the continuation of a fully completed checkpoint, then drop the
    checkpoint. Idempotent: the job id is derived from the checkpoint, so a
    retry (expiry sweep) or a racing second attempt can't queue it twice.
    On failure the checkpoint stays for the sweep to retry; returns False."""
    from app.core.auth import bind_api_key, current_api_key_id, reset_api_key
    from app.core.database import AsyncSessionLocal
    from app.models.pending_completion import PendingCompletion
    from app.services.queue_service import queue_service

    # The resumed run acts through the key the round ran under — including
    # "none" (a stored None) — not through whoever completed it. Only
    # checkpoints from before the key was recorded fall back to the caller's.
    stored = (ctx or {})
    key_token = bind_api_key(stored["api_key_id"] if "api_key_id" in stored else current_api_key_id())
    try:
        await queue_service.enqueue_agent_delegate_resume(
            chat_id=chat_id,
            user_id=user_id,
            user_token=user_token,
            channel_id=channel_id,
            conversation_context=ctx,
            job_id=f"resume-{row_id}",
        )
    except Exception:
        logger.exception(
            "Could not queue the continuation of checkpoint %s; the sweep will retry", row_id
        )
        return False
    finally:
        reset_api_key(key_token)

    async with AsyncSessionLocal() as db:
        row = await db.get(PendingCompletion, row_id)
        if row is not None and row.remaining <= 0:
            await db.delete(row)
            await db.commit()
    return True


async def list_pending_inputs(db, chat_id: str) -> list[dict[str, Any]]:
    """Open ask_user questions for a chat, oldest first, and tool results
    held for the person's decision (kind "tool_result", with the reason,
    the tool and the held result).

    [{pending_completion_id, tool_call_id, question, options, expires_at,
    created_at}] — the queryable surface behind GET pending-input and the
    chat detail response.
    """
    from app.models.pending_completion import PendingCompletion

    result = await db.execute(
        select(PendingCompletion)
        .where(PendingCompletion.chat_id == chat_id)
        .order_by(PendingCompletion.created_at)
        # complete() resolves entries in its own session: a row this session
        # loaded before must be re-read, not served from its identity map.
        .execution_options(populate_existing=True)
    )
    out: list[dict[str, Any]] = []
    for row in result.scalars().all():
        for tool_call_id, entry in (row.pending or {}).items():
            kind = entry_kind(entry)
            if kind not in PERSON_KINDS:
                continue
            item = {
                "pending_completion_id": str(row.id),
                "tool_call_id": tool_call_id,
                "question": entry.get("question", ""),
                "options": entry.get("options"),
                "expires_at": entry.get("expires_at"),
                "created_at": row.created_at,
            }
            if kind == TOOL_RESULT_REVIEW:
                item.update({
                    "kind": "tool_result",
                    "reason": entry.get("reason"),
                    "tool_name": entry.get("tool_name"),
                    "result": entry.get("result"),
                })
            out.append(item)
    return out


async def expire_due(now: Optional[datetime] = None) -> int:
    """Resolve every pending thing whose deadline has passed. Returns count.

    - Pending completions: each overdue entry gets its completer's timeout
      content as the tool result, through the same `complete()` path — so
      the last timeout resumes the round like any other completion. The
      resume runs without a user token; follow-up tool calls that need one
      will fail with auth errors the model can report.
    - Pending tool approvals: still-unanswered rows past their deadline are
      auto-rejected (approved=False), same terminal state as a user
      rejection. Expiring the last open ask of a round resumes it, so the
      expired calls get a rejection result the model can react to.

    Runs from the worker cron sweep. Safe to run concurrently: `complete()`
    locks per row, and an entry that lands in between is skipped.
    """
    import uuid

    from app.core.database import AsyncSessionLocal
    from app.models.chat import Chat
    from app.models.pending_approval import PendingToolApproval
    from app.models.pending_completion import PendingCompletion
    from app.services import approval_rules
    from app.services.queue_service import queue_service

    now = now or datetime.now(timezone.utc)
    resolved = 0

    overdue: list[tuple[str, str, dict[str, Any]]] = []
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(PendingCompletion).where(PendingCompletion.expires_at <= now)
        )
        for row in result.scalars().all():
            for tool_call_id, entry in (row.pending or {}).items():
                raw = entry.get("expires_at")
                if not raw:
                    continue
                try:
                    deadline = datetime.fromisoformat(raw)
                except ValueError:
                    continue
                if deadline <= now:
                    overdue.append((str(row.id), tool_call_id, dict(entry)))

    for row_id, tool_call_id, entry in overdue:
        completer = get_completer(entry_kind(entry))
        outcome = await complete(
            row_id,
            tool_call_id,
            completer.timeout_content(tool_call_id, entry),
            user_token="",
            screen=False,
        )
        if outcome["status"] == "completed":
            resolved += 1
            logger.info(
                "Expired pending completion entry %s (%s) on %s",
                tool_call_id,
                entry_kind(entry),
                row_id,
            )

    # Checkpoints whose every completion landed but whose continuation could
    # not be queued (queue down at the time): queue it now.
    async with AsyncSessionLocal() as db:
        stranded = (
            await db.execute(select(PendingCompletion).where(PendingCompletion.remaining <= 0))
        ).scalars().all()
        stranded = [
            (str(r.id), str(r.chat_id), str(r.user_id), r.channel_id, r.conversation_context)
            for r in stranded
        ]
    for row_id, chat_id, user_id, channel_id, ctx in stranded:
        if await _enqueue_resume(row_id, chat_id, user_id, "", channel_id, ctx):
            resolved += 1
            logger.info("Queued the stranded continuation of checkpoint %s", row_id)

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(PendingToolApproval)
            .where(
                PendingToolApproval.approved.is_(None),
                PendingToolApproval.expires_at <= now,
            )
            .with_for_update(skip_locked=True)
        )
        expired = result.scalars().all()
        # Expiring the last open ask of a round resumes it: the approved
        # calls run, the expired (and rejected) ones are answered as
        # rejected, and the model reacts. The resume is queued BEFORE the
        # rows are recorded as rejected, so a queue failure leaves them for
        # the next sweep to retry instead of stranding the round.
        from app.core.auth import bind_api_key, reset_api_key

        failed_rounds: set = set()
        queued_rounds: set = set()
        for approval in expired:
            round_id = approval.message_id
            if round_id in queued_rounds or round_id in failed_rounds:
                continue
            decision = await approval_rules.round_decision(db, approval)
            if not decision:
                continue
            chat = await db.get(Chat, approval.chat_id)
            if chat is None:
                continue
            # The run acts through the key the round ran under (stored with
            # the approval), not through the owner's full permissions.
            ctx = approval.conversation_context or {}
            key_token = bind_api_key(ctx.get("api_key_id"))
            try:
                await queue_service.enqueue_agent_resume(
                    chat_id=str(chat.id),
                    user_id=str(approval.user_id),
                    user_token="",
                    pending_approval_id=str(approval.id),
                    approved=bool(decision["approved_ids"]),
                    channel_id=approval_rules.round_channel_id(approval),
                    agent=f"{chat.agent_namespace}/{chat.agent_name}" if chat.agent_name else None,
                    rejected_tool_call_ids=decision["rejected_ids"],
                    job_id=approval_rules.round_job_id(approval),
                )
                queued_rounds.add(round_id)
            except Exception:
                failed_rounds.add(round_id)
                logger.exception(
                    "Could not resume the round of expired approval %s; the sweep will retry", approval.id
                )
            finally:
                reset_api_key(key_token)

        for approval in expired:
            if approval.message_id in failed_rounds:
                continue  # still open: retried by the next sweep
            approval.approved = False
            resolved += 1
            logger.info(
                "Expired pending approval %s (tool_call %s) — auto-rejected",
                approval.id,
                approval.tool_call_id,
            )
        await db.commit()

    return resolved
