"""Database URLs built from DATABASE_* parts, and the direct-connection port.

A cloud IAM database login has an `@` in it (`sinas@my-project.iam`), and a
password may hold `@`, `:` or `/`: both are percent-encoded into the URLs,
so every driver gets them back exactly. DATABASE_DIRECT_PORT (a database
proxy beside each process, the Helm chart's databaseProxy) moves the
direct connections, and only those, to another port.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.engine import make_url

from app.core.config import Settings

BASE = {
    "database_user": "sinas@my-project.iam",
    "database_password": "p@ss:w/rd%",
    "database_host": "pgbouncer",
    "database_port": "5432",
    "database_name": "sinas",
}


@pytest.mark.parametrize("prop", ["get_database_url", "get_database_direct_url"])
def test_credentials_round_trip(prop):
    url = make_url(getattr(Settings(**BASE), prop))
    assert (url.username, url.password) == (BASE["database_user"], BASE["database_password"])
    assert url.database == "sinas"


def test_async_url_keeps_the_credentials():
    """app/core/database.py swaps the scheme for asyncpg's."""
    url = Settings(**BASE).get_database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    parsed = make_url(url)
    assert (parsed.username, parsed.password, parsed.host) == (
        BASE["database_user"], BASE["database_password"], "pgbouncer"
    )


def test_plain_credentials_are_unchanged():
    s = Settings(**{**BASE, "database_user": "sinas", "database_password": "pw"})
    assert s.get_database_url == "postgresql://sinas:pw@pgbouncer:5432/sinas"


def test_an_explicit_database_url_still_wins():
    s = Settings(**BASE, database_url="postgresql://u:p@elsewhere:5432/x")
    assert s.get_database_url == "postgresql://u:p@elsewhere:5432/x"


def test_direct_port_defaults_to_database_port():
    s = Settings(**BASE, database_direct_host="db.internal")
    assert s.direct_port == 5432
    assert make_url(s.get_database_direct_url).port == 5432


def test_direct_port_moves_only_the_direct_connections():
    s = Settings(**BASE, database_direct_host="127.0.0.1", database_direct_port="6432")
    direct = make_url(s.get_database_direct_url)
    assert (direct.host, direct.port) == ("127.0.0.1", 6432)
    pooled = make_url(s.get_database_url)
    assert (pooled.host, pooled.port) == ("pgbouncer", 5432)


def test_alembic_round_trips_an_encoded_login():
    """alembic/env.py doubles "%" before set_main_option (configparser)."""
    from alembic.config import Config

    s = Settings(**BASE, database_direct_host="127.0.0.1", database_direct_port="6432")
    cfg = Config()
    cfg.set_main_option("sqlalchemy.url", s.get_database_direct_url.replace("%", "%%"))
    url = make_url(cfg.get_main_option("sqlalchemy.url"))
    assert (url.username, url.password, url.port) == (
        BASE["database_user"], BASE["database_password"], 6432
    )


async def test_builtin_database_uses_the_direct_port():
    """The scheduler's sinas_data check and the built-in connection record
    both go to the direct host and port (the proxy), never pgbouncer."""
    from app.scheduler import service as scheduler_service

    s = Settings(
        **BASE, database_direct_host="127.0.0.1", database_direct_port="6432",
        builtin_database_enabled=True,
    )
    conn = MagicMock(fetchval=AsyncMock(return_value=1), execute=AsyncMock(), close=AsyncMock())
    from app.core.encryption import encryption_service

    # An install moving off a password login: the saved record still has it.
    existing = SimpleNamespace(
        host="db.old.internal", port=5432,
        username="sinas", password=encryption_service.encrypt("old-password"),
    )
    result = MagicMock(scalar_one_or_none=MagicMock(return_value=existing))
    session = MagicMock(execute=AsyncMock(return_value=result), commit=AsyncMock())
    session_cm = MagicMock(
        __aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=False)
    )
    with (
        patch.object(scheduler_service, "settings", s),
        patch.object(scheduler_service, "asyncpg") as pg,
        patch.object(scheduler_service, "AsyncSessionLocal", return_value=session_cm),
    ):
        pg.connect = AsyncMock(return_value=conn)
        await scheduler_service._initialize_builtin_database()

    kwargs = pg.connect.await_args.kwargs
    assert (kwargs["host"], kwargs["port"], kwargs["user"]) == ("127.0.0.1", 6432, BASE["database_user"])
    conn.execute.assert_not_awaited()  # sinas_data exists: no CREATE DATABASE
    assert (existing.host, existing.port) == ("127.0.0.1", 6432)
    assert existing.username == BASE["database_user"]
    assert encryption_service.decrypt(existing.password) == BASE["database_password"]
    session.commit.assert_awaited()


async def test_builtin_database_left_alone_when_unchanged():
    from app.core.encryption import encryption_service
    from app.scheduler import service as scheduler_service

    s = Settings(**BASE, database_direct_host="db.internal", builtin_database_enabled=True)
    conn = MagicMock(fetchval=AsyncMock(return_value=1), execute=AsyncMock(), close=AsyncMock())
    saved = encryption_service.encrypt(BASE["database_password"])
    existing = SimpleNamespace(
        host="db.internal", port=5432, username=BASE["database_user"], password=saved
    )
    result = MagicMock(scalar_one_or_none=MagicMock(return_value=existing))
    session = MagicMock(execute=AsyncMock(return_value=result), commit=AsyncMock())
    session_cm = MagicMock(
        __aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=False)
    )
    with (
        patch.object(scheduler_service, "settings", s),
        patch.object(scheduler_service, "asyncpg") as pg,
        patch.object(scheduler_service, "AsyncSessionLocal", return_value=session_cm),
    ):
        pg.connect = AsyncMock(return_value=conn)
        await scheduler_service._initialize_builtin_database()

    assert existing.password == saved
    session.commit.assert_not_awaited()
