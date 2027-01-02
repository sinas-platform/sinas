"""Applier foundations: context, side-effect bus, errors, ownership, base class."""

from __future__ import annotations

import dataclasses
import json
import logging
from dataclasses import dataclass, field
from typing import Any, ClassVar, Generic, Iterable, Literal, Optional, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.config import OwnershipSkip
from app.schemas.spec.base import SpecModel, diff_specs

logger = logging.getLogger(__name__)

Origin = Literal["api", "config", "package", "startup"]
Action = Literal["create", "update", "unchanged", "skipped"]

TSpec = TypeVar("TSpec", bound=SpecModel)


# --------------------------------------------------------------- side effects


@dataclass(frozen=True)
class SchedulerJobChanged:
    """Tell the running scheduler a job changed. Actions are exactly the ones
    the listener handles (scheduler/service.py): an unknown action is dropped
    there with only a warning — which is how config-created schedules went
    unscheduled until a restart."""

    action: Literal["add", "update", "remove"]
    job_id: str

    channel: ClassVar[str] = "sinas:scheduler:jobs"

    def message(self) -> str:
        return json.dumps({"action": self.action, "job_id": self.job_id})


@dataclass(frozen=True)
class CdcTriggerChanged:
    """Tell the CDC worker a trigger changed. add/update (re)start its poll
    loop at once, remove stops it (cdc/service.py handle_trigger_change)."""

    action: Literal["add", "update", "remove"]
    trigger_id: str

    channel: ClassVar[str] = "sinas:cdc:triggers"

    def message(self) -> str:
        return json.dumps({"action": self.action, "trigger_id": self.trigger_id})


@dataclass(frozen=True)
class StoredFilesRemoved:
    """Remove files from storage once the rows that pointed at them are gone
    for good: after the commit, so a rolled-back delete never loses a file.
    Best-effort per file (one that's already missing is fine)."""

    paths: tuple[str, ...]

    async def run(self) -> None:
        from app.services.file_storage import get_storage

        import asyncio

        storage = get_storage()
        for path in self.paths:
            try:
                await storage.delete(path)
            except Exception as e:  # pragma: no cover - logged, never raised
                logger.warning(f"Could not remove stored file {path}: {e}")
            # Local storage deletes synchronously: let other requests run
            # between files, or a large collection stalls the worker.
            await asyncio.sleep(0)


PUBLISH_TIMEOUT_SECONDS = 5


class SideEffectBus:
    """Effects recorded during a write, published only after it commits.

    Appliers never talk to Redis directly; they record intents here. Whoever
    owns the transaction calls `flush()` after commit (or `discard()` after a
    rollback), so a worker can never be told about a row it cannot read yet,
    and every channel fires the same effects.
    """

    def __init__(self) -> None:
        self._effects: list[Any] = []

    def add(self, effect: Any) -> None:
        if effect not in self._effects:  # identical intents collapse
            self._effects.append(effect)

    @property
    def pending(self) -> list[Any]:
        return list(self._effects)

    def discard(self) -> None:
        self._effects.clear()

    async def _publish(self, messages: list[Any]) -> None:
        """Each publish is bounded on its own: a healthy batch of any size
        goes out, while a Redis that stops answering is given up on (and the
        cleanup after it still runs)."""
        import asyncio

        sent = 0
        try:
            from app.core.redis import get_redis

            redis = await asyncio.wait_for(get_redis(), timeout=PUBLISH_TIMEOUT_SECONDS)
            for effect in messages:
                await asyncio.wait_for(
                    redis.publish(effect.channel, effect.message()), timeout=PUBLISH_TIMEOUT_SECONDS
                )
                sent += 1
        except Exception as e:  # pragma: no cover - logged, never raised
            logger.warning(f"Failed to publish side effects {messages[sent:]}: {e!r}")

    async def flush(self) -> None:
        """Publish and clear. Best-effort: the write already committed, so a
        failed notification must not turn into a failed request."""
        effects, self._effects = self._effects, []
        tasks = [e for e in effects if hasattr(e, "run")]
        messages = [e for e in effects if not hasattr(e, "run")]
        # Notifications first: workers (scheduler, CDC) shouldn't wait for
        # slower cleanup work.
        if messages:
            await self._publish(messages)
        for task in tasks:  # work to do after the commit (e.g. storage cleanup)
            try:
                await task.run()
            except Exception as e:  # pragma: no cover - logged, never raised
                logger.warning(f"Post-commit effect {task!r} failed: {e}")


