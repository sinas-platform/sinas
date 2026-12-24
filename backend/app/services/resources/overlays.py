"""Overlays applier.

An overlay is an org-owned resource (REST, console, config apply; never a
package) that adapts one resource a package installed. Writing one
re-derives the target's effective spec: the package's spec (from the
install's stored, substituted YAML) with the overlay layered on, written to
the package's row through the target kind's applier, so it gets the same
validation and reference checks as any write and a revision of its own
(cause "overlay:<id>"). The row stays the package's. Deleting the overlay
puts the package's version back ("Reset to package").

A package install or upgrade layers the overlay itself (ResourceApplier.
layered), so an upgrade never drops it.

The overlay applies only while its target belongs to that install of that
package (declared name included); otherwise it is dormant and applies once
it does. Its status is computed when it is read.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from pydantic import ValidationError
from sqlalchemy import select

from app.models.overlay import Overlay
from app.models.package import Package
from app.schemas.spec.overlay import OverlaySpec, locked_fields
from app.services.resources.base import (
    ApplierError,
    ApplyContext,
    ApplyResult,
    ResourceApplier,
    package_install_of,
)

APPLIED, REDUNDANT, CONFLICT, BROKEN, DORMANT, SUSPENDED = (
    "applied", "redundant", "conflict", "broken", "dormant", "suspended",
)


@dataclass
class OverlayLayer:
    """What layering needs of an overlay, stored or about to be."""

    key: str
    operations: dict[str, Any]
    package_name: str
    id: Optional[Any] = None
    status: Optional[str] = None

    def binds(self, package_name: str) -> bool:
        """Applies to an install of this declared package only."""
        return self.package_name == package_name

    @property
    def suspended(self) -> bool:
        return self.status == SUSPENDED

    @classmethod
    def of(cls, row: Overlay) -> "OverlayLayer":
        return cls(
            key=row.key, operations=dict(row.operations or {}),
            package_name=row.target_package_name, id=row.id, status=row.status,
        )


async def overlay_for(ctx: ApplyContext, kind: str, install: str, key: str) -> Optional[OverlayLayer]:
    """The overlay targeting (kind, install, key): one being written in this
    apply if any (ctx.pending_overlays), else the stored one."""
    from app.models.overlay import overlay_key

    okey = overlay_key(kind, install, key)
    if okey in ctx.pending_overlays:
        return ctx.pending_overlays[okey]
    row = (
        await ctx.db.execute(
            select(Overlay).where(
                Overlay.target_kind == kind, Overlay.target_package == install,
                Overlay.target_key == key,
            )
        )
    ).scalar_one_or_none()
    return OverlayLayer.of(row) if row is not None else None


# --------------------------------------------------------------- the package's side


@dataclass
class PackageEntry:
    """A resource as the installed package declares it."""

    declared: dict[str, Any]  # config form, as config apply validates it
    adaptable: Any = None


def package_entry(package: Package, kind: str, key: str) -> Optional[PackageEntry]:
    """The package's declaration of the target, re-derived from the YAML the
    install stored (variables already substituted), or None if it doesn't
    ship it."""
    import yaml

    from app.schemas.config import SinasConfig

    if kind != "agents":
        return None
    try:
        config = SinasConfig(**yaml.safe_load(package.source_yaml))
    except Exception:
        return None
    for item in config.spec.agents:
        if f"{item.namespace}/{item.name}" == key:
            declared = item.model_dump(exclude_none=True)
            adaptable = declared.pop("adaptable", None)
            return PackageEntry(declared=declared, adaptable=adaptable)
    return None


@dataclass
class Target:
    """An overlay's target as it stands: the row and the package, or why
    the overlay doesn't apply (dormant / broken)."""

    row: Any = None
    package: Optional[Package] = None
    entry: Optional[PackageEntry] = None
    status: Optional[str] = None  # DORMANT / BROKEN when it can't apply
    reason: Optional[str] = None


