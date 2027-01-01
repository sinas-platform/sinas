"""Standalone scheduler service for singleton tasks.

Runs as a separate process (python -m app.scheduler.service) so the backend
can be a pure stateless API server.  Handles:
  - Declarative config apply (on startup)
  - Sandbox container initialization
  - Shared container management
  - APScheduler cron jobs
"""

import asyncio
import json
import logging
import signal
import uuid

import asyncpg
from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.encryption import encryption_service
from app.core.redis import close_redis, get_redis
from app.models.database_connection import DatabaseConnection
from app.models.schedule import ScheduledJob
from app.models.user import Role, User, UserRole
from app.scheduler.jobs.cleanup_expired_chats import cleanup_expired_chats
from app.scheduler.jobs.cleanup_expired_provider_credentials import (
    cleanup_expired_provider_credentials,
)
from app.scheduler.jobs.poll_provider_batches import poll_provider_batches
from app.schemas.config import ConfigApplyResponse
from app.services.config_apply import ConfigApplyService
from app.services.config_parser import ConfigParser
from app.services.container_pool import container_pool
from app.services.scheduler import scheduler
from app.services.shared_worker_manager import shared_worker_manager

logger = logging.getLogger(__name__)

SCHEDULER_CHANNEL = "sinas:scheduler:jobs"


async def _maintain_tool_result_partitions() -> None:
    """Create future partitions and drop expired ones for tool_call_results."""
    from app.services.tool_result_store import ensure_partitions, cleanup_expired_partitions
    async with AsyncSessionLocal() as db:
        await ensure_partitions(db)
        dropped = await cleanup_expired_partitions(db)
        if dropped:
            logger.info(f"Dropped {dropped} expired tool_call_results partition(s)")


def _saved_password(ciphertext: str | None) -> str | None:
    """A saved connection password, or None when it can't be read back
    (a rotated ENCRYPTION_KEY): then it is saved again."""
    if not ciphertext:
        return None
    try:
        return encryption_service.decrypt(ciphertext)
    except Exception:
        return None


async def _initialize_builtin_database() -> None:
    """Ensure the sinas_data database and its Database Connection record exist."""
    if not settings.builtin_database_enabled:
        # Operators who bring their own connections shouldn't have a data store
        # provisioned for them. Only creation is skipped — an already-created
        # sinas_data database and its record are left untouched, so toggling
        # this off is not destructive and can be reversed.
        logger.info(
            "Built-in database disabled (BUILTIN_DATABASE_ENABLED=false) — "
            "not creating sinas_data or its Database Connection"
        )
        return

    direct_host = settings.database_direct_host or settings.database_host
    try:
        conn = await asyncpg.connect(
            host=direct_host,
            port=settings.direct_port,
            user=settings.database_user,
            password=settings.database_password,
            database=settings.database_name,
            # DATABASE_DIRECT_SSLMODE / _SSLROOTCERT; None = asyncpg default.
            ssl=settings.database_direct_asyncpg_ssl(),
        )
        try:
            exists = await conn.fetchval(
                "SELECT 1 FROM pg_database WHERE datname = 'sinas_data'"
            )
            if not exists:
                await conn.execute("CREATE DATABASE sinas_data")
                print("✅ Created sinas_data database")
        finally:
            await conn.close()
    except Exception as e:
        print(f"⚠️  Could not ensure sinas_data database: {e}")
        logger.warning(f"Could not ensure sinas_data database: {e}")
        return

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(DatabaseConnection).where(DatabaseConnection.name == "built-in")
        )
        existing = result.scalar_one_or_none()

        if existing:
            # Keep it on the deployment's own login and direct address (not
            # pgbouncer): moving to a database proxy changes the port, and
            # often the user and password too (an IAM login).
            changed = []
            if (existing.host, existing.port) != (direct_host, settings.direct_port):
                existing.host, existing.port = direct_host, settings.direct_port
                changed.append(f"address {direct_host}:{settings.direct_port}")
            if existing.username != settings.database_user:
                existing.username = settings.database_user
                changed.append("user")
            if _saved_password(existing.password) != settings.database_password:
                existing.password = encryption_service.encrypt(settings.database_password)
                changed.append("password")
            if changed:
                await db.commit()
                print(f"✅ Updated built-in database connection ({', '.join(changed)})")
            return

        connection = DatabaseConnection(
            name="built-in",
            connection_type="postgresql",
            host=direct_host,
            port=settings.direct_port,
            database="sinas_data",
            username=settings.database_user,
            password=encryption_service.encrypt(settings.database_password),
            is_active=True,
            read_only=False,
            managed_by="system",
            config={"pool_size": 5, "max_overflow": 10},
        )
        db.add(connection)
        await db.commit()
        print("✅ Built-in database connection created (sinas_data)")