# --------------------------------------------------------------- context + results


@dataclass
class ApplyContext:
    """Who is writing, through which channel, under which manager."""

    db: AsyncSession
    origin: Origin
    actor_user_id: Optional[str] = None
    owner_user_id: Optional[str] = None
    managed_by: Optional[str] = None  # None for API writes; "config" / "pkg:<name>"
    config_name: Optional[str] = None
    dry_run: bool = False
    effects: SideEffectBus = field(default_factory=SideEffectBus)
    # Reference checks are scoped to this user where the channel requires it
    # (the REST API only lets you target your own functions). None = any owner.
    reference_scope_user_id: Optional[str] = None
    # What the same apply declares, by kind: {"pipelines": {"ns/x": is_active}}.
    # A dry run creates nothing, so a reference to something the same config
    # is about to create can only be satisfied from here (see `declared`).
    pending_references: dict[str, dict[str, bool]] = field(default_factory=dict)
    # Restores: bring a deleted resource back under its original id (so its
    # history stays one timeline), and mark the revision as a restore.
    restore_resource_id: Optional[Any] = None
    restored_from_id: Optional[int] = None
    # Package installs only: take over rows made or edited by hand (managed_by
    # NULL) instead of skipping them. The operator's explicit opt-in.
    adopt_unmanaged: bool = False
    # Why the change happened, beyond its channel (ConfigRevision.cause):
    # "detach", "package:<install name>@<version>". None: the origin says it.
    cause: Optional[str] = None
    # Package applies: the declared package name (package.name) of the
    # install writing, so an overlay bound to another package never applies.
    package_name: Optional[str] = None
    # Package applies: each resource's `adaptable` as the package declares it,
    # by (kind, key). Locks fields against overlays.
    adaptable: dict[tuple[str, str], Any] = field(default_factory=dict)
    # Overlays being written in this apply, by overlay key: layered() uses
    # these instead of what's stored (None: the overlay is going away).
    pending_overlays: dict[str, Any] = field(default_factory=dict)
    # The startup apply only (CONFIG_FILE + AUTO_APPLY_CONFIG): a secret's
    # `valueFromEnv` is read from the process environment. Every other
    # channel refuses it (app/core/secret_env.py).
    allow_value_from_env: bool = False
    _actor_email: Optional[str] = field(default=None, repr=False)

    def declared(self, kind: str, key: str, *, active: bool = False) -> bool:
        """In a dry run: does this apply declare `key` — and, with `active`,
        declare it active? A preview must accept exactly what the real apply
        will find once the declared resources exist, no more: a pipeline
        declared with isActive: false fails the real apply's active check."""
        if not self.dry_run:
            return False
        declared = self.pending_references.get(kind, {})
        return key in declared and (declared[key] or not active)

    async def actor_email(self) -> Optional[str]:
        if self._actor_email is None and self.actor_user_id:
            from sqlalchemy import select

            from app.models.user import User

            self._actor_email = (
                await self.db.execute(select(User.email).where(User.id == self.actor_user_id))
            ).scalar_one_or_none()
        return self._actor_email


