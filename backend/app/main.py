import asyncio
import logging
from contextlib import asynccontextmanager


from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app import __version__
from app.api.runtime import runtime_router
from app.api.v1 import router as api_v1_router
from app.core.auth import initialize_default_roles, initialize_superadmin, warn_if_users_lack_passwords
from app.core.database import AsyncSessionLocal, get_db
from app.core.templates import initialize_default_templates
from app.core.config import settings
from app.core.telemetry import fastapi_telemetry_config
from app.middleware.request_logger import RedactQueryTokensFilter, RequestLoggerMiddleware
from app.middleware.trace_context import TraceContextMiddleware
from app.services.clickhouse_logger import clickhouse_logger
from app.services.openapi_generator import generate_runtime_openapi


logger = logging.getLogger(__name__)

# uvicorn's access log prints each request's path with its query string; a
# setup link (`/ui/?token=...`, the console being served here in the lite
# profile) must not land there usable.
logging.getLogger("uvicorn.access").addFilter(RedactQueryTokensFilter())


async def _discover_executor_containers() -> None:
    # Discover existing Docker containers so /api/v1/containers and /workers
    # endpoints can report accurate state.  The workers/pool are *created* by
    # the scheduler (or explicit scale calls); here we only discover.
    # Skipped entirely for non-Docker executors (k8s / single-container), and
    # in all-in-one: there the scheduler runs in this process on the same
    # singletons, and marking them initialized here made its initialize() a
    # no-op, so no worker or pool container was ever created.
    discover_only = settings.code_execution_enabled and not settings.all_in_one
    if discover_only and settings.sandbox_executor == "docker_pool":
        try:
            from app.services.container_pool import container_pool

            await container_pool._discover_existing_containers()
            container_pool._initialized = True
            print(
                f"✅ Discovered {len(container_pool.idle)} sandbox containers"
            )
        except Exception as e:
            print(f"⚠️  Container pool discovery skipped: {e}")

    if discover_only and settings.trusted_executor == "docker_shared":
        try:
            from app.services.shared_worker_manager import shared_worker_manager

            await shared_worker_manager._discover_existing_workers()
            shared_worker_manager._initialized = True
            print(
                f"✅ Discovered {len(shared_worker_manager.workers)} shared containers"
            )
        except Exception as e:
            print(f"⚠️  Shared worker discovery skipped: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Validate critical secrets are not defaults
    if settings.secret_key == "your-secret-key-change-in-production":
        if not settings.debug:
            raise RuntimeError(
                "SECRET_KEY is still the default value. Set a secure SECRET_KEY before running in production."
            )
        logger.warning("SECRET_KEY is the default value — acceptable only in debug mode")

    if not settings.encryption_key:
        if not settings.debug:
            raise RuntimeError(
                "ENCRYPTION_KEY is not set. Set a Fernet key before running in production."
            )
        logger.warning("ENCRYPTION_KEY is not set — encrypted data will not survive restarts")

    # Non-root permission problems (file storage, Docker socket): loud, not
    # fatal; the System page repeats them as critical warnings.
    from app.core.runtime_checks import log_runtime_problems

    log_runtime_problems("backend")

    # Startup - Redis connection
    from app.core.redis import close_redis, get_redis

    redis = await get_redis()
    await redis.ping()
    print("✅ Redis connection established")

    # OpenTelemetry (off unless OTEL_ENABLED): request spans come from
    # FastAPI's native support (telemetry= below), on this provider.
    from app.core.telemetry import init_telemetry

    init_telemetry("all-in-one" if settings.all_in_one else "backend")

    # --- Idempotent tasks: safe on all replicas ---

    # Initialize default roles
    async with AsyncSessionLocal() as db:
        await initialize_default_roles(db)

    # Initialize superadmin user
    async with AsyncSessionLocal() as db:
        await initialize_superadmin(db)

    # Warn if any users have no password set when AUTH_MODE requires one
    async with AsyncSessionLocal() as db:
        await warn_if_users_lack_passwords(db)

    # Initialize default templates
    async with AsyncSessionLocal() as db:
        await initialize_default_templates(db)

    await _discover_executor_containers()

    # Apply ClickHouse storage/TTL migration
    try:
        await asyncio.to_thread(clickhouse_logger.apply_storage_migration)
    except Exception as e:
        print(f"⚠️  ClickHouse storage migration skipped: {e}")

    # All-in-one ("lite") profile: run queue workers, scheduler and CDC as
    # tasks in this process instead of dedicated containers. Requires a
    # single uvicorn worker and a single replica (singleton loops).
    if settings.all_in_one:
        from app.core.allinone import runtime as allinone_runtime

        await allinone_runtime.start()

    yield

    # Shutdown
    if settings.all_in_one:
        from app.core.allinone import runtime as allinone_runtime

        await allinone_runtime.stop()

    from app.services.database_pool import DatabasePoolManager

    await DatabasePoolManager.get_instance().close_all()

    from app.providers.clients import close_shared_clients

    await close_shared_clients()
    await clickhouse_logger.aclose()
    await close_redis()

    from app.core.telemetry import flush_telemetry

    flush_telemetry()



# Create main application with runtime API documentation
app = FastAPI(
    title="SINAS Runtime API",
    description="Execute AI agents, webhooks, and continue conversations",
    version=__version__,
    lifespan=lifespan,
    docs_url=None,  # We'll create custom docs endpoint
    openapi_url=None,  # We'll create custom OpenAPI endpoint
    telemetry=fastapi_telemetry_config(),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    # Pagination headers (GET /chats) must be readable by browser clients
    # on another origin, such as the console's dev server.
    expose_headers=["X-Next-Cursor", "Link", "X-Truncated"],
)

# Add request logging middleware
app.add_middleware(RequestLoggerMiddleware)
# Outside the request logger and CORS, and on the root app so every mounted
# sub-app serves the request inside the trace context the caller sent.
app.add_middleware(TraceContextMiddleware)


@app.middleware("http")
async def add_version_header(request, call_next):
    """Stamp every response with the platform version — registered on the
    root app so mounted sub-apps (/api/v1, adapters) inherit it. Lets
    clients and operators confirm which build answered without /info."""
    response = await call_next(request)
    response.headers["X-Sinas-Version"] = __version__
    return response

_servers = [
    {"url": "/", "description": "Runtime API"},
    {"url": "/api/v1", "description": "Management API"},
    {"url": "/adapters/openai", "description": "OpenAI Adapter"},
]

# Create management API sub-application
management_app = FastAPI(
    title="SINAS Management API",
    description="Manage agents, functions, webhooks, schedules, and configuration",
    version=__version__,
    docs_url="/docs",
    openapi_url="/openapi.json",
    servers=_servers,
    telemetry=fastapi_telemetry_config(),
)

# Include management routes in sub-app
management_app.include_router(api_v1_router)

# Mount management app at /api/v1
app.mount("/api/v1", management_app)

# Create OpenAI adapter sub-application
adapters_openai_app = FastAPI(
    title="SINAS OpenAI Adapter",
    description="OpenAI SDK-compatible API for SINAS agents and LLM providers",
    version=__version__,
    docs_url="/docs",
    openapi_url="/openapi.json",
    servers=_servers,
    telemetry=fastapi_telemetry_config(),
)

adapters_openai_app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

from app.adapters.openai.endpoints import router as openai_adapter_router

adapters_openai_app.include_router(openai_adapter_router)

# Mount adapter app at /adapters/openai
app.mount("/adapters/openai", adapters_openai_app)

# Include runtime API routes (root level)
app.include_router(runtime_router)

# A failed LLM call or agent turn (budget_exceeded, rate_limited,
# provider_unavailable, ...) answers with its own status and the error
# envelope, on every app; in OpenAI's error format on the OpenAI-compatible
# adapter (app/providers/errors.py).
from app.providers.errors import install_error_handler

for _api in (app, management_app):
    install_error_handler(_api)
install_error_handler(adapters_openai_app, openai_format=True)

# A write an applier refuses answers with its own status wherever it
# surfaces (e.g. 409 for a direct delete of a package-owned row), not as a
# generic 500. Endpoints that catch it themselves are unaffected.
from app.services.resources.base import install_applier_error_handler

for _api in (app, management_app):
    install_applier_error_handler(_api)

# A request that fails validation answers 422 without echoing any credential
# it carried (app/core/validation_errors.py).
from app.core.validation_errors import install_validation_error_handler

for _api in (app, management_app, adapters_openai_app):
    install_validation_error_handler(_api)

# A write refused by a full Redis (noeviction) answers 503 with what to do
# rather than an anonymous 500 (app/core/redis.py).
from app.core.redis import install_redis_oom_handler

for _api in (app, management_app):
    install_redis_oom_handler(_api)
install_redis_oom_handler(adapters_openai_app, openai_format=True)

# Console SPA served from this process (lite profile — replaces the console
# container). app.frontend() is only consulted when no API route matched, so
# the runtime routes above keep priority; the console owning exactly the /ui
# prefix (Vite base '/ui/', see #169) is what makes cohabitation safe.
if settings.serve_console:
    from pathlib import Path

    from fastapi.responses import RedirectResponse

    if Path(settings.console_dist_path).is_dir():
        app.frontend("/ui", directory=settings.console_dist_path)

        @app.get("/", include_in_schema=False)
        async def _console_redirect():
            # Same behavior as the console nginx: bare domain → /ui/
            return RedirectResponse(url="/ui/", status_code=302)
    else:
        logger.warning(
            "SERVE_CONSOLE=true but %s does not exist — console not served",
            settings.console_dist_path,
        )


# Dynamic OpenAPI endpoint for runtime API
@app.get("/openapi.json", include_in_schema=False)
async def get_runtime_openapi(db: AsyncSession = Depends(get_db)):
    """Generate dynamic OpenAPI spec showing all active webhooks and agents."""
    spec = await generate_runtime_openapi(db)
    return JSONResponse(content=spec)


# Custom docs endpoint that uses dynamic OpenAPI
@app.get("/docs", include_in_schema=False)
async def get_runtime_docs():
    """Runtime API documentation using dynamic OpenAPI spec."""
    return get_swagger_ui_html(
        openapi_url="/openapi.json", title="SINAS Runtime API - Documentation"
    )


@app.get("/health")
async def health_check():
    return {"status": "healthy"}


if __name__ == "__main__":
    import uvicorn

    # Trusted proxies come from FORWARDED_ALLOW_IPS, as with the CLI.
    uvicorn.run(app, host="0.0.0.0", port=8000, proxy_headers=True)
