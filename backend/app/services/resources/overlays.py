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
layered), so an upgrade never drops it. Before it writes, the package's
preview and install check every overlay on the install against the new
version (check_package_overlays: the previous version, the new one, the
overlay): a broken overlay refuses the install unless the operator
suspends it (suspendBrokenOverlays), and statuses are kept on the overlay.
Uninstalling leaves the install's overlays dormant (leave_dormant).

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
    return config_entry(config, kind, key)


def config_entry(config: Any, kind: str, key: str) -> Optional[PackageEntry]:
    """The target as a parsed package (SinasConfig) declares it, or None."""
    if kind != "agents":
        return None
    for item in getattr(config.spec, kind, None) or []:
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


def _base_spec(applier: ResourceApplier, entry: PackageEntry) -> tuple[Any, set[str]]:
    """The package's spec for the target, and the operator-state fields it
    leaves to the row (as config apply's `keep`)."""
    from pydantic.alias_generators import to_camel

    declared = entry.declared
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
    db, row: Overlay, *, honor_stored: bool = True, previous_base: Any = None,
) -> OverlayStatus:
    """The overlay's status now, on read:

    - suspended: an operator suspended it (kept until it is written again);
    - dormant: the target's package isn't installed (under that name, from
      that declared package), or the target isn't the package's;
    - broken: the package no longer ships the target, locks a field the
      overlay uses, an `add` names something that doesn't exist (a
      connector operation included), or the adapted resource doesn't
      validate;
    - conflict: the package changed a field the overlay sets, against
      `previous_base` (the package's spec before an upgrade). A plain read
      has no previous version to compare with, so a conflict the package
      check stored stays, with its reason and check time, while the overlay
      still applies: until the overlay is written again (which re-evaluates
      it) or a later install's check finds no conflict;
    - redundant: an `add` the package ships itself, a `remove` of something
      it doesn't have;
    - applied: everything applies.

    `honor_stored=False` (after a write) ignores a stored suspended or
    conflict and evaluates afresh.
    """
    from app.services.resources.registry import applier_for

    if honor_stored and row.status == SUSPENDED:
        return OverlayStatus(SUSPENDED, row.status_reason)
    ctx = ApplyContext(db=db, origin="api", dry_run=True)
    target = await resolve_target(
        ctx, row.target_kind, row.target_package, row.target_key, row.target_package_name
    )
    if target.status is not None:
        return OverlayStatus(target.status, target.reason)
    status = await evaluate(
        ctx, applier_for(row.target_kind), dict(row.operations or {}), target.entry,
        previous_base=previous_base,
    )
    if honor_stored and row.status == CONFLICT and status.status in (APPLIED, REDUNDANT):
        kept = OverlayStatus(CONFLICT, row.status_reason)
        if row.checked_at is not None:
            kept.checked_at = row.checked_at
        return kept
    return status


async def evaluate(
    ctx: ApplyContext, applier: ResourceApplier, operations: dict[str, Any], entry: PackageEntry,
    *, previous_base: Any = None, removed: frozenset = frozenset(),
    declared_connectors: Optional[dict[str, set[str]]] = None,
) -> OverlayStatus:
    """The status of `operations` layered over `entry` (the package's
    declaration of the target), for a target the overlay applies to.

    `removed`: (kind, key) of the resources going away with this package
    write (an upgrade's prune): an overlay that adds one is broken, as if
    it no longer existed (it is a user of it like any agent).

    `declared_connectors`: operation names by connector key, of the
    connectors this package write declares (they replace the stored ones):
    an overlay that enables an operation its connector doesn't have is
    broken, as the agent would silently lose that tool."""
    from app.services.resources.agent_overlay import conflicts, layer_agent, redundancies
    from app.services.resources.usage import references_of

    try:
        base, _keep = _base_spec(applier, entry)
        effective = layer_agent(base, operations, locked_fields(entry.adaptable), label="the overlay")
        # Only what the overlay adds is checked: the package's own
        # references are the package's business.
        await applier.check_new_references(effective, ctx, base)
    except (ApplierError, ValidationError) as e:
        return OverlayStatus(BROKEN, str(e))
    gone = sorted((references_of(applier.kind, effective) - references_of(applier.kind, base)) & removed)
    if gone:
        from app.services.resources.registry import applier_for

        names = ", ".join(f"{applier_for(kind).noun} '{key}'" for kind, key in gone)
        return OverlayStatus(
            BROKEN, f"the overlay adds {names}, which this version of the package no longer ships"
        )
    if "enabled_connectors" in operations:
        found = await _missing_connector_operations(
            ctx, operations["enabled_connectors"], effective, declared_connectors or {}
        )
        if found:
            return OverlayStatus(BROKEN, "; ".join(found))
    if previous_base is not None:
        found = conflicts(previous_base, base, operations)
        if found:
            return OverlayStatus(CONFLICT, "; ".join(found))
    found = redundancies(base, operations)
    if found:
        return OverlayStatus(REDUNDANT, "; ".join(found))
    return OverlayStatus(APPLIED)


