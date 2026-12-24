"""Overlays: adapting a package's resources without forking them.

An overlay layers whitelisted operations over a resource a package
installed (agents, for now); the effective resource is written to the
package's row, which stays the package's, so upgrades keep flowing. Writes
go through OverlayApplier, the path config apply uses too.

Authorization is on the target: writing an overlay needs
sinas.agents/<namespace>/<name>.adapt:all (admins have it through their
wildcard); reading one needs that or read access to the agent.
"""
import uuid
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user_with_permissions, set_permission_used
from app.core.database import get_db
from app.core.permissions import check_permission
from app.models.overlay import Overlay
from app.schemas.overlay import (
    OverlayResponse,
    OverlayStatusResponse,
    OverlayTargetInfoResponse,
    OverlayTargetResponse,
)
from app.schemas.spec.overlay import (
    AGENT_ADAPTABLE_NAMES,
    AGENT_OVERLAY_FIELDS,
    TARGET_KINDS,
    OverlaySpec,
    locked_fields,
)
from app.services.package_dependencies import lock_packages
from app.services.resources import rest
from app.services.resources.overlays import OverlayApplier, compute_status

router = APIRouter(prefix="/overlays", tags=["overlays"])

_applier = OverlayApplier()


def adapt_permission(kind: str, key: str) -> str:
    return f"sinas.{kind}/{key}.adapt:all"


def _authorize_adapt(request: Request, permissions: dict, kind: str, key: str) -> None:
    perm = adapt_permission(kind, key)
    if not check_permission(permissions, perm):
        set_permission_used(request, perm, has_perm=False)
        raise HTTPException(status_code=403, detail=f"Not authorized to adapt this resource (needs {perm})")
    set_permission_used(request, perm, has_perm=True)


def _can_read(permissions: dict, row: Overlay) -> bool:
    return check_permission(
        permissions, adapt_permission(row.target_kind, row.target_key)
    ) or check_permission(permissions, f"sinas.{row.target_kind}/{row.target_key}.read:all")


async def _get(db: AsyncSession, overlay_id: uuid.UUID, permissions: dict) -> Overlay:
    row = await db.get(Overlay, overlay_id, populate_existing=True)
    if row is None or not _can_read(permissions, row):
        raise HTTPException(status_code=404, detail="Overlay not found")
    return row


async def _response(db: AsyncSession, row: Overlay) -> OverlayResponse:
    return OverlayResponse.of(row, await compute_status(db, row))


