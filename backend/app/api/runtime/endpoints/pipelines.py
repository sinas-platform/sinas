"""Runtime pipeline endpoints — manual runs, run history, replay."""
import asyncio
import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user_with_permissions, set_permission_used
from app.core.database import get_db
from app.core.permissions import check_permission
from app.models.execution import TriggerType
from app.models.pipeline import Pipeline, PipelineCursor, PipelineRun
from app.models.user import User
from app.schemas.pipeline import (
    PipelineFanOutResponse,
    PipelineRunEnqueuedResponse,
    PipelineRunRecord,
    PipelineRunRequest,
    PipelineRunResponse,
    PipelineUserState,
)
# Shared depth resolution with the runtime function endpoints (PR #81 semantics).
from app.api.runtime.endpoints.functions import _resolve_child_depth
from app.services import pipeline_runner
from app.services.pipeline_runner import PipelineBusyError
from app.services.queue_service import queue_service

logger = logging.getLogger(__name__)

router = APIRouter()


def _check_run_permission(permissions: dict, namespace: str, name: str) -> tuple[bool, str]:
    perm_own = f"sinas.pipelines/{namespace}/{name}.run:own"
    return check_permission(permissions, perm_own), perm_own


async def _load_pipeline(db: AsyncSession, namespace: str, name: str) -> Pipeline:
    pipeline = await Pipeline.get_by_name(db, namespace, name)
    if not pipeline:
        raise HTTPException(status_code=404, detail=f"Pipeline '{namespace}/{name}' not found")
    return pipeline


# NOTE: literal-prefix routes (/pipelines/runs/...) are declared before the
# parameterized ones so "runs" is never captured as a namespace.