async def _missing_connector_operations(
    ctx: ApplyContext, op: Optional[dict[str, Any]], effective: Any, declared: dict[str, set[str]],
) -> list[str]:
    """The connector operations an overlay's `enabledConnectors.add` selects
    that their connector doesn't have: the new version's (`declared`), else
    the stored one. A connector that doesn't exist at all is the reference
    check's to report; a wildcard entry, or one enabling every operation,
    names none."""
    from app.models.connector import Connector
    from app.services.resource_resolver import is_wildcard_ref
    from app.services.resources.agent_overlay import ref_of

    added = {ref_of("enabled_connectors", e) for e in (op or {}).get("add") or []}
    found: list[str] = []
    for item in getattr(effective, "enabled_connectors", None) or []:
        ref = ref_of("enabled_connectors", item)
        wanted = item.get("operations") if isinstance(item, dict) else None
        if ref not in added or not wanted or is_wildcard_ref(ref) or "/" not in ref:
            continue
        have = declared.get(ref)
        if have is None:
            namespace, name = ref.split("/", 1)
            row = await Connector.get_by_name(ctx.db, namespace, name)
            if row is None:
                continue
            have = {o.get("name") for o in row.operations or [] if isinstance(o, dict)}
        gone = [o for o in wanted if o not in have]
        if gone:
            noun = "operation" if len(gone) == 1 else "operations"
            listed = ", ".join(f"'{o}'" for o in gone)
            found.append(f"the overlay enables {noun} {listed} of connector '{ref}', which it doesn't have")
    return found


def declared_connector_operations(config: Any) -> dict[str, set[str]]:
    """Operation names by connector key, of the connectors `config` declares."""
    return {
        f"{c.namespace}/{c.name}": {o.name for o in c.operations or []}
        for c in getattr(config.spec, "connectors", None) or []
    }


# --------------------------------------------------------------- the package check


@dataclass
class OverlayCheck:
    """One overlay as a package install or preview finds it: the three-way
    check (the package's previous version, the new one, the overlay)."""

    row: Overlay
    status: str
    reason: Optional[str] = None
    # What the install does about it: "suspend" (a broken overlay, with
    # suspendBrokenOverlays), else None.
    action: Optional[str] = None

    @property
    def applies(self) -> bool:
        """Layered over the package's write (else left out of it)."""
        return self.status in (APPLIED, REDUNDANT, CONFLICT)

    @property
    def label(self) -> str:
        noun = {"agents": "agent"}.get(self.row.target_kind, self.row.target_kind)
        return f"Overlay {self.row.id} on {noun} '{self.row.target_key}'"

    def message(self) -> str:
        return f"{self.label} is {self.status}: {self.reason}" if self.reason else f"{self.label} is {self.status}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.row.id),
            "target": {
                "kind": self.row.target_kind, "package": self.row.target_package,
                "package_name": self.row.target_package_name, "key": self.row.target_key,
            },
            "status": self.status,
            "status_reason": self.reason,
            "action": self.action,
        }


