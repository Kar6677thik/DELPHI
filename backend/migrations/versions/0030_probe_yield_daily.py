"""The daily probe yields (docs/12 §5, docs/17, #356).

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-08

`PROBE_YIELD_DAILY` stores one row per source and UTC day: the number of Guardian's completed
probe runs and their mean `info_yield_bits`. `PROBE_YIELD_DEGRADED` is computed from these rows
when it is read, so no alert is stored. The job reads the completed runs by `completed_at`,
hence the partial index.

0001's default privileges give both application roles DML on the table. Expand/contract
(docs/17 §1): this migration only adds a table and an index.
"""

from __future__ import annotations

from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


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
-- the job's read: the completed runs in its window
CREATE INDEX probe_runs_completed_idx ON delphi.probe_runs (completed_at)
  WHERE status = 'COMPLETED';
"""
    )


def downgrade() -> None:
    op.execute("DROP INDEX delphi.probe_runs_completed_idx")
    op.execute("DROP TABLE delphi.probe_yield_daily")