async def _listen_for_job_changes(stop_event: asyncio.Event) -> None:
    """Subscribe to Redis pub/sub and apply job changes to APScheduler."""
    redis = await get_redis()
    pubsub = redis.pubsub()
    await pubsub.subscribe(SCHEDULER_CHANNEL)
    logger.info(f"Listening for job changes on {SCHEDULER_CHANNEL}")

    try:
        while not stop_event.is_set():
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if msg is None:
                continue

            try:
                payload = json.loads(msg["data"])
                action = payload["action"]
                job_id = payload["job_id"]
            except (json.JSONDecodeError, KeyError) as e:
                logger.warning(f"Invalid scheduler message: {e}")
                continue

            if action == "remove":
                await scheduler.remove_job(job_id)
                logger.info(f"Removed job {job_id} from scheduler")
            elif action in ("add", "update"):
                async with AsyncSessionLocal() as db:
                    from sqlalchemy import select

                    result = await db.execute(
                        select(ScheduledJob).where(ScheduledJob.id == uuid.UUID(job_id))
                    )
                    job = result.scalar_one_or_none()

                if job is None:
                    logger.warning(f"Job {job_id} not found in DB, skipping {action}")
                    continue

                if action == "add":
                    await scheduler.add_job(job)
                    logger.info(f"Added job {job_id} ({job.name}) to scheduler")
                else:
                    await scheduler.update_job(job)
                    logger.info(f"Updated job {job_id} ({job.name}) in scheduler")
            else:
                logger.warning(f"Unknown scheduler action: {action}")
    finally:
        await pubsub.unsubscribe(SCHEDULER_CHANNEL)
        await pubsub.aclose()


async def apply_startup_config(db, config_file: str) -> ConfigApplyResponse:
    """The startup apply of CONFIG_FILE (AUTO_APPLY_CONFIG). Raises on any
    failure, so a broken config stops the boot.

    The one apply that may read a secret's `valueFromEnv` from this
    process's environment (app/core/secret_env.py): every request-driven
    apply refuses it.
    """
    # Look up superadmin user to own config-created resources
    admin_role_result = await db.execute(select(Role).where(Role.name == "Admins"))
    admin_role = admin_role_result.scalar_one_or_none()
    owner_user_id = None

    if admin_role:
        admin_member_result = await db.execute(
            select(UserRole)
            .where(UserRole.role_id == admin_role.id)
            # Deterministic: the owner of what the boot apply
            # creates must not change from one boot to the next.
            .order_by(UserRole.added_at, UserRole.id)
            .limit(1)
        )
        admin_member = admin_member_result.scalar_one_or_none()
        if admin_member:
            owner_user_id = str(admin_member.user_id)

    if not owner_user_id:
        # Fallback: use any user
        any_user_result = await db.execute(select(User).limit(1))
        any_user = any_user_result.scalar_one_or_none()
        if any_user:
            owner_user_id = str(any_user.id)

    if not owner_user_id:
        raise RuntimeError(
            "No users found in database — cannot apply config. Set SUPERADMIN_EMAIL "
            "(Helm: superadminEmail) so the first boot has an admin to own what the "
            "config creates; the backend creates that user at its startup"
        )

    with open(config_file) as f:
        config_yaml = f.read()

    config, validation = await ConfigParser.parse_and_validate(
        config_yaml, db=db, strict=False, allow_value_from_env=True
    )

    # `is_valid`, not `valid`: the wrong name raised AttributeError
    # here, so AUTO_APPLY_CONFIG=true crashed on every boot.
    if not validation.is_valid:
        logger.error("❌ Config validation failed:")
        for error in validation.errors:
            logger.error(f"  - {error.path}: {error.message}")
        raise RuntimeError("Config validation failed")

    if validation.warnings:
        logger.warning("⚠️  Config validation warnings:")
        # warnings are plain strings (errors are the objects with
        # .path/.message) — treating them as objects also crashed.
        for warning in validation.warnings:
            logger.warning(f"  - {warning}")

    apply_service = ConfigApplyService(
        db, config.metadata.name, owner_user_id=owner_user_id, allow_value_from_env=True
    )
    result = await apply_service.apply_config(config, dry_run=False)

    if not result.success:
        logger.error("❌ Config application failed:")
        for error in result.errors:
            logger.error(f"  - {error}")
        raise RuntimeError("Config application failed")

    logger.info("✅ Config applied successfully!")
    if result.summary.created:
        logger.info(f"  Created: {dict(result.summary.created)}")
    if result.summary.updated:
        logger.info(f"  Updated: {dict(result.summary.updated)}")
    if result.summary.unchanged:
        logger.info(f"  Unchanged: {dict(result.summary.unchanged)}")
    if result.summary.skipped:
        logger.warning(f"  Skipped (owned elsewhere): {dict(result.summary.skipped)}")
    return result


