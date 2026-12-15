"""Helpers shared by the integration tests."""

from __future__ import annotations

import time
from pathlib import Path

from alembic import command
from sqlalchemy import Engine, create_engine, text

from delphi.platform.db import alembic_config

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def upgrade(url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(MIGRATIONS_DIR, url), revision)


def downgrade(url: str, revision: str) -> None:
    command.downgrade(alembic_config(MIGRATIONS_DIR, url), revision)


def engine_as(url: str, role: str | None = None) -> Engine:
    """An engine whose sessions run as ``role`` (via ``SET ROLE`` at connect time), so grants
    are exercised without needing LOGIN roles with passwords."""
    options = "-c timezone=UTC" + (f" -c role={role}" if role else "")
    return create_engine(url, connect_args={"options": options})


LOCK_WAIT_S = 10  # how long a test waits for a session to queue on a lock

# `pg_locks` covers the whole server. Tests run in parallel, each on its own databases, and every
# database is migrated alike, so the same table can have the same oid in another test's database.
# A lock check counts only sessions connected to its own database.
OWN_DATABASE = "pid IN (SELECT pid FROM pg_stat_activity WHERE datname = current_database())"


def pending_on_advisory_lock(engine: Engine, key: int, mode: str) -> bool:
    """Whether a session waits for one-key advisory lock ``key`` in ``mode`` (``ShareLock`` or
    ``ExclusiveLock``), within ``LOCK_WAIT_S``. A thread still alive is not proof that it reached
    the lock (#437 review). A bigint key shows as classid 0, objid ``key``, objsubid 1."""
    deadline = time.monotonic() + LOCK_WAIT_S
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            waiting = conn.execute(
                text(
                    f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE}"
                    " AND locktype = 'advisory' AND NOT granted"
                    " AND classid = 0 AND objid = :key AND objsubid = 1 AND mode = :mode"
                ),
                {"key": key, "mode": mode},
            ).scalar_one()
        if waiting:
            return True
        time.sleep(0.05)
    return False