@router.get("", response_model=list[OverlayResponse])
async def list_overlays(
    kind: Optional[str] = None,
    package: Optional[str] = None,
    key: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Overlays whose target you may read or adapt, each with its status as
    of now. Filter by target kind, package install name, or target key."""
    _user_id, permissions = current_user_data
    stmt = select(Overlay).order_by(Overlay.target_kind, Overlay.target_package, Overlay.target_key)
    if kind:
        stmt = stmt.where(Overlay.target_kind == {"agent": "agents"}.get(kind, kind))
    if package:
        stmt = stmt.where(Overlay.target_package == package)
    if key:
        stmt = stmt.where(Overlay.target_key == key)
    rows = (await db.execute(stmt)).scalars().all()
    return [await _response(db, row) for row in rows if _can_read(permissions, row)]


def _adaptable_values(spec: Any) -> dict[str, Any]:
    data = spec.model_dump(mode="json")
    return {field: data.get(field) for field in AGENT_OVERLAY_FIELDS}


@router.get("/target", response_model=OverlayTargetInfoResponse)
async def get_overlay_target(
    request: Request,
    package: str = Query(..., description="Install name of the package that ships the resource"),
    key: str = Query(..., description="The resource: namespace/name"),
    kind: str = Query("agents"),
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """What adapting a package's resource starts from: the package's values
    for the adaptable fields, the values the resource has now, the fields
    the package locks (`adaptable`), and the overlay's id if there is one.
    Needs adapt or read on the target."""
    from pydantic import ValidationError
    from pydantic.alias_generators import to_camel

    from app.models.package import Package
    from app.services.resources.base import ApplyContext, package_install_of
    from app.services.resources.overlays import _base_spec, _find_unlocked, package_entry
    from app.services.resources.registry import applier_for

    _user_id, permissions = current_user_data
    target_kind = TARGET_KINDS.get(kind)
    if target_kind is None:
        raise HTTPException(status_code=400, detail=f"Overlays can only target agents (for now), not '{kind}'")
    parts = key.split("/")
    if len(parts) != 2 or not all(parts):
        raise HTTPException(status_code=400, detail=f"key must be namespace/name, not '{key}'")
    # The audit log records the permission that actually granted access.
    adapt_perm = adapt_permission(target_kind, key)
    read_perm = f"sinas.{target_kind}/{key}.read:all"
    granted = next((p for p in (adapt_perm, read_perm) if check_permission(permissions, p)), None)
    if granted is None:
        set_permission_used(request, adapt_perm, has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized to read this resource's layers")
    set_permission_used(request, granted, has_perm=True)

    applier = applier_for(target_kind)
    ctx = ApplyContext(db=db, origin="api", dry_run=True)
    installed = (
        await db.execute(select(Package).where(Package.name == package))
    ).scalar_one_or_none()
    base, locked = None, set()
    if installed is not None:
        entry = package_entry(installed, target_kind, key)
        if entry is not None:
            try:
                base = _adaptable_values(_base_spec(applier, entry)[0])
            except ValidationError:
                base = None  # stored YAML the spec no longer reads
            locked = locked_fields(entry.adaptable) or set()
    row = await _find_unlocked(ctx, applier, key)
    effective = _adaptable_values(await applier.current_spec(ctx, row)) if row is not None else None
    overlay = (
        await db.execute(
            select(Overlay.id).where(
                Overlay.target_kind == target_kind, Overlay.target_package == package,
                Overlay.target_key == key,
            )
        )
    ).scalar_one_or_none()
    return OverlayTargetInfoResponse(
        target=OverlayTargetResponse(
            kind=target_kind, package=package, key=key,
            package_name=(installed.package_name or installed.name) if installed is not None else package,
        ),
        package_version=installed.version if installed is not None else None,
        base=base,
        effective=effective,
        owned_by_package=row is not None and package_install_of(row.managed_by) == package,
        adaptable=sorted(AGENT_ADAPTABLE_NAMES),
        locked=sorted(to_camel(f) for f in locked),
        overlay_id=overlay,
    )


@router.get("/{overlay_id}", response_model=OverlayResponse)
async def get_overlay(
    overlay_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    _user_id, permissions = current_user_data
    return await _response(db, await _get(db, overlay_id, permissions))


@router.get("/{overlay_id}/status", response_model=OverlayStatusResponse)
async def get_overlay_status(
    overlay_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """The overlay's status, computed now: applied, redundant, broken (with
    why), dormant (its package isn't installed, or the target isn't the
    package's) or suspended. A conflict a package install found stays until
    the overlay is written again or a later install finds none."""
    _user_id, permissions = current_user_data
    computed = await compute_status(db, await _get(db, overlay_id, permissions))
    return OverlayStatusResponse(
        status=computed.status, status_reason=computed.reason, checked_at=computed.checked_at
    )


@router.post("", response_model=OverlayResponse, status_code=status.HTTP_201_CREATED)
async def create_overlay(
    request: Request,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Adapt a package's resource. One overlay per target: edit the existing
    one instead. The target's effective spec is written at once (unless the
    overlay is dormant: its package isn't installed yet)."""
    user_id, permissions = current_user_data
    spec: OverlaySpec = rest.parse_spec(_applier, body)
    _authorize_adapt(request, permissions, spec.target.kind, spec.target.key)
    ctx = rest.api_context(db, user_id)
    result = await rest.write(_applier, ctx, spec, must_create=True)
    await rest.commit(db, ctx)
    await db.refresh(result.obj)
    return await _response(db, result.obj)


@router.put("/{overlay_id}", response_model=OverlayResponse)
async def update_overlay(
    request: Request,
    overlay_id: uuid.UUID,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Replace the overlay's operations (the whole overlay, as on create).
    Its target can't change: delete it and adapt the other resource."""
    user_id, permissions = current_user_data
    row = await _get(db, overlay_id, permissions)
    _authorize_adapt(request, permissions, row.target_kind, row.target_key)
    data = dict(body)
    data.setdefault("target", {
        "kind": row.target_kind, "package": row.target_package,
        "package_name": row.target_package_name, "key": row.target_key,
    })
    spec: OverlaySpec = rest.parse_spec(_applier, data)
    if (spec.target.kind, spec.target.package, spec.target.key) != (
        row.target_kind, row.target_package, row.target_key
    ):
        raise HTTPException(
            status_code=400,
            detail="An overlay's target can't change: delete it and adapt the other resource",
        )
    ctx = rest.api_context(db, user_id)
    await lock_packages(db)  # before the row lock (lock order: see lock_packages)
    row = await rest.locked(_applier, ctx, row)
    await rest.write(_applier, ctx, spec, existing=row)
    await rest.commit(db, ctx)
    await db.refresh(row)
    return await _response(db, row)


@router.delete("/{overlay_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_overlay(
    request: Request,
    overlay_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Reset to package: the overlay goes (restorable from change history)
    and its target is back to the package's version at once."""
    user_id, permissions = current_user_data
    row = await _get(db, overlay_id, permissions)
    _authorize_adapt(request, permissions, row.target_kind, row.target_key)
    ctx = rest.api_context(db, user_id)
    await lock_packages(db)  # before the row lock (lock order: see lock_packages)
    await _applier.delete(await rest.locked(_applier, ctx, row), ctx)
    await rest.commit(db, ctx)
    return None