async def resolve_target(
    ctx: ApplyContext, kind: str, install: str, key: str, package_name: str, *, lock: bool = False,
) -> Target:
    from app.services.resources.registry import applier_for

    package = (
        await ctx.db.execute(select(Package).where(Package.name == install))
    ).scalar_one_or_none()
    if package is None:
        return Target(status=DORMANT, reason=f"package '{install}' isn't installed")
    declared_name = package.package_name or package.name
    if declared_name != package_name:
        return Target(
            package=package, status=DORMANT,
            reason=f"'{install}' is installed from package '{declared_name}', not '{package_name}'",
        )
    applier = applier_for(kind)
    if lock:
        row = await applier.find(ctx, key)
    else:
        row = await _find_unlocked(ctx, applier, key)
    entry = package_entry(package, kind, key)
    if row is not None and package_install_of(row.managed_by) != install:
        detached = getattr(row, "detached_from", None)
        how = "was detached from the package" if detached else "isn't the package's"
        return Target(
            row=row, package=package, status=DORMANT,
            reason=f"{applier.label} '{key}' {how}",
        )
    if entry is None:
        return Target(
            row=row, package=package, status=BROKEN,
            reason=f"package '{install}' ({declared_name} {package.version}) doesn't ship "
            f"{applier.noun} '{key}'",
        )
    if row is None:
        return Target(
            package=package, entry=entry, status=DORMANT,
            reason=f"{applier.label} '{key}' isn't installed",
        )
    return Target(row=row, package=package, entry=entry)


async def _find_unlocked(ctx: ApplyContext, applier: ResourceApplier, key: str) -> Any:
    namespace, name = key.split("/", 1)
    return (
        await ctx.db.execute(
            select(applier.model).where(applier.model.namespace == namespace, applier.model.name == name)
        )
    ).scalar_one_or_none()


def _base_spec(applier: ResourceApplier, target: Target) -> tuple[Any, set[str]]:
    """The package's spec for the target, and the operator-state fields it
    leaves to the row (as config apply's `keep`)."""
    from pydantic.alias_generators import to_camel

    declared = target.entry.declared
    spec = applier.spec_model.model_validate(declared)
    keep = {f for f in applier.keep_unless_declared if to_camel(f) not in declared}
    return spec, keep


def package_context(
    ctx: ApplyContext, target: Target, kind: str, key: str, pending: dict[str, Any], cause: str,
) -> ApplyContext:
    """The context the target's re-derivation writes under: the package's
    own (the row stays the package's), for the actor who wrote the overlay.
    `pending`: the overlay being written (or None, removed), by its key."""
    package = target.package
    return ApplyContext(
        db=ctx.db,
        origin="package",
        actor_user_id=ctx.actor_user_id,
        owner_user_id=ctx.owner_user_id,
        managed_by=target.row.managed_by,
        config_name=target.row.config_name,
        dry_run=ctx.dry_run,
        effects=ctx.effects,
        cause=cause,
        package_name=package.package_name or package.name,
        adaptable={(kind, key): target.entry.adaptable},
        pending_overlays=pending,
        pending_references=ctx.pending_references,
        _actor_email=ctx._actor_email,
    )


# --------------------------------------------------------------- status


@dataclass
class OverlayStatus:
    status: str
    reason: Optional[str] = None
    checked_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


