"""Evaluation runs (docs/22 §1 step 8, docs/17, #125).

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-29

`RUN_EVALUATION` generates a profile's dataset in memory and replays it through the policies
(docs/22 §1). It stores one row per run: the profile and the dataset's seed, the policies, the
replay's seed, every policy's metrics with their CIs, and the markdown report (docs/22 §6). It
does not touch the bank, and a run is not demo data, so the demo reset keeps it.

0001's default privileges give both application roles DML on the table. Expand/contract
(docs/17 §1): this migration only adds a table and an index.
"""

from __future__ import annotations

from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE delphi.evaluations (
  id          uuid PRIMARY KEY,
  job_id      uuid NOT NULL UNIQUE REFERENCES delphi.jobs (id),
  profile     text NOT NULL CHECK (profile IN ('test', 'eval')),
  dataset_seed bigint NOT NULL CHECK (dataset_seed >= 0),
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
