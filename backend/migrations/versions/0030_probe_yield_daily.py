"""The daily probe yields (docs/12 §5, docs/17, #356).

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-08

`PROBE_YIELD_DAILY` stores one row per source and UTC day: the number of Guardian's completed
probe runs and their mean `info_yield_bits`. `PROBE_YIELD_DEGRADED` is computed from these rows
when it is read, so no alert is stored. The job reads the completed runs by `completed_at`,
hence the partial index.

`delphi.probe_runs` is a Guardian write table, so the index is built `CONCURRENTLY`, outside the
migration's transaction: a plain build would hold a SHARE lock on it, blocking the Guardian's
inserts and updates for the whole build. As in 0027, an INVALID index left by a failed concurrent
build is dropped first, then built afresh. The new table is created in the normal transaction.

0001's default privileges give both application roles DML on the table. Expand/contract
(docs/17 §1): this migration only adds a table and an index.
"""

from __future__ import annotations

from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None

INDEX = "delphi.probe_runs_completed_idx"


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE delphi.probe_yield_daily (
  source_key           text NOT NULL,
  day                  date NOT NULL,  -- the UTC calendar day the runs completed (ADR-0014)
  n                    integer NOT NULL CHECK (n > 0),
  mean_info_yield_bits double precision NOT NULL,
  PRIMARY KEY (source_key, day)
);
"""
    )
    # The job's read: the completed runs in its window.
    with op.get_context().autocommit_block():
        # A failed earlier attempt leaves an INVALID index behind: drop it, then build afresh.
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
        op.execute(
            "CREATE INDEX CONCURRENTLY probe_runs_completed_idx "
            "ON delphi.probe_runs (completed_at) WHERE status = 'COMPLETED'"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
    op.execute("DROP TABLE delphi.probe_yield_daily")
