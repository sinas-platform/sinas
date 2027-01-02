"""Switching a package's resource on by hand keeps it with its package.

Pinned here: a package ships a pipeline switched off; an operator switches it on (the only way to start it). That
is operator state (keep_unless_declared), so the pipeline stays managed by the package, and the package's next
install or upgrade still reaches it: a changed step is applied, and it stays switched on. Changing anything else
by hand is refused: a package row is read-only until it is detached.
"""

import uuid

import pytest

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pipeline import Pipeline
from app.models.user import User
from app.services.package_service import PackageService
from app.services.resources import ApplyContext
from app.services.resources.base import PackageOwned
from app.services.resources.pipelines import PipelineApplier

PACKAGE_YAML = """
apiVersion: sinas.co/v1
kind: SinasPackage
package:
  name: {pkg}
  version: "{version}"
spec:
  functions:
    - namespace: {ns}
      name: fetch
      code: "def main(input): return input"
  pipelines:
    - namespace: {ns}
      name: poll
      description: {description}
      isActive: false
      steps:
        - name: fetch
          type: function
          function: {ns}/fetch
"""


def _names() -> tuple[str, str]:
    return f"pkg-{uuid.uuid4().hex[:8]}", f"ns{uuid.uuid4().hex[:6]}"


async def _pipeline(db: AsyncSession, ns: str) -> Pipeline:
    return (
        await db.execute(
            select(Pipeline)
            .where(Pipeline.namespace == ns, Pipeline.name == "poll")
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _by_hand(db: AsyncSession, owner: User, row: Pipeline, **fields) -> None:
    applier = PipelineApplier()
    spec = applier.spec_from_row(row).model_copy(update=fields)
    ctx = ApplyContext(db=db, origin="api", actor_user_id=str(owner.id), owner_user_id=str(owner.id))
    await applier.apply(spec, ctx, existing=row)
    await db.flush()


def _source(pkg: str, ns: str, version: str = "1.0.0", description: str = "Polls") -> str:
    return PACKAGE_YAML.format(pkg=pkg, ns=ns, version=version, description=description)


async def test_switching_on_by_hand_keeps_the_pipeline_with_its_package(db: AsyncSession, admin_user: User):
    pkg, ns = _names()
    await PackageService(db).install(_source(pkg, ns), str(admin_user.id))
    row = await _pipeline(db, ns)
    assert row.managed_by == f"pkg:{pkg}" and row.is_active is False

    await _by_hand(db, admin_user, row, is_active=True)
    row = await _pipeline(db, ns)
    assert row.is_active is True
    assert row.managed_by == f"pkg:{pkg}"


async def test_an_upgrade_reaches_a_switched_on_pipeline_and_leaves_it_on(db: AsyncSession, admin_user: User):
    pkg, ns = _names()
    await PackageService(db).install(_source(pkg, ns), str(admin_user.id))
    await _by_hand(db, admin_user, await _pipeline(db, ns), is_active=True)

    await PackageService(db).install(_source(pkg, ns, "1.0.1", "Polls, improved"), str(admin_user.id))
    row = await _pipeline(db, ns)
    assert row.description == "Polls, improved"  # the package's change arrived
    assert row.is_active is True  # and the operator's switch stayed
    assert row.managed_by == f"pkg:{pkg}"


async def test_a_new_install_still_starts_where_the_package_says(db: AsyncSession, admin_user: User):
    pkg, ns = _names()
    await PackageService(db).install(_source(pkg, ns), str(admin_user.id))
    assert (await _pipeline(db, ns)).is_active is False


async def test_any_other_change_by_hand_is_refused(db: AsyncSession, admin_user: User):
    # A package row is read-only by hand except its on/off switch: editing
    # anything else is refused (detach it first), and the row stays the package's.
    pkg, ns = _names()
    await PackageService(db).install(_source(pkg, ns), str(admin_user.id))
    with pytest.raises(PackageOwned):
        await _by_hand(
            db, admin_user, await _pipeline(db, ns), is_active=True, description="Fixed by hand"
        )
    row = await _pipeline(db, ns)
    assert row.managed_by == f"pkg:{pkg}"


SCHEDULED_YAML = """
apiVersion: sinas.co/v1
kind: SinasPackage
package:
  name: {pkg}
  version: "{version}"
spec:
  functions:
    - namespace: {ns}
      name: fetch
      code: "def main(input): return input"
{approval}
  pipelines:
    - namespace: {ns}
      name: poll
      steps:
        - name: fetch
          type: function
          function: {ns}/fetch
  schedules:
    - name: {ns}-poll
      scheduleType: pipeline
      pipelineName: {ns}/poll
      cronExpression: "* * * * *"
      description: {description}
"""


def _scheduled(pkg, ns, version="1.0.0", description="Every minute", approval=""):
    return SCHEDULED_YAML.format(pkg=pkg, ns=ns, version=version, description=description, approval=approval)


async def _schedule(db: AsyncSession, ns: str):
    from app.models.schedule import ScheduledJob

    return (
        await db.execute(
            select(ScheduledJob).where(ScheduledJob.name == f"{ns}-poll").execution_options(populate_existing=True)
        )
    ).scalar_one()


async def test_pausing_a_package_schedule_by_hand_keeps_it_and_an_upgrade_leaves_it_paused(
    db: AsyncSession, admin_user: User
):
    from app.services.resources.schedules import ScheduleApplier

    pkg, ns = _names()
    await PackageService(db).install(_scheduled(pkg, ns), str(admin_user.id))
    row = await _schedule(db, ns)
    assert row.is_active is True and row.managed_by == f"pkg:{pkg}"

    applier = ScheduleApplier()
    ctx = ApplyContext(db=db, origin="api", actor_user_id=str(admin_user.id), owner_user_id=str(admin_user.id))
    await applier.apply(applier.spec_from_row(row).model_copy(update={"is_active": False}), ctx, existing=row)
    await db.flush()
    row = await _schedule(db, ns)
    assert row.is_active is False and row.managed_by == f"pkg:{pkg}"

    await PackageService(db).install(_scheduled(pkg, ns, "1.0.1", "Every minute, improved"), str(admin_user.id))
    row = await _schedule(db, ns)
    assert row.description == "Every minute, improved"
    assert row.is_active is False


async def test_an_upgrade_still_applies_fields_that_are_not_the_switch(db: AsyncSession, admin_user: User):
    """keep_unless_declared isn't frozen for packages: an upgrade that adds requiresApproval applies it."""
    from app.models.function import Function

    pkg, ns = _names()
    await PackageService(db).install(_scheduled(pkg, ns), str(admin_user.id))
    await PackageService(db).install(
        _scheduled(pkg, ns, "1.0.1", approval="      requiresApproval: true"), str(admin_user.id)
    )
    fn = (
        await db.execute(
            select(Function).where(Function.namespace == ns, Function.name == "fetch")
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert fn.requires_approval is True
