"""Evaluation runs (docs/22 §1 step 8, docs/17, #125).

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-29

`RUN_EVALUATION` replays the bank's dataset through the policies in memory (docs/22 §1) and
stores one row per run: the policies, the seed, every policy's metrics with their CIs, and the
markdown report (docs/22 §6). A run is not demo data, so the demo reset keeps it.

0001's default privileges give both application roles DML on the table. Expand/contract
(docs/17 §1): this migration only adds a table and an index.
"""

from __future__ import annotations

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE delphi.evaluations (
  id          uuid PRIMARY KEY,
  job_id      uuid NOT NULL UNIQUE,
  dataset_id  uuid NOT NULL,
  policies    jsonb NOT NULL,
  seed        bigint NOT NULL CHECK (seed >= 0),
  metrics     jsonb NOT NULL,
  report      text NOT NULL,
  created_at  timestamptz NOT NULL
);
CREATE INDEX evaluations_created_idx ON delphi.evaluations (created_at DESC, id DESC);
"""
    )


def downgrade() -> None:
    op.execute("DROP TABLE delphi.evaluations")
