"""Database access (docs/17).

SQLAlchemy 2 with the psycopg 3 driver. Engines are created by the composition root and passed
explicitly; there is no module-level engine. Every connection runs in UTC.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, create_engine, event, exc, text
from sqlalchemy.orm import Session, sessionmaker

from delphi.platform.settings import sqlalchemy_url

# When a pooled connection last went back to the pool (``time.monotonic()``), in its ``info``.
_CHECKED_IN = "delphi_checked_in"


def make_engine(
    url: str,
    *,
    pool_size: int = 5,
    connect_timeout_s: int = 5,
    application_name: str = "delphi",
    ping_idle_s: float = 0.0,
) -> Engine:
    """An engine whose pool checks a connection before handing it out, if it has sat in the
    pool for ``ping_idle_s`` or more (0: every time). A failed check means the server dropped
    its connections, so, as SQLAlchemy's own pre-ping does, it invalidates every connection the
    pool held, recently used ones too, and hands out a fresh one. One used more recently is
    handed out as it is (#285: a Guardian session checks out about 36 connections, each check a
    round trip). If the server dropped it and no idle check saw that first, the statement that
    finds out fails, and the pool then replaces every connection it held."""
    engine = create_engine(
        sqlalchemy_url(url),
        pool_size=pool_size,
        max_overflow=pool_size,
        pool_pre_ping=ping_idle_s <= 0,
        connect_args={
            "connect_timeout": connect_timeout_s,
            "application_name": application_name,
            "options": "-c timezone=UTC",
        },
    )
    if ping_idle_s > 0:
        _ping_when_idle(engine, ping_idle_s)
    return engine


def _ping_when_idle(engine: Engine, idle_s: float) -> None:
    @event.listens_for(engine, "checkin")
    def stamp(dbapi_connection: Any, record: Any) -> None:
        record.info[_CHECKED_IN] = time.monotonic()

    @event.listens_for(engine, "checkout")
    def check(dbapi_connection: Any, record: Any, proxy: Any) -> None:
        checked_in = record.info.get(_CHECKED_IN)
        if checked_in is None or time.monotonic() - checked_in < idle_s:
            return  # just opened, or used a moment ago
        try:
            engine.dialect.do_ping(dbapi_connection)
        except Exception as error:
            # The server dropped it, so likely every connection the pool holds: invalidate them
            # all (connections used a moment ago skip their check) and hand out a fresh one.
            raise exc.InvalidatePoolError(str(error)) from error


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


@contextmanager
def transaction(factory: sessionmaker[Session]) -> Iterator[Session]:
    """One unit of work: commit on success, roll back on any exception."""
    with factory.begin() as session:
        yield session


def ping(engine: Engine, timeout_ms: int) -> None:
    """Raise if the database does not answer ``SELECT 1`` within ``timeout_ms``."""
    with engine.connect() as conn:
        conn.execute(
            text("SELECT set_config('statement_timeout', :t, true)"), {"t": str(timeout_ms)}
        )
        conn.execute(text("SELECT 1"))


def alembic_config(migrations_dir: Path, url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(migrations_dir))
    # ConfigParser interpolation treats % specially (it appears in URL-encoded passwords).
    cfg.set_main_option("sqlalchemy.url", sqlalchemy_url(url).replace("%", "%%"))
    return cfg


def migration_head(migrations_dir: Path) -> str | None:
    script = ScriptDirectory.from_config(alembic_config(migrations_dir, "postgresql://"))
    return script.get_current_head()


def current_revision(conn: Connection) -> str | None:
    heads = MigrationContext.configure(conn).get_current_heads()
    return heads[0] if len(heads) == 1 else None