@dataclass
class ApplyResult:
    action: Action
    obj: Any = None
    changes: dict[str, Any] = field(default_factory=dict)
    warning: Optional[str] = None
    revision: Any = None  # the ConfigRevision recorded, if any
    # Why, for callers that act on it (ResourceChange.reason): "edited_by_hand"
    # on a skip that adoptUnmanaged would take over, "adopted" on the update
    # that took it over.
    reason: Optional[str] = None


# --------------------------------------------------------------- errors


class ApplierError(Exception):
    """A write the applier refuses. `status_code` is what the REST channel
    returns; config apply reports the message as a per-resource error."""

    status_code = 400


class ResourceConflict(ApplierError):
    status_code = 400  # schedules have always answered 400 here; kept


class ReferenceNotFound(ApplierError):
    status_code = 404


class PackageOwned(ApplierError):
    """A direct write (REST, console, a restore) to a row a package owns.
    Only operator state may change that way; anything else is the package's,
    so it is adapted or explicitly detached first."""

    status_code = 409


def package_install_of(managed_by: Optional[str]) -> Optional[str]:
    """The install name of the package that owns a row, or None."""
    if managed_by and managed_by.startswith("pkg:"):
        return managed_by[len("pkg:"):]
    return None


def package_owned_message(
    label: str, key: str, install_name: str, action: Literal["update", "delete", "restore"],
    *, can_switch_off: bool = False,
) -> str:
    """The 409 for a direct write to a package-owned row: one shape for
    every kind, naming the package and the ways forward."""
    detach = f"detach it from the package (POST /api/v1/packages/{install_name}/detach)"
    head = f"{label} '{key}' belongs to package '{install_name}'."
    if action == "delete":
        ways = "uninstall the package, or " + detach
        if can_switch_off:
            ways = "Switch it off (isActive: false), " + ways
        else:
            ways = ways[0].upper() + ways[1:]
        return f"{head} {ways} first."
    if action == "restore":
        return (
            f"{head} Restoring a revision is a direct edit: adapt it (/api/v1/overlays) "
            f"or {detach} first."
        )
    return f"{head} Adapt it (/api/v1/overlays) or {detach} first."


def install_applier_error_handler(app: Any) -> None:
    """Answer an ApplierError that reaches the API with its status_code and
    message (`{"detail": ...}`), as the REST helpers do (rest.write)."""
    from fastapi.responses import JSONResponse

    async def _handler(request: Any, exc: ApplierError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status_code)

    app.add_exception_handler(ApplierError, _handler)


# --------------------------------------------------------------- ownership


OwnershipDecision = Literal["write", "write_detach", "adopt", "skip", "refuse"]


def _same_source(row_managed_by: str, row_config_name: Optional[str], ctx: ApplyContext) -> bool:
    """Every plain config file is managed_by="config"; its config_name tells
    them apart (a package's managed_by alone identifies it). Without this,
    applying one config file rewrote what another one declares. A row with no
    config_name predates the stamp and belongs to whichever config claims it."""
    if row_managed_by != ctx.managed_by:
        return False
    return (
        row_managed_by.startswith("pkg:")
        or row_config_name is None
        or row_config_name == ctx.config_name
    )