async def compute_status(
    db, row: Overlay, *, honor_suspended: bool = True, previous_base: Any = None,
) -> OverlayStatus:
    """The overlay's status now, on read:

    - suspended: an operator suspended it (kept until it is written again);
    - dormant: the target's package isn't installed (under that name, from
      that declared package), or the target isn't the package's;
    - broken: the package no longer ships the target, locks a field the
      overlay uses, an `add` names something that doesn't exist, or the
      adapted resource doesn't validate;
    - conflict: the package changed a field the overlay sets, against
      `previous_base` (the package's spec before an upgrade; given by the
      package check, never on a plain read);
    - redundant: an `add` the package ships itself, a `remove` of something
      it doesn't have;
    - applied: everything applies.
    """
    from app.services.resources.agent_overlay import (
        conflicts,
        layer_agent,
        redundancies,
    )
    from app.services.resources.registry import applier_for

    if honor_suspended and row.status == SUSPENDED:
        return OverlayStatus(SUSPENDED, row.status_reason)
    ctx = ApplyContext(db=db, origin="api", dry_run=True)
    target = await resolve_target(
        ctx, row.target_kind, row.target_package, row.target_key, row.target_package_name
    )
    if target.status is not None:
        return OverlayStatus(target.status, target.reason)
    applier = applier_for(row.target_kind)
    operations = dict(row.operations or {})
    try:
        base, _keep = _base_spec(applier, target)
        effective = layer_agent(
            base, operations, locked_fields(target.entry.adaptable), label="the overlay"
        )
        # Only what the overlay adds is checked: the package's own
        # references are the package's business.
        await applier.check_new_references(effective, ctx, base)
    except (ApplierError, ValidationError) as e:
        return OverlayStatus(BROKEN, str(e))
    if previous_base is not None:
        found = conflicts(previous_base, base, operations)
        if found:
            return OverlayStatus(CONFLICT, "; ".join(found))
    found = redundancies(base, operations)
    if found:
        return OverlayStatus(REDUNDANT, "; ".join(found))
    return OverlayStatus(APPLIED)


# --------------------------------------------------------------- applier


