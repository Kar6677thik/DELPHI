"""Indexes for the Overview's Guardian KPIs and the session monitor's filters (docs/17 §5, #129).

Revision ID: 0031
Revises: 0029
Create Date: 2026-12-08

#129 measured the hot queries with EXPLAIN (ANALYZE, BUFFERS) on the `demo` bank. They all run in
well under 50 ms on a fresh `demo`, but the live demo adds a Guardian session every 20 s on
average (docs/14 §8), about 30,000 a week, and two hot reads grew with the table:

- `delphi.guardian.kpis.guardian_kpis` (`GET /metrics/summary`) filters the sessions decided in
  its window with `decided_at IS NOT NULL AND decided_at >= since AND decided_at < until`. No
  index matched that predicate (the partial ones are for `status = 'DECIDED'` or `unexplained`),
  so each of its six reads scanned every session. `guardian_sessions_decided_at_idx` serves it.
- Its two probe-run reads joined every probe run to the window's sessions.
  `probe_runs_session_cover_idx` carries the columns they read, so the join probes only the
  window's sessions, from the index alone.
- `delphi.guardian.views.list_sessions` (`GET /guardian/sessions`) with a `decision` or `status`
  filter walked `started_at` backwards past every session that did not match. A rare decision
  (PROTECTIVE_HOLD) or an open status (AWAITING_CUSTOMER) read the whole table.
  `guardian_sessions_decision_started_idx` and `guardian_sessions_open_started_idx` give those
  filters in list order. The open-status index leaves DECIDED out: nearly every session is
  DECIDED, so `started_at` already serves that filter, and the index stays small.

docs/17 §5 records the measurements. Expand/contract (docs/17 §1): this migration only adds
indexes, each built `CONCURRENTLY` so the Guardian's writes are not blocked. As in 0027, an
INVALID index left by a failed concurrent build is dropped first, then built afresh.

0031, not 0030: open PR #388 takes 0030. Whichever lands second repoints its `down_revision`.
"""

from __future__ import annotations

from alembic import op

revision = "0031"
down_revision = "0029"
branch_labels = None
depends_on = None

INDEXES = {
    "delphi.guardian_sessions_decided_at_idx": (
        "ON delphi.guardian_sessions (decided_at) WHERE decided_at IS NOT NULL"
    ),
    "delphi.guardian_sessions_decision_started_idx": (
        "ON delphi.guardian_sessions (decision, started_at, id) WHERE decision IS NOT NULL"
    ),
    "delphi.guardian_sessions_open_started_idx": (
        "ON delphi.guardian_sessions (status, started_at, id) WHERE status <> 'DECIDED'"
    ),
    "delphi.probe_runs_session_cover_idx": (
        "ON delphi.probe_runs (session_id) INCLUDE (mode, status, probe_key, info_yield_bits)"
    ),
}


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, definition in INDEXES.items():
            # A failed earlier attempt leaves an INVALID index behind: drop it, then build afresh.
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
            op.execute(f"CREATE INDEX CONCURRENTLY {name.split('.')[1]} {definition}")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name in reversed(INDEXES):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