def ownership_decision(
    row_managed_by: Optional[str], ctx: ApplyContext, row_config_name: Optional[str] = None
) -> OwnershipDecision:
    """The managed_by state machine (design §4.4), one place for every kind.

    | row managed_by | API write      | config apply    | package install | + adoptUnmanaged |
    |----------------|----------------|-----------------|-----------------|------------------|
    | NULL (manual)  | write          | adopt + stamp   | warn + skip     | adopt, reported  |
    | config         | write + detach | (same/other config: write, re-stamp / warn + skip)  |
    | pkg:<install>  | refuse         | warn + skip     | (same/other package: write, re-stamp / warn + skip) |

    An API write to a package-owned row is refused ("refuse": 409), except
    when it changes operator state only (the kind's keep_unless_declared
    fields, e.g. isActive): `apply` lets that through without detaching.
    Detaching is an explicit action of its own (ResourceApplier.detach,
    POST /packages/{install}/detach). A config-managed row still detaches on
    a manual edit (a config file is the operator's own declaration), except
    when only its on/off switch changed: that write keeps its manager.

    A package never adopts a manual row on its own: once adopted,
    uninstalling the package (or an upgrade that drops it) deletes something
    an operator made by hand. Config apply is the operator's own declaration,
    so it may. A package install may only when the operator opts in
    (adoptUnmanaged), and then the apply reports it as an update, with a
    revision and a warning ("adopt"), never as a silent re-stamp. A row
    another package or config manages is never the flag's to take.
    """
    if ctx.origin == "api":
        if package_install_of(row_managed_by):
            return "refuse"
        return "write_detach" if row_managed_by else "write"
    if row_managed_by is None:
        if ctx.origin == "package":
            return "adopt" if ctx.adopt_unmanaged else "skip"
        return "write"
    if _same_source(row_managed_by, row_config_name, ctx):
        return "write"
    return "skip"


# --------------------------------------------------------------- shared invariants


async def lock_singleton(ctx: "ApplyContext", name: str) -> None:
    """Serialize changes to a one-row-at-most invariant (the default agent,
    the default provider) until the transaction ends. Row locks can't: with
    no current default there is no row to lock, so two promotions could both
    see none and both commit.

    Lock order: every entry point that may promote takes this lock FIRST,
    before any row lock (config apply at its start, REST before locking the
    row, restore before finding it). Taken later, a request holding a row
    lock and waiting here deadlocks with one holding this and wanting that
    row. Re-entrant: the applier takes it again when it unsets the others."""
    import zlib

    from sqlalchemy import text

    await ctx.db.execute(
        text("SELECT pg_advisory_xact_lock(:key)"), {"key": zlib.crc32(f"sinas:{name}".encode())}
    )


# --------------------------------------------------------------- applier


