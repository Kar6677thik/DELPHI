"""The pool's check before use (#285, docs/23 §4): a connection that sat idle for
``DELPHI_DB_PING_IDLE_S`` is checked, and replaced if the server dropped it; one used a moment
ago is handed out without a round trip."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import Engine, text

from delphi.platform import db as db_module
from delphi.platform.db import make_engine

IDLE_S = 5.0


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The pool's clock, moved by the test."""
    clock = [1_000.0]
    monkeypatch.setattr(db_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    return clock


@pytest.fixture
def engine(admin_url: str) -> Iterator[Engine]:
    made = make_engine(admin_url, pool_size=1, ping_idle_s=IDLE_S)
    yield made
    made.dispose()


def _pings(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    seen: list[int] = []
    real = engine.dialect.do_ping

    def counted(dbapi_connection: Any) -> bool:
        seen.append(1)
        return real(dbapi_connection)

    monkeypatch.setattr(engine.dialect, "do_ping", counted)
    return seen


def _pid(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())


def test_a_connection_used_a_moment_ago_is_not_checked(
    engine: Engine, now: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    pings = _pings(engine, monkeypatch)
    first = _pid(engine)  # a new connection: nothing to check
    now[0] += IDLE_S - 0.1
    assert _pid(engine) == first
    assert pings == []


def test_an_idle_connection_is_checked_before_use(
    engine: Engine, now: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    pings = _pings(engine, monkeypatch)
    first = _pid(engine)
    now[0] += IDLE_S
    assert _pid(engine) == first  # it answered, so it is used
    assert len(pings) == 1


def test_an_idle_connection_the_server_dropped_is_replaced(
    engine: Engine, now: list[float], admin_url: str
) -> None:
    first = _pid(engine)
    killer = make_engine(admin_url, pool_size=1)
    try:
        with killer.connect() as conn:
            assert conn.execute(text("SELECT pg_terminate_backend(:p)"), {"p": first}).scalar()
    finally:
        killer.dispose()
    now[0] += IDLE_S
    replaced = _pid(engine)  # no error: the check found it dead and opened another
    assert replaced != first


def test_a_failed_check_replaces_the_recently_used_connections_too(
    now: list[float], admin_url: str
) -> None:
    """#340 review: after a database restart, one connection sat idle and is checked, while
    another was used a moment ago and would skip its check. The failed check invalidates the
    whole pool, so the recent connection comes out fresh, not dead."""
    pair = make_engine(admin_url, pool_size=2, ping_idle_s=IDLE_S)
    try:
        idle, recent = pair.connect(), pair.connect()
        pids = [
            int(c.execute(text("SELECT pg_backend_pid()")).scalar_one()) for c in (idle, recent)
        ]
        idle.close()  # back in the pool first: it will be idle past the threshold
        now[0] += IDLE_S
        recent.close()  # just used
        killer = make_engine(admin_url, pool_size=1)
        try:
            with killer.connect() as conn:
                for pid in pids:
                    conn.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
        finally:
            killer.dispose()
        with pair.connect() as first, pair.connect() as second:  # the idle one, then the recent
            got = [
                int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                for c in (first, second)
            ]
        assert not set(got) & set(pids)
    finally:
        pair.dispose()


def test_zero_checks_every_checkout(admin_url: str) -> None:
    always = make_engine(admin_url, pool_size=1, ping_idle_s=0)
    try:
        assert always.pool._pre_ping
    finally:
        always.dispose()
