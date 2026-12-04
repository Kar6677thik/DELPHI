"""Learning runs and their contributions (docs/12 §2, docs/17, #120).

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-04

`RUN_LEARNING` stores one row per run: its parent (ACTIVE), its base (what it learned on top of)
and CANDIDATE KB versions, and the diff report. `learning_contributions` records which
(subject, source) observations a run learned from, so no later run reads that subject again
(docs/12 §2: the job is idempotent); `learning_skips` the subjects it read but could not learn
from under that ACTIVE. Both go with their run.

0001's default privileges give both application roles DML on the tables. Expand/contract
(docs/17 §1): this migration only adds tables and indexes.
"""

from __future__ import annotations

from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE delphi.learning_runs (
  id                      uuid PRIMARY KEY,
  -- one run per job: a retried job returns the run it already stored
  job_id                  uuid UNIQUE REFERENCES delphi.jobs (id) ON DELETE SET NULL,
  parent_kb_version_id    integer NOT NULL REFERENCES delphi.kb_versions (id),
  -- what the run learned on top of: ACTIVE, or the newest pending learning candidate
  base_kb_version_id      integer NOT NULL REFERENCES delphi.kb_versions (id),
  candidate_kb_version_id integer REFERENCES delphi.kb_versions (id),
  report                  jsonb NOT NULL,
  created_at              timestamptz NOT NULL
);
CREATE TABLE delphi.learning_contributions (
  subject_type    text NOT NULL CHECK (subject_type IN ('GUARDIAN_SESSION', 'CASE')),
  subject_id      uuid NOT NULL,
  source_key      text NOT NULL,
  learning_run_id uuid NOT NULL REFERENCES delphi.learning_runs (id) ON DELETE CASCADE,
  PRIMARY KEY (subject_type, subject_id, source_key)
);
-- the cascade from a deleted run (the demo reset) finds its rows by this index
CREATE INDEX learning_contributions_run_idx
  ON delphi.learning_contributions (learning_run_id);
-- a subject a run read but could not learn from under this ACTIVE: not read again until it changes
CREATE TABLE delphi.learning_skips (
  subject_type         text NOT NULL CHECK (subject_type IN ('GUARDIAN_SESSION', 'CASE')),
  subject_id           uuid NOT NULL,
  active_kb_version_id integer NOT NULL REFERENCES delphi.kb_versions (id),
  learning_run_id      uuid NOT NULL REFERENCES delphi.learning_runs (id) ON DELETE CASCADE,
  PRIMARY KEY (subject_type, subject_id, active_kb_version_id)
);
CREATE INDEX learning_skips_run_idx ON delphi.learning_skips (learning_run_id);
"""
    )


def downgrade() -> None:
    op.execute("DROP TABLE delphi.learning_skips")
    op.execute("DROP TABLE delphi.learning_contributions")
    op.execute("DROP TABLE delphi.learning_runs")