class ResourceApplier(Generic[TSpec]):
    """Upsert / delete for one resource kind, identical on every channel.

    Subclasses provide the kind-specific hooks; `apply` and `delete` hold the
    shared semantics: ownership, change detection, history, side effects.
    """

    kind: ClassVar[str]
    label: ClassVar[str]  # "Schedule" — used in error messages
    noun: ClassVar[str]  # "schedule" — in config apply's per-resource errors
    config_section: ClassVar[str]  # attribute of ConfigSpec holding this kind
    spec_model: ClassVar[type[SpecModel]]
    model: ClassVar[type]
    # Canonical fields that point at other resources. References are verified
    # on create and when one of these changes — not on every update, or a
    # resource whose target was deleted could no longer even be paused.
    reference_fields: ClassVar[tuple[str, ...]] = ()
    # Operator state a config sets only when it says so: left out of the
    # YAML, an existing resource keeps its value (see apply's `keep`).
    keep_unless_declared: ClassVar[tuple[str, ...]] = ()
    # The on/off switch, wherever a kind has one. A package's value is where
    # its resource starts, not what it must stay: an install or upgrade keeps
    # an existing row's switch, and switching a row on or off by hand leaves
    # it with its package (or config), whose later updates still reach it.
    # Nothing else: dependency versions, approval flags, secret values and
    # the like still follow the package, and a hand edit of them detaches.
    SWITCH_FIELDS: ClassVar[tuple[str, ...]] = ("is_active",)
    # Kinds with an `is_default` that at most one row may have: the name of
    # the lock that serializes promotions (see lock_singleton).
    singleton_lock: ClassVar[Optional[str]] = None
    # Whether a package uninstall, or an upgrade that no longer ships one,
    # deletes rows of this kind. Off for kinds whose rows hold what an
    # operator entered (secrets): they outlive the package.
    deleted_with_package: ClassVar[bool] = True
    # Whether writes take the package install lock (lock_packages), which
    # then has to come before this kind's row lock on every entry point.
    takes_package_lock: ClassVar[bool] = False

    @property
    def switch_fields(self) -> tuple[str, ...]:
        """SWITCH_FIELDS this kind's spec has."""
        return tuple(f for f in self.SWITCH_FIELDS if f in self.spec_model.model_fields)

    # ---- hooks -------------------------------------------------------------

    def declared_from_config(self, declared: dict[str, Any], ctx: ApplyContext) -> dict[str, Any]:
        """A config entry (its model_dump, unset fields left out) as the spec
        it declares. Override for config-only fields the spec doesn't have
        (a secret's valueFromEnv)."""
        return declared

    def key_of(self, spec: TSpec) -> str:
        raise NotImplementedError

    def key_of_row(self, row: Any) -> str:
        raise NotImplementedError

    def config_key(self, item: Any) -> str:
        """The key a config entry declares, read without validating it, so
        deciding what a package still ships never depends on whether each
        entry happens to parse."""
        raise NotImplementedError

    async def find(self, ctx: ApplyContext, key: str) -> Any:
        raise NotImplementedError

    async def find_by_id(self, ctx: ApplyContext, resource_id: Any) -> Any:
        return await ctx.db.get(
            self.model, resource_id, with_for_update=True, populate_existing=True
        )

    def spec_from_row(self, row: Any) -> TSpec:
        raise NotImplementedError

    async def current_spec(self, ctx: ApplyContext, row: Any) -> TSpec:
        """The row's state as a spec. Override where that needs a lookup
        (a reference stored by id but declared by name)."""
        return self.spec_from_row(row)

    def new_row(self, spec: TSpec, ctx: ApplyContext) -> Any:
        raise NotImplementedError

    def write_fields(self, row: Any, spec: TSpec) -> None:
        raise NotImplementedError

    async def write_row(
        self, row: Any, spec: TSpec, ctx: ApplyContext, current: Optional[TSpec] = None
    ) -> None:
        """Write the spec onto the row. Override where that needs a lookup.
        `current` is the state the change was computed against (None on
        create): a reference held by id that the spec leaves as it was must
        stay that id, whatever its name resolves to by now."""
        self.write_fields(row, spec)

    def pinned_fields(self, row: Any) -> tuple[str, ...]:
        """Fields of this row no write may change, on any channel (restores
        included): they keep their current value. For rows whose parts the
        platform owns."""
        return ()

    def ownership(self, row: Any, ctx: ApplyContext) -> OwnershipDecision:
        """Who may write an existing row (design §4.4). Override only with a
        reason the shared state machine doesn't cover."""
        return ownership_decision(row.managed_by, ctx, getattr(row, "config_name", None))

    async def check_references(self, spec: TSpec, ctx: ApplyContext) -> None:
        """Raise ReferenceNotFound if the spec points at something missing."""

    async def check_new_references(
        self, spec: TSpec, ctx: ApplyContext, current: Optional[TSpec]
    ) -> None:
        """Called on create (current None) and when a reference field changed.
        Kinds that only check what a change adds (leaving older references
        alone) override this; the default checks every reference."""
        await self.check_references(spec, ctx)

    def effects(self, action: str, row: Any) -> list[Any]:
        return []

    async def layered(self, spec: TSpec, ctx: ApplyContext) -> TSpec:
        """The spec a package ships, with the org's overlay for it layered on.
        Called for every package write (install, upgrade, preview) and for
        the re-derivation an overlay write does, so the row always holds the
        effective spec. Kinds that can't be adapted return the spec as it
        is."""
        return spec

    def history_spec(self, spec: TSpec) -> dict[str, Any]:
        """What change history shows (and diffs). Kinds with secret-bearing
        fields MUST override this to redact them (history.redact) and return
        the real values from `secret_values`."""
        return spec.canonical()

    def secret_values(self, spec: TSpec) -> dict[str, Any]:
        """The values `history_spec` redacts, keyed as `with_secrets` expects.
        Stored encrypted beside the revision, for restores only."""
        return {}

    def with_secrets(self, state: dict[str, Any], secrets: dict[str, Any]) -> dict[str, Any]:
        """A recorded (redacted) state with its secret values put back."""
        return state

    # ---- shared semantics --------------------------------------------------

    async def apply(
        self,
        spec: TSpec,
        ctx: ApplyContext,
        *,
        existing: Any = None,
        must_create: bool = False,
        keep: Iterable[str] = (),
    ) -> ApplyResult:
        """Create or update the resource described by `spec`.

        `existing`: the row being edited, when the caller already resolved it
        (a REST PATCH may rename, so the new key alone wouldn't find it).
        `must_create`: refuse to update an existing row (REST POST contract).
        `keep`: fields the caller didn't set; an existing row keeps its value.
        """
        from app.services.resources.history import record_revision

        if ctx.origin == "package":
            # The org's overlay on what the package ships, if any.
            spec = await self.layered(spec, ctx)
        new_key = self.key_of(spec)
        row = existing if existing is not None else await self.find(ctx, new_key)

        if row is not None and must_create:
            raise ResourceConflict(f"{self.label} '{new_key}' already exists")

        # A rename must not collide with another row of the same kind.
        if row is not None and self.key_of_row(row) != new_key:
            clash = await self.find(ctx, new_key)
            if clash is not None and clash is not row:
                raise ResourceConflict(f"{self.label} '{new_key}' already exists")

        current = await self.current_spec(ctx, row) if row is not None else None
        keep = set(keep)
        if current is not None and ctx.origin == "package":
            # A package declares where its resource starts (a source's poll
            # ships switched off); the operator's switch since then stays.
            keep |= set(self.switch_fields)
        if current is not None and keep:
            spec = spec.model_copy(update={field: getattr(current, field) for field in keep})
        if current is not None:
            pinned = self.pinned_fields(row)
            if pinned:
                spec = spec.model_copy(update={field: getattr(current, field) for field in pinned})
        new_canonical = self.history_spec(spec)

        # ---- create ----------------------------------------------------------
        if row is None:
            changes = diff_specs(None, new_canonical)
            # Checked in dry runs too: a preview must refuse what the real
            # apply would refuse (e.g. an inactive target), or a package
            # preview says "fine" for an install that then fails.
            await self.check_new_references(spec, ctx, None)
            if ctx.dry_run:
                return ApplyResult("create", changes=changes)
            row = self.new_row(spec, ctx)
            if ctx.restore_resource_id is not None:
                row.id = ctx.restore_resource_id
            await self.write_row(row, spec, ctx, None)
            self._stamp(row, spec, ctx)
            ctx.db.add(row)
            await ctx.db.flush()  # assigns the id effects and history refer to
            revision = await record_revision(
                ctx, self, row, "create", new_canonical, changes, self.secret_values(spec)
            )
            for effect in self.effects("create", row):
                ctx.effects.add(effect)
            return ApplyResult("create", obj=row, changes=changes, revision=revision)

        # ---- update ----------------------------------------------------------
        decision = self.ownership(row, ctx)
        if decision == "refuse" and ctx.restored_from_id is not None:
            # A restore is a direct edit, whatever it would change.
            raise PackageOwned(
                package_owned_message(
                    self.label, self.key_of_row(row), package_install_of(row.managed_by) or "",
                    "restore",
                )
            )
        if decision == "skip":
            reason = None
            if row.managed_by is None:
                detached = self._detached_from_this(row, ctx)
                if detached is not None:
                    warning = (
                        f"{self.label} '{new_key}' was detached from this package"
                        f"{detached}; '{ctx.managed_by}' leaves it as is"
                    )
                else:
                    warning = (
                        f"{self.label} '{new_key}' exists and was created or edited by "
                        f"hand; '{ctx.managed_by}' leaves it as is"
                    )
                if self._adoptable(row, ctx):
                    warning += " (install with adoptUnmanaged to take it over)"
                    reason = "edited_by_hand"
                warning += "."
            else:
                manager = row.managed_by
                if manager == "config" and getattr(row, "config_name", None):
                    manager = f"config '{row.config_name}'"
                else:
                    manager = f"'{manager}'"
                warning = (
                    f"{self.label} '{new_key}' exists but is managed by "
                    f"{manager}. Skipping."
                )
                if package_install_of(row.managed_by) and ctx.origin == "config":
                    warning += (
                        " Adapt it with an overlay, or detach it from the package"
                        " to manage it here."
                    )
            return ApplyResult("skipped", obj=row, warning=OwnershipSkip(warning), reason=reason)

        changes = diff_specs(self.history_spec(current), new_canonical)
        if decision == "refuse":
            # A package-owned row: operator state may change directly (the
            # package keeps it unless it declares the field), nothing else.
            if changes and not set(changes) <= set(self.operator_state_fields):
                raise PackageOwned(
                    package_owned_message(
                        self.label, self.key_of_row(row),
                        package_install_of(row.managed_by) or "", "update",
                    )
                )
            decision = "write"  # and the row keeps its manager (_stamp: api)
        adopting = decision == "adopt"
        if decision == "write_detach" and changes and set(changes) <= set(self.switch_fields):
            # Only switched on or off by hand: the row stays with its package
            # or config, whose later updates still reach it.
            decision = "write"

        if not changes and not adopting:
            # Nothing about the resource changes. A config/package apply may
            # still need ownership bookkeeping (adopting a manual row, or a
            # checksum from an older format) — never a revision or an effect.
            # An API no-op leaves the row alone entirely, including its
            # managed_by: only an actual manual change detaches it.
            if ctx.origin != "api" and not ctx.dry_run and self._needs_restamp(row, spec, ctx):
                self._stamp(row, spec, ctx)
                await ctx.db.flush()
            return ApplyResult("unchanged", obj=row)

        if any(field in changes for field in self.reference_fields):
            await self.check_new_references(spec, ctx, current)

        warning = reason = None
        if adopting:
            # Reported even when the content already matches: the row changes
            # hands, and from now on goes with the package.
            reason = "adopted"
            warning = (
                f"{self.label} '{new_key}' was created or edited by hand and "
                f"{'will be' if ctx.dry_run else 'was'} taken over by '{ctx.managed_by}'"
            )
            if self.deleted_with_package:
                warning += "; uninstalling the package will delete it"
            warning += "."

        if ctx.dry_run:
            return ApplyResult("update", obj=row, changes=changes, warning=warning, reason=reason)

        if changes:
            await self.write_row(row, spec, ctx, current)
        if decision == "write_detach":
            row.managed_by = None
            row.config_name = None
            row.config_checksum = None
        else:
            self._stamp(row, spec, ctx)
        await ctx.db.flush()

        # An adoption without content changes still gets its revision: it
        # records the new manager.
        revision = await record_revision(
            ctx, self, row, "update", new_canonical, changes, self.secret_values(spec)
        )
        if changes:
            for effect in self.effects("update", row):
                ctx.effects.add(effect)
        return ApplyResult(
            "update", obj=row, changes=changes, warning=warning, reason=reason, revision=revision
        )

    async def delete(self, row: Any, ctx: ApplyContext) -> None:
        """Delete a resource. History keeps its last state, so it can be
        inspected (and later restored) after the row is gone."""
        from app.services.resources.history import record_revision

        self.refuse_package_delete(row, ctx)
        if ctx.dry_run:
            return
        current = await self.current_spec(ctx, row)
        last = self.history_spec(current)
        effects = self.effects("delete", row)
        await record_revision(
            ctx, self, row, "delete", last, diff_specs(last, None), self.secret_values(current)
        )
        await ctx.db.delete(row)
        await ctx.db.flush()
        for effect in effects:
            ctx.effects.add(effect)

    # ---- package ownership -------------------------------------------------

    @property
    def operator_state_fields(self) -> tuple[str, ...]:
        """Fields a direct write may change on a package-owned row without
        detaching it: the operator state a package keeps unless it declares
        the field (keep_unless_declared)."""
        return self.keep_unless_declared

    def refuse_package_delete(self, row: Any, ctx: ApplyContext) -> None:
        """A direct delete of a package-owned row is refused: uninstall the
        package, or detach the row first."""
        install = package_install_of(getattr(row, "managed_by", None))
        if ctx.origin == "api" and install:
            raise PackageOwned(
                package_owned_message(
                    self.label, self.key_of_row(row), install, "delete",
                    can_switch_off="is_active" in self.operator_state_fields,
                )
            )

    async def detach(self, row: Any, ctx: ApplyContext, *, package_name: Optional[str] = None) -> Any:
        """Detach a package-owned row: it becomes a manual row with the values
        it has, which the package no longer upgrades and an uninstall leaves.
        `detached_from` records from which install, when and by whom; the
        revision (cause "detach") shows managed_by going from pkg:… to none.
        The row must be locked (found FOR UPDATE) by the caller."""
        from datetime import datetime, timezone

        from app.services.resources.history import record_revision

        install = package_install_of(row.managed_by)
        if install is None:
            raise ApplierError(f"{self.label} '{self.key_of_row(row)}' doesn't belong to a package")
        current = await self.current_spec(ctx, row)
        state = self.history_spec(current)
        before = row.managed_by
        row.managed_by = None
        row.config_name = None
        row.config_checksum = None
        row.detached_from = {
            "install_name": install,
            "package_name": package_name,
            "detached_at": datetime.now(timezone.utc).isoformat(),
            "detached_by": str(ctx.actor_user_id) if ctx.actor_user_id else None,
            "detached_by_email": await ctx.actor_email(),
        }
        await ctx.db.flush()
        return await record_revision(
            ctx, self, row, "update", state, {"managed_by": {"from": before, "to": None}},
            self.secret_values(current),
        )

    def _detached_from_this(self, row: Any, ctx: ApplyContext) -> Optional[str]:
        """For a package apply meeting a manual row this package's install
        was detached from: " by <who> on <date>" (possibly empty), else None."""
        detached = getattr(row, "detached_from", None)
        if not isinstance(detached, dict) or ctx.origin != "package":
            return None
        if f"pkg:{detached.get('install_name')}" != ctx.managed_by:
            return None
        who = detached.get("detached_by_email") or detached.get("detached_by")
        when = (detached.get("detached_at") or "")[:10]
        return (f" by {who}" if who else "") + (f" on {when}" if when else "")

    # ---- internals ---------------------------------------------------------

    def _adoptable(self, row: Any, ctx: ApplyContext) -> bool:
        """Would adoptUnmanaged take this skipped row over? Asked of the
        kind's own `ownership`, so a row it protects for its own reasons
        (a default role) is never offered."""
        if ctx.origin != "package" or ctx.adopt_unmanaged:
            return False
        return self.ownership(row, dataclasses.replace(ctx, adopt_unmanaged=True)) == "adopt"

    def _stamp(self, row: Any, spec: TSpec, ctx: ApplyContext) -> None:
        if ctx.origin == "api":
            return  # manual rows stay unmanaged
        row.managed_by = ctx.managed_by
        row.config_name = ctx.config_name
        row.config_checksum = spec.checksum()
        if getattr(row, "detached_from", None) is not None:
            row.detached_from = None  # managed again (adopted)

    def _needs_restamp(self, row: Any, spec: TSpec, ctx: ApplyContext) -> bool:
        return (
            row.managed_by != ctx.managed_by
            or row.config_name != ctx.config_name
            or row.config_checksum != spec.checksum()
        )
