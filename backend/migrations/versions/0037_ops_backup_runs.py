"""The backup job's record of its runs, for the Overview's backup-age alert (docs/17 §3,
docs/20 §4, docs/23 §8, #528).

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-18

`ops_backup_runs` holds one row per run of the backup CronJob: when it finished, the dump's file
name, its size and whether it succeeded. The job writes the row itself, as the schema owner,
after `pg_dump`; the api only reads the latest SUCCEEDED row. A new, empty table: nothing to
backfill, and creating it takes no lock on another table. One row a day: no index is needed.
"""

from __future__ import annotations

from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE delphi.ops_backup_runs (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  finished_at timestamptz NOT NULL DEFAULT now(),
  file_name   text,
  size_bytes  bigint CHECK (size_bytes >= 0),
  status      text NOT NULL CHECK (status IN ('SUCCEEDED', 'FAILED'))
);
"""
    )


def downgrade() -> None:
    op.execute("DROP TABLE delphi.ops_backup_runs")
