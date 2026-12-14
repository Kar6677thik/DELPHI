"""#129: the Overview's Guardian KPIs and the session monitor's filters read through indexes
(docs/17 §5, migration 0031).

Each test records the SQL the real code sends, then EXPLAINs it with sequential scans (and, for
the lists, sorts) switched off. On these small tables the planner would otherwise scan, so the
plan names an index only when its predicate matches the query's: a change to the query that
defeats the index fails here instead of slowing the demo down weeks later.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Connection, Engine, event, text
from sqlalchemy.orm import Session

from delphi.guardian.kpis import guardian_kpis
from delphi.guardian.views import SessionFilter, list_sessions

UNTIL = datetime(2026, 12, 8, tzinfo=UTC)
DECIDED_AT = "guardian_sessions_decided_at_idx"
PROBE_COVER = "probe_runs_session_cover_idx"
PROBE_COMPLETED = "delphi.probe_runs_completed_idx"  # 0030's, for PROBE_YIELD_DAILY's read

Sent = list[tuple[str, Any]]


@contextmanager
def _recorded(conn: Connection) -> Iterator[Sent]:
    sent: Sent = []

    def record(*args: Any) -> None:  # (conn, cursor, statement, parameters, context, many)
        sent.append((args[2], args[3]))

    event.listen(conn, "before_cursor_execute", record)
    try:
        yield sent
    finally:
        event.remove(conn, "before_cursor_execute", record)


def _plans(conn: Connection, sent: Sent, *, table: str, sort: bool = True) -> list[str]:
    conn.execute(text("SET LOCAL enable_seqscan = off"))
    if not sort:
        conn.execute(text("SET LOCAL enable_sort = off"))
    return [
        "\n".join(row[0] for row in conn.exec_driver_sql(f"EXPLAIN {statement}", parameters))
        for statement, parameters in sent
        if f"FROM delphi.{table}" in statement
    ]


def test_the_overview_kpis_read_the_decided_window_from_indexes(owner_engine: Engine) -> None:
    """All six reads find the window's sessions by `decided_at`; the two probe-run reads then
    reach the window's runs from the covering index, not by scanning every run.

    0030's partial index on ``completed_at`` also matches the yields read's ``status =
    'COMPLETED'``, but it doesn't bound the window: through it the read takes every completed run.
    On these empty tables the two cost the same, so the planner's pick is a tie. The test sets
    0030's index aside in its transaction, which it rolls back, to check the covering index
    matches."""
    with owner_engine.connect() as conn:
        tx = conn.begin()
        try:
            conn.execute(text(f"DROP INDEX {PROBE_COMPLETED}"))
            with _recorded(conn) as sent:
                guardian_kpis(Session(bind=conn), since=UNTIL - timedelta(days=1), until=UNTIL)
            plans = _plans(conn, sent, table="guardian_sessions") + _plans(
                conn, sent, table="probe_runs"
            )
        finally:
            tx.rollback()
    assert len(plans) == 6, plans
    for plan in plans:
        # The held-decisions read may also combine it with the decision index.
        assert DECIDED_AT in plan, plan
    probe_reads = [plan for plan in plans if "probe_runs" in plan]
    assert len(probe_reads) == 2, plans
    for plan in probe_reads:
        assert PROBE_COVER in plan, plan


@pytest.mark.parametrize(
    ("where", "index"),
    [
        (SessionFilter(decision="PROTECTIVE_HOLD"), "guardian_sessions_decision_started_idx"),
        (SessionFilter(status="AWAITING_CUSTOMER"), "guardian_sessions_open_started_idx"),
    ],
)
def test_a_filtered_session_list_walks_its_index_in_list_order(
    owner_engine: Engine, where: SessionFilter, index: str
) -> None:
    """A rare decision or an open status comes from its own index, already newest first."""
    with owner_engine.connect() as conn, conn.begin():
        with _recorded(conn) as sent:
            list_sessions(conn, limit=50, where=where)
        plans = _plans(conn, sent, table="guardian_sessions", sort=False)
    assert len(plans) == 1, plans
    assert index in plans[0], plans[0]