class OverlayApplier(ResourceApplier[OverlaySpec]):
    kind = "overlays"
    label = "Overlay"
    noun = "overlay"
    config_section = "overlays"
    spec_model = OverlaySpec
    model = Overlay
    # deleted_with_package stays on: no package owns an overlay (packages
    # never declare one), so an uninstall finds none to delete, while a
    # config apply with prune removes one its file no longer declares.
    takes_package_lock = True

    def key_of(self, spec: OverlaySpec) -> str:
        return spec.key

    def key_of_row(self, row: Overlay) -> str:
        return row.key

    def config_key(self, item: Any) -> str:
        return item.key

    async def find(self, ctx: ApplyContext, key: str) -> Overlay | None:
        kind, package, target_key = key.split(":", 2)
        return (
            await ctx.db.execute(
                select(Overlay)
                .where(
                    Overlay.target_kind == kind, Overlay.target_package == package,
                    Overlay.target_key == target_key,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

    def spec_from_row(self, row: Overlay) -> OverlaySpec:
        data = {
            "target": {
                "kind": row.target_kind, "package": row.target_package,
                "package_name": row.target_package_name, "key": row.target_key,
            },
            "description": row.description,
            **(row.operations or {}),
        }
        try:
            return OverlaySpec.model_validate(data)
        except ValidationError:  # stored data the spec no longer accepts
            return OverlaySpec.model_construct(**data)

    def new_row(self, spec: OverlaySpec, ctx: ApplyContext) -> Overlay:
        owner = ctx.owner_user_id
        return Overlay(user_id=uuid.UUID(str(owner)) if owner else None)

    def write_fields(self, row: Overlay, spec: OverlaySpec) -> None:
        row.target_kind = spec.target.kind
        row.target_package = spec.target.package
        row.target_package_name = spec.target.package_name or spec.target.package
        row.target_key = spec.target.key
        row.description = spec.description
        row.operations = spec.operations()

    # ---- the write, and the target's re-derivation ---------------------------

    async def apply(self, spec: OverlaySpec, ctx: ApplyContext, **kwargs) -> ApplyResult:
        from app.services.package_dependencies import lock_packages

        # Never interleaved with a package install's plan (lock order: the
        # packages lock before any row lock).
        await lock_packages(ctx.db)
        spec = await self._with_package_name(spec, ctx)
        # The binding before this write: the row being edited (REST passes
        # it, and it may be under another key), else the one under this key.
        existing = kwargs.get("existing") or await self.find(ctx, spec.key)
        before = (existing.target_kind, existing.target_package, existing.target_key,
                  existing.target_package_name) if existing is not None else None
        before_id = existing.id if existing is not None else None
        # One savepoint for the overlay and its target: an overlay the target
        # refuses (a locked field, a missing reference) leaves nothing behind.
        async with ctx.db.begin_nested():
            result = await super().apply(spec, ctx, **kwargs)
            if result.action in ("create", "update"):
                overlay_id = getattr(result.obj, "id", None)
                layer = OverlayLayer(
                    key=spec.key, operations=spec.operations(),
                    package_name=spec.target.package_name, id=overlay_id,
                )
                await self.rederive(
                    ctx, spec.target.kind, spec.target.package, spec.target.key,
                    spec.target.package_name, layer, cause=f"overlay:{overlay_id or 'new'}",
                )
                after = (spec.target.kind, spec.target.package, spec.target.key, spec.target.package_name)
                if before is not None and before != after:
                    # Bound elsewhere (another target, or the same one under
                    # another declared package name): the old binding goes
                    # back to the package's. One that isn't in force (dormant)
                    # has nothing to take back.
                    await self.rederive(ctx, *before, None, cause=f"overlay:{before_id}")
                if result.obj is not None and not ctx.dry_run:
                    await self.record_status(ctx, result.obj)
        return result

    async def delete(self, row: Overlay, ctx: ApplyContext) -> None:
        """Delete the overlay: its target goes back to the package's version
        on the spot ("Reset to package"). Restorable from history."""
        from app.services.package_dependencies import lock_packages

        await lock_packages(ctx.db)
        target = (row.target_kind, row.target_package, row.target_key, row.target_package_name)
        overlay_id = row.id
        async with ctx.db.begin_nested():
            await super().delete(row, ctx)
            await self.rederive(ctx, *target, None, cause=f"overlay:{overlay_id}")

    async def rederive(
        self, ctx: ApplyContext, kind: str, install: str, key: str, package_name: str,
        layer: Optional[OverlayLayer], *, cause: str,
    ) -> Optional[ApplyResult]:
        """Write the target's effective spec: the package's, with `layer`
        (None: no overlay). Nothing to do while the overlay is dormant."""
        from app.services.resources.registry import applier_for

        target = await resolve_target(ctx, kind, install, key, package_name, lock=True)
        if target.status == DORMANT:
            return None
        if target.status == BROKEN:
            if layer is None:
                return None  # nothing of the overlay's to take away
            raise ApplierError(f"Overlay '{layer.key}' can't apply: {target.reason}")
        applier = applier_for(kind)
        base, keep = _base_spec(applier, target)
        from app.models.overlay import overlay_key

        pctx = package_context(ctx, target, kind, key, {overlay_key(kind, install, key): layer}, cause)
        if layer is not None and layer.operations.get("llm_provider_name"):
            await _check_provider_usable(ctx, layer.operations["llm_provider_name"]["set"])
        return await applier.apply(base, pctx, existing=target.row, keep=keep)

    async def record_status(self, ctx: ApplyContext, row: Overlay) -> None:
        status = await compute_status(ctx.db, row, honor_suspended=False)
        row.status, row.status_reason, row.checked_at = status.status, status.reason, status.checked_at
        await ctx.db.flush()

    async def _with_package_name(self, spec: OverlaySpec, ctx: ApplyContext) -> OverlaySpec:
        """The declared package name the overlay binds to: as given, else the
        installed package's, else the install name."""
        if spec.target.package_name:
            return spec
        package = (
            await ctx.db.execute(select(Package).where(Package.name == spec.target.package))
        ).scalar_one_or_none()
        name = (package.package_name or package.name) if package is not None else spec.target.package
        target = spec.target.model_copy(update={"package_name": name})
        return spec.model_copy(update={"target": target})


async def _check_provider_usable(ctx: ApplyContext, name: Optional[str]) -> None:
    """Setting llmProviderName: the provider must exist and be switched on.
    A preview accepts one the same config declares (switched on), as the
    real apply creates it first."""
    if not name:
        return
    if ctx.declared("llmProviders", name):
        if not ctx.declared("llmProviders", name, active=True):
            raise ApplierError(f"LLM provider '{name}' is switched off")
        return
    from app.models.llm_provider import LLMProvider
    from app.services.resources.base import ReferenceNotFound

    provider = (
        await ctx.db.execute(select(LLMProvider).where(LLMProvider.name == name))
    ).scalar_one_or_none()
    if provider is None:
        raise ReferenceNotFound(f"LLM provider '{name}' not found")
    if not provider.is_active:
        raise ApplierError(f"LLM provider '{name}' is switched off")