async def apply_configured_startup_config() -> None:
    """Apply CONFIG_FILE when AUTO_APPLY_CONFIG is on. Raises on any failure.

    The scheduler runs it at the start of run(). The all-in-one profile runs
    it in the API's startup instead, before the embedded scheduler task
    exists: a failure there is fatal to the process, as it is to the
    scheduler container in the full profile, instead of being logged by the
    task supervisor while the API keeps serving without its config.
    """
    if not (settings.config_file and settings.auto_apply_config):
        return
    logger.info(f"🔧 AUTO_APPLY_CONFIG enabled, applying config from {settings.config_file}...")
    async with AsyncSessionLocal() as db:
        try:
            await apply_startup_config(db, settings.config_file)
        except FileNotFoundError:
            logger.error(f"❌ Config file not found: {settings.config_file}")
            raise
        except Exception as e:
            logger.error(f"❌ Failed to apply config: {e}", exc_info=True)
            raise


async def prepare_startup() -> None:
    """The built-in database, then the startup config apply. In that order:
    a config may reference the built-in connection, which on a fresh install
    exists only once _initialize_builtin_database has created it."""
    await _initialize_builtin_database()
    await apply_configured_startup_config()


async def run(stop_event: asyncio.Event, *, prepared: bool = False) -> None:
    """Scheduler service body: startup, run until stop_event, graceful stop.

    Factored out of main() so the all-in-one profile can run it as a task
    inside the API process. Owns everything except signal handling and the
    shared Redis client's lifecycle (the caller closes that).

    prepared=True skips prepare_startup() (built-in database and startup
    config apply), for a caller that already ran it itself.
    """
    # --- Redis ---
    redis = await get_redis()
    await redis.ping()
    print("✅ Redis connection established")
    from app.services.queue_service import startup_redis_checks

    await startup_redis_checks(redis, "scheduler")

    from app.core.runtime_checks import log_runtime_problems

    log_runtime_problems("scheduler")

    # --- Built-in database (sinas_data), then the declarative config apply ---
    if not prepared:
        await prepare_startup()

    # --- Sandbox containers ---
    # Skipped entirely when code execution is off: no warm pool, no baked image
    # build, no shared workers. This is where the footprint saving actually
    # comes from — the executors are the heavy part, not the API process.
    if not settings.code_execution_enabled:
        logger.info(
            "Code execution disabled (CODE_EXECUTION_ENABLED=false) — "
            "skipping sandbox and shared-worker initialization"
        )
    else:
        async with AsyncSessionLocal() as db:
            if settings.sandbox_executor == "docker_pool":
                await container_pool.initialize(db)
            elif settings.sandbox_executor == "docker_ephemeral":
                # No warm pool — untrusted code runs in a fresh container per
                # execution. Pre-build the baked sandbox image so the first
                # execution doesn't pay the build (it self-corrects otherwise).
                from app.services.sandbox_image import build_sandbox_image

                try:
                    await build_sandbox_image(db)
                except Exception as e:
                    logger.warning(
                        "Sandbox image pre-build failed (will build on demand): %s", e
                    )

        # --- Shared containers ---
        if settings.trusted_executor == "docker_shared":
            await shared_worker_manager.initialize()
        elif settings.trusted_executor == "k8s_shared":
            # Pre-warm the trusted worker pods so the first shared-pool
            # execution doesn't pay a pod cold-start (dispatch self-heals
            # missing pods, so this is latency, not correctness).
            from app.services.executor.k8s_shared_trusted import ensure_trusted_pool

            async with AsyncSessionLocal() as db:
                await ensure_trusted_pool(db)

    # --- APScheduler ---
    await scheduler.start()

    # --- System jobs ---
    scheduler.scheduler.add_job(
        func=cleanup_expired_chats,
        trigger="interval",
        hours=1,
        id="system:cleanup_expired_chats",
        name="Cleanup expired chats",
        replace_existing=True,
    )
    logger.info("Registered system job: cleanup_expired_chats (every 1h)")

    scheduler.scheduler.add_job(
        func=cleanup_expired_provider_credentials,
        trigger="interval",
        minutes=15,
        id="system:cleanup_expired_provider_credentials",
        name="Delete expired run provider credentials",
        replace_existing=True,
    )
    logger.info("Registered system job: cleanup_expired_provider_credentials (every 15m)")

    scheduler.scheduler.add_job(
        func=poll_provider_batches,
        trigger="interval",
        minutes=1,
        id="system:poll_provider_batches",
        name="Poll provider-native LLM batches",
        replace_existing=True,
    )
    logger.info("Registered system job: poll_provider_batches (every 1m)")

    # Ensure tool_call_results partitions exist
    await _maintain_tool_result_partitions()

    scheduler.scheduler.add_job(
        func=_maintain_tool_result_partitions,
        trigger="interval",
        hours=24,
        id="system:maintain_tool_result_partitions",
        name="Maintain tool_call_results partitions",
        replace_existing=True,
    )
    logger.info("Registered system job: maintain_tool_result_partitions (every 24h)")

    # --- Operations metering (managed SaaS, default-off) ---
    if settings.metering_enabled:
        from datetime import UTC as _UTC
        from datetime import datetime as _dt
        from datetime import timedelta as _td

        from app.services import metering
        from app.services.metering import (
            push_jitter_seconds,
            run_push_cycle,
            run_snapshot_cycle,
            seed_redis_from_db,
        )

        if settings.trusted_executor == "inprocess":
            # §6 invariant: no process that runs client code may hold meter
            # write access. inprocess runs trusted functions inside THIS
            # credential-bearing process, so the count is forgeable. Managed
            # instances must use docker_shared.
            logger.warning(
                "METERING_ENABLED with TRUSTED_EXECUTOR=inprocess: trusted "
                "functions run inside a credential-bearing process, so the "
                "meter is NOT tamper-resistant. Use docker_shared for "
                "billable instances."
            )

        # Restore the live counter after a Redis restart (max of both sides)
        async with AsyncSessionLocal() as db:
            await seed_redis_from_db(db)

        snap_min = max(1, settings.metering_snapshot_minutes)
        scheduler.scheduler.add_job(
            func=run_snapshot_cycle,
            trigger="interval",
            minutes=snap_min,
            id="system:metering_snapshot",
            name="Snapshot usage counters",
            replace_existing=True,
        )

        # Per-instance start offset + trigger jitter so a fleet of instances
        # never pushes in sync (design doc §5a).
        push_min = max(1, settings.metering_push_minutes)
        offset = push_jitter_seconds(push_min)
        scheduler.scheduler.add_job(
            func=run_push_cycle,
            trigger="interval",
            minutes=push_min,
            jitter=30,
            start_date=_dt.now(_UTC) + _td(seconds=offset),
            id="system:metering_push",
            name="Push usage heartbeat",
            replace_existing=True,
        )
        logger.info(
            f"Registered metering jobs: snapshot every {snap_min}m, push every "
            f"{push_min}m (start offset {offset}s, instance={metering.instance_id()})"
        )

    # --- Pub/sub listener for live job changes ---
    listener_task = asyncio.create_task(_listen_for_job_changes(stop_event))

    print("🚀 Scheduler service running")
    # Kubernetes readiness/liveness (no-op unless the standalone process
    # started a heartbeat: app/core/heartbeat.py).
    from app.core import heartbeat

    heartbeat.mark_ready()
    await stop_event.wait()

    # --- Graceful shutdown ---
    print("🛑 Shutting down scheduler service...")
    listener_task.cancel()
    try:
        await listener_task
    except asyncio.CancelledError:
        pass
    await scheduler.stop()
    await container_pool.shutdown()
    print("👋 Scheduler service stopped")


async def main() -> None:
    # Standalone process only — embedded (all-in-one) mode inherits the API
    # process's logging config instead of installing this one at import time.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [scheduler] %(levelname)s %(name)s: %(message)s",
    )
    from app.core.telemetry import flush_telemetry, init_telemetry

    init_telemetry("scheduler")
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)
    from app.core import heartbeat

    heartbeat.start()
    try:
        await run(stop_event)
    finally:
        await heartbeat.stop()
        await close_redis()
        flush_telemetry()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