async def check_package_overlays(
    db, *, install_name: str, package_name: str, config: Any, previous: Optional[Package],
    skip_kinds: set[str], adopt_unmanaged: bool = False,
    pending_references: Optional[dict[str, dict[str, bool]]] = None, lock: bool = False,
    pending_connector_operations: Optional[dict[str, set[str]]] = None,
) -> list[OverlayCheck]:
    """Check every overlay on `install_name` against the package version
    about to be written: `config` is the parsed new version, `previous` the
    installed package (None: a fresh install, so nothing to conflict with).

    Each overlay gets a status: applied, redundant, conflict (a field it
    sets changed between the two versions; the org's value keeps winning),
    broken (the new version doesn't ship the target, locks a field the
    overlay uses, no longer ships something it adds, has no operation an
    added connector entry selects, or the adapted resource doesn't
    validate), dormant (bound to another package, or the
    target row isn't the package's and stays that way) or suspended (an
    operator's earlier decision, kept until the overlay is written again).

    `pending_references`: what the new version (and, in a preview, the
    packages planned before it) declares, so an overlay may add it.
    `pending_connector_operations`: in a preview, the operations of the
    connectors the packages planned before it declare (the install writes
    them first), by connector key; the new version's own connectors win."""
    from app.services.resources.registry import applier_for

    stmt = select(Overlay).where(Overlay.target_package == install_name).order_by(
        Overlay.target_kind, Overlay.target_key
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    rows = (await db.execute(stmt)).scalars().all()
    if not rows:
        return []
    ctx = ApplyContext(db=db, origin="api", dry_run=True, pending_references=pending_references or {})
    removed = await _removed_by(db, install_name, config, skip_kinds)
    declared = {**(pending_connector_operations or {}), **declared_connector_operations(config)}
    return [
        await _check_one(
            ctx, row, install_name=install_name, package_name=package_name, config=config,
            previous=previous, removed=removed, adopt_unmanaged=adopt_unmanaged,
            applier=applier_for(row.target_kind), declared_connectors=declared,
        )
        for row in rows
    ]


async def _check_one(
    ctx: ApplyContext, row: Overlay, *, install_name: str, package_name: str, config: Any,
    previous: Optional[Package], removed: frozenset, adopt_unmanaged: bool, applier: ResourceApplier,
    declared_connectors: dict[str, set[str]],
) -> OverlayCheck:
    # Suspended first: an operator's decision outlasts whichever package is
    # installed under the name meanwhile (record_checks leaves it as is).
    if row.status == SUSPENDED:
        return OverlayCheck(
            row, SUSPENDED,
            f"{row.status_reason or 'suspended'} (write the overlay again to resume it)",
        )
    if row.target_package_name != package_name:
        return OverlayCheck(
            row, DORMANT,
            f"bound to package '{row.target_package_name}', but '{install_name}' is package "
            f"'{package_name}'",
        )
    target = await _find_unlocked(ctx, applier, row.target_key)
    entry = config_entry(config, row.target_kind, row.target_key)
    if target is not None and package_install_of(target.managed_by) != install_name:
        # The package skips a row it doesn't own, so the overlay has nothing
        # to apply to, unless this install takes a manual row back.
        if not (adopt_unmanaged and target.managed_by is None and entry is not None):
            detached = getattr(target, "detached_from", None)
            how = "was detached from the package" if detached else "isn't the package's"
            return OverlayCheck(row, DORMANT, f"{applier.label} '{row.target_key}' {how}")
    if entry is None:
        version = config.package.version if config.package else "?"
        return OverlayCheck(
            row, BROKEN, f"{package_name} {version} doesn't ship {applier.noun} '{row.target_key}'",
        )
    previous_base = None
    if previous is not None and (previous.package_name or previous.name) == package_name:
        before = package_entry(previous, row.target_kind, row.target_key)
        if before is not None:
            try:
                previous_base, _keep = _base_spec(applier, before)
            except ValidationError:
                previous_base = None  # stored YAML the spec no longer reads
    status = await evaluate(
        ctx, applier, dict(row.operations or {}), entry,
        previous_base=previous_base, removed=removed, declared_connectors=declared_connectors,
    )
    return OverlayCheck(row, status.status, status.reason)


async def _removed_by(db, install_name: str, config: Any, skip_kinds: set[str]) -> frozenset:
    """(kind, key) of what the install's prune removes: the package's rows
    the new version no longer declares (a collection or store holding users'
    content is kept, as the prune keeps it)."""
    from app.services.config_apply.service import _contents
    from app.services.resources.registry import all_appliers

    managed_by = f"pkg:{install_name}"
    removed: set[tuple[str, str]] = set()
    for applier in all_appliers():
        if applier.kind in skip_kinds or not applier.deleted_with_package:
            continue
        declared = {
            applier.config_key(item) for item in getattr(config.spec, applier.config_section, None) or []
        }
        rows = (
            await db.execute(select(applier.model).where(applier.model.managed_by == managed_by))
        ).scalars().all()
        for row in rows:
            key = applier.key_of_row(row)
            if key not in declared and not await _contents(db, applier.kind, row):
                removed.add((applier.kind, key))
    return frozenset(removed)


def overlays_left_out(checks: list[OverlayCheck]) -> dict[str, None]:
    """The overlays a package write must not layer, as pending_overlays (None
    leaves an overlay out): dormant, broken (then refused or suspended) and
    suspended ones."""
    from app.models.overlay import overlay_key

    return {
        overlay_key(c.row.target_kind, c.row.target_package, c.row.target_key): None
        for c in checks if not c.applies
    }


def record_checks(checks: list[OverlayCheck], *, by: str) -> None:
    """Keep each overlay's status from the package check, with its reason
    and when. A broken one the install suspends (`action` "suspend") is
    suspended, with why and by which install (`by`). An overlay suspended
    before stays suspended until an operator writes it again."""
    now = datetime.now(timezone.utc)
    for check in checks:
        row = check.row
        if check.status == SUSPENDED:
            continue
        if check.action == "suspend":
            row.status, row.status_reason = SUSPENDED, f"suspended by {by}: {check.reason}"
        else:
            row.status, row.status_reason = check.status, check.reason
        row.checked_at = now


async def leave_dormant(db, install_name: str) -> list[Overlay]:
    """Uninstall: the install's overlays stay, dormant, and apply again once
    the same package is installed under that name (suspended ones stay
    suspended). Returns them."""
    rows = (
        await db.execute(
            select(Overlay).where(Overlay.target_package == install_name)
            .order_by(Overlay.target_kind, Overlay.target_key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    now = datetime.now(timezone.utc)
    for row in rows:
        if row.status != SUSPENDED:
            row.status = DORMANT
            row.status_reason = f"package '{install_name}' isn't installed (uninstalled)"
            row.checked_at = now
    return list(rows)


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
        # A suspended overlay (a package install suspended it) resumes when an
        # operator writes it again through the API, even unchanged. Config
        # apply re-applying the same overlay doesn't: that's no decision.
        resume = (
            existing is not None and existing.status == SUSPENDED and ctx.origin == "api"
        )
        async with ctx.db.begin_nested():
            result = await super().apply(spec, ctx, **kwargs)
            if result.action == "unchanged" and resume and result.obj is None:
                result.obj = existing
            if result.action in ("create", "update") or (resume and result.action == "unchanged"):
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
        base, keep = _base_spec(applier, target.entry)
        from app.models.overlay import overlay_key

        pctx = package_context(ctx, target, kind, key, {overlay_key(kind, install, key): layer}, cause)
        if layer is not None and layer.operations.get("llm_provider_name"):
            await _check_provider_usable(ctx, layer.operations["llm_provider_name"]["set"])
        if layer is not None and "enabled_connectors" in layer.operations:
            # Refused before the write, as a missing connector is: the agent
            # would silently lack the tool.
            from app.services.resources.agent_overlay import layer_agent

            effective = layer_agent(
                base, layer.operations, locked_fields(target.entry.adaptable), label=f"Overlay '{layer.key}'"
            )
            found = await _missing_connector_operations(
                ctx, layer.operations["enabled_connectors"], effective, {}
            )
            if found:
                raise ApplierError(f"Overlay '{layer.key}' can't apply: {'; '.join(found)}")
        return await applier.apply(base, pctx, existing=target.row, keep=keep)

    async def record_status(self, ctx: ApplyContext, row: Overlay) -> None:
        status = await compute_status(ctx.db, row, honor_stored=False)
        if row.status == SUSPENDED and status.status == BROKEN:
            return  # still broken: the operator's suspension stands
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