@router.get("/pipelines/runs/{run_id}", response_model=PipelineRunRecord)
async def get_pipeline_run(
    run_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Fetch one run record (input, per-step summaries, error, cursor movement)."""
    user_id, permissions = current_user_data

    run = (
        await db.execute(select(PipelineRun).where(PipelineRun.run_id == run_id))
    ).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")

    pipeline = (
        await db.execute(select(Pipeline).where(Pipeline.id == run.pipeline_id))
    ).scalar_one_or_none()
    ref = f"{pipeline.namespace}/{pipeline.name}" if pipeline else "?/?"

    read_own = check_permission(permissions, f"sinas.pipelines/{ref}.read:own") if pipeline else False
    read_all = check_permission(permissions, f"sinas.pipelines/{ref}.read:all") if pipeline else False
    if not (read_all or (read_own and str(run.user_id) == user_id)):
        raise HTTPException(status_code=403, detail="Not authorized to read this run")
    set_permission_used(request, f"sinas.pipelines/{ref}.read")

    return PipelineRunRecord.model_validate(run)


@router.post("/pipelines/runs/{run_id}/replay", response_model=PipelineRunEnqueuedResponse, status_code=202)
async def replay_pipeline_run(
    run_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Re-enqueue a run with its stored input (the dead-letter replay path).

    Safe for cursor runs: a failed run never advanced the bookmark.
    """
    user_id, permissions = current_user_data

    run = (
        await db.execute(select(PipelineRun).where(PipelineRun.run_id == run_id))
    ).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")

    pipeline = (
        await db.execute(select(Pipeline).where(Pipeline.id == run.pipeline_id))
    ).scalar_one_or_none()
    if not pipeline:
        raise HTTPException(status_code=404, detail="Pipeline for this run no longer exists")
    if not pipeline.is_active:
        raise HTTPException(status_code=400, detail="Pipeline is inactive")

    ref = f"{pipeline.namespace}/{pipeline.name}"
    run_own = check_permission(permissions, f"sinas.pipelines/{ref}.run:own")
    run_all = check_permission(permissions, f"sinas.pipelines/{ref}.run:all")
    # Replaying someone else's run executes as THAT user — require :all for it.
    if not (run_all or (run_own and str(run.user_id) == user_id)):
        raise HTTPException(status_code=403, detail="Not authorized to replay this run")
    set_permission_used(request, f"sinas.pipelines/{ref}.run")

    job_id = await queue_service.enqueue_pipeline_run(
        pipeline_id=str(pipeline.id),
        run_input=run.input,
        trigger_type=TriggerType.MANUAL.value,
        trigger_id=f"replay:{run_id}",
        user_id=str(run.user_id),
    )
    return PipelineRunEnqueuedResponse(run_id=job_id)


@router.post("/pipelines/{namespace}/{name}/run")
async def run_pipeline_endpoint(
    namespace: str,
    name: str,
    body: PipelineRunRequest,
    request: Request,
    all_users: bool = Query(default=False, alias="allUsers"),
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Manual pipeline run (testing / backfills).

    - sync (default): executes inline and returns the outcome.
    - async: enqueues one run for the calling user, returns 202.
    - ?allUsers=true (perUser pipelines, requires run:all): fans out like a
      trigger firing — one queued run per connected user.
    """
    user_id, permissions = current_user_data
    pipeline = await _load_pipeline(db, namespace, name)
    if not pipeline.is_active:
        raise HTTPException(status_code=400, detail=f"Pipeline '{namespace}/{name}' is inactive")

    allowed, perm = _check_run_permission(permissions, namespace, name)
    if not allowed:
        set_permission_used(request, perm, has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized to run this pipeline")
    set_permission_used(request, perm)

    if all_users:
        if not pipeline.per_user:
            raise HTTPException(status_code=400, detail="?allUsers=true requires a perUser pipeline")
        if not check_permission(permissions, f"sinas.pipelines/{namespace}/{name}.run:all"):
            raise HTTPException(status_code=403, detail="?allUsers=true requires run:all permission")
        job_ids = await pipeline_runner.fire_pipeline(
            namespace, name, body.input,
            trigger_type=TriggerType.MANUAL.value, trigger_id=f"manual:{user_id}",
        )
        return PipelineFanOutResponse(
            runs=[PipelineRunEnqueuedResponse(run_id=j) for j in job_ids],
            users=len(job_ids),
        )

    if body.mode == "async":
        job_id = await queue_service.enqueue_pipeline_run(
            pipeline_id=str(pipeline.id),
            run_input=body.input,
            trigger_type=TriggerType.API.value,
            trigger_id=f"manual:{user_id}",
            user_id=str(user_id),
        )
        return PipelineRunEnqueuedResponse(run_id=job_id)

    # Sync: run inline under the pipeline's sync budget.
    user_token = request.headers.get("authorization", "").replace("Bearer ", "")
    depth = _resolve_child_depth(request)
    try:
        outcome = await asyncio.wait_for(
            pipeline_runner.run_pipeline(
                str(pipeline.id),
                body.input,
                trigger_type=TriggerType.API.value,
                trigger_id=f"manual:{user_id}",
                user_id=str(user_id),
                user_token=user_token,
                exec_depth=depth,
                sync=True,
            ),
            timeout=pipeline.sync_timeout_seconds,
        )
    except PipelineBusyError as e:
        raise HTTPException(
            status_code=409,
            detail=f"A run of this pipeline is already in progress (run_id={e.active_run_id})",
        )
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=504,
            detail=(
                f"Pipeline run exceeded syncTimeoutSeconds ({pipeline.sync_timeout_seconds}s). "
                f"Completed steps had side effects — see GET /pipelines/{namespace}/{name}/runs. "
                "Use mode=async for long runs."
            ),
        )

    return PipelineRunResponse(**outcome)


@router.get("/pipelines/{namespace}/{name}/runs", response_model=list[PipelineRunRecord])
async def list_pipeline_runs(
    namespace: str,
    name: str,
    request: Request,
    status: str = Query(default=None),
    user: str = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """List run records for a pipeline, newest first."""
    user_id, permissions = current_user_data
    pipeline = await Pipeline.get_with_permissions(
        db=db, user_id=user_id, permissions=permissions, action="read",
        namespace=namespace, name=name,
    )
    set_permission_used(request, f"sinas.pipelines/{namespace}/{name}.read")

    stmt = (
        select(PipelineRun)
        .where(PipelineRun.pipeline_id == pipeline.id)
        .order_by(PipelineRun.started_at.desc())
        .limit(limit)
    )
    if status:
        stmt = stmt.where(PipelineRun.status == status)
    if user:
        stmt = stmt.where(PipelineRun.user_id == user)

    runs = (await db.execute(stmt)).scalars().all()
    return [PipelineRunRecord.model_validate(r) for r in runs]


def _user_state(
    row: Optional[PipelineCursor], pipeline: Pipeline, user_id, email: Optional[str],
    *, private: bool = True,
) -> PipelineUserState:
    """`row` None: the user has no state yet (never ran, or never failed).
    `private` False leaves out what only someone who may read the user's
    runs should see (email, cursor, error text)."""
    threshold = (pipeline.per_user or {}).get("disableAfterFailures")
    kind = row.failure_kind if row is not None else None
    current = pipeline_runner.user_failure_state(row, threshold)
    state = PipelineUserState(
        user_id=user_id,
        user_email=email,
        state=current,
        error_class=kind if kind in ("auth", "config", "transient") else None,
        consecutive_failures=(row.consecutive_failures or 0) if row is not None else 0,
        permanent_failures=(row.permanent_failures or 0) if row is not None else 0,
        disable_after_failures=threshold,
        failing_since=row.failing_since if row is not None else None,
        # Only a stopped user has a stop date (a raised threshold may leave one).
        disabled_at=(
            row.disabled_at if row is not None and current == pipeline_runner.USER_STATE_DISABLED
            else None
        ),
        retry_after=row.retry_after if row is not None else None,
        last_error=row.last_error if row is not None else None,
        cursor_value=row.cursor_value if row is not None else None,
        updated_at=row.updated_at if row is not None else None,
    )
    if not private:
        state.user_email = state.last_error = state.cursor_value = None
    return state


async def _load_per_user_pipeline(db: AsyncSession, namespace: str, name: str) -> Pipeline:
    pipeline = await _load_pipeline(db, namespace, name)
    if not pipeline.per_user:
        raise HTTPException(status_code=400, detail=f"Pipeline '{namespace}/{name}' is not a perUser pipeline")
    return pipeline


def _read_scope(request: Request, permissions: dict, namespace: str, name: str) -> str:
    """"all" / "own" by the caller's read permission on the pipeline; 403
    without either. Whose state is read is the row filter's job, not the
    pipeline owner's (a connected user reads their own state on a pipeline
    an admin owns)."""
    ref = f"sinas.pipelines/{namespace}/{name}"
    if check_permission(permissions, f"{ref}.read:all"):
        set_permission_used(request, f"{ref}.read:all")
        return "all"
    if check_permission(permissions, f"{ref}.read:own"):
        set_permission_used(request, f"{ref}.read:own")
        return "own"
    set_permission_used(request, f"{ref}.read:own", has_perm=False)
    raise HTTPException(status_code=403, detail="Not authorized to read this pipeline")


def _state_query(pipeline: Pipeline):
    return (
        select(PipelineCursor, User.email)
        .join(User, User.id == PipelineCursor.user_id, isouter=True)
        .where(PipelineCursor.pipeline_id == pipeline.id)
    )


@router.get("/pipelines/{namespace}/{name}/users", response_model=list[PipelineUserState])
async def list_pipeline_user_states(
    namespace: str,
    name: str,
    request: Request,
    failing: bool = Query(default=False, description="Only users with failed runs"),
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Per-user state of a perUser pipeline: failures, their class, and
    whether the user is backing off or disabled, since when. read:all lists
    every user; read:own only the caller. Most failing first."""
    user_id, permissions = current_user_data
    pipeline = await _load_per_user_pipeline(db, namespace, name)
    scope = _read_scope(request, permissions, namespace, name)

    stmt = _state_query(pipeline).order_by(
        PipelineCursor.permanent_failures.desc(),
        PipelineCursor.consecutive_failures.desc(),
        PipelineCursor.updated_at.desc(),
    )
    if scope == "own":
        stmt = stmt.where(PipelineCursor.user_id == user_id)
    if failing:
        stmt = stmt.where(PipelineCursor.consecutive_failures > 0)
    return [
        _user_state(row, pipeline, row.user_id, email)
        for row, email in (await db.execute(stmt)).all()
    ]


@router.get("/pipelines/{namespace}/{name}/users/me", response_model=PipelineUserState)
async def get_my_pipeline_user_state(
    namespace: str,
    name: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """The caller's own state on a perUser pipeline (read:own). A user with
    no failures, or who never ran, is {"state": "ok"}."""
    user_id, permissions = current_user_data
    pipeline = await _load_per_user_pipeline(db, namespace, name)
    _read_scope(request, permissions, namespace, name)
    found = (
        await db.execute(_state_query(pipeline).where(PipelineCursor.user_id == user_id))
    ).one_or_none()
    if found is None:
        email = (await db.execute(select(User.email).where(User.id == user_id))).scalar_one_or_none()
        return _user_state(None, pipeline, uuid.UUID(str(user_id)), email)
    row, email = found
    return _user_state(row, pipeline, row.user_id, email)


@router.post("/pipelines/{namespace}/{name}/users/{target_user_id}/reset", response_model=PipelineUserState)
async def reset_pipeline_user_state(
    namespace: str,
    name: str,
    target_user_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Clear a user's failure state on a perUser pipeline so the next fire
    runs for them (backing off or disabled alike). The cursor is kept.
    Your own: run:own; another user's: run:all. The answer carries the
    user's email, cursor and error only for a caller who may read them
    (yourself, or read:all)."""
    user_id, permissions = current_user_data
    pipeline = await _load_per_user_pipeline(db, namespace, name)

    own = str(target_user_id) == str(user_id)
    perm = f"sinas.pipelines/{namespace}/{name}.run:{'own' if own else 'all'}"
    if not check_permission(permissions, perm):
        set_permission_used(request, perm, has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized to reset this user's runs")
    set_permission_used(request, perm)

    if not await pipeline_runner.reset_pipeline_user_state(db, pipeline, str(target_user_id)):
        raise HTTPException(status_code=404, detail="No run state for this user on this pipeline")
    await db.commit()
    logger.info(
        f"Pipeline {namespace}/{name}: failure state of user {target_user_id} reset by {user_id}"
    )
    row, email = (
        await db.execute(_state_query(pipeline).where(PipelineCursor.user_id == target_user_id))
    ).one()
    private = own or check_permission(permissions, f"sinas.pipelines/{namespace}/{name}.read:all")
    return _user_state(row, pipeline, row.user_id, email, private=private)
