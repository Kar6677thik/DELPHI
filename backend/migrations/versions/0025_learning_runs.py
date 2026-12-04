"""Learning runs and their contributions (docs/12 §2, docs/17, #120).

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-04

`RUN_LEARNING` stores one row per run: its parent (ACTIVE) and CANDIDATE KB versions, and the
diff report. `learning_contributions` records which (subject, source) observations a run
counted, so a later run never counts them again (docs/12 §2: the job is idempotent); they go
with their run.

0001's default privileges give both application roles DML on the tables. Expand/contract
(docs/17 §1): this migration only adds tables and an index.
"""

from __future__ import annotations

from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE delphi.learning_runs (
  id                      uuid PRIMARY KEY,
  job_id                  uuid REFERENCES delphi.jobs (id),
  parent_kb_version_id    integer NOT NULL REFERENCES delphi.kb_versions (id),
  candidate_kb_version_id integer REFERENCES delphi.kb_versions (id),
  report                  jsonb NOT NULL,
  created_at              timestamptz NOT NULL
);
CREATE INDEX learning_runs_created_idx ON delphi.learning_runs (created_at DESC, id DESC);
CREATE TABLE delphi.learning_contributions (
  subject_type    text NOT NULL CHECK (subject_type IN ('GUARDIAN_SESSION', 'CASE')),
  subject_id      uuid NOT NULL,
  source_key      text NOT NULL,
  learning_run_id uuid NOT NULL REFERENCES delphi.learning_runs (id) ON DELETE CASCADE,
  PRIMARY KEY (subject_type, subject_id, source_key)
);
"""
    )


def downgrade() -> None:
    op.execute("DROP TABLE delphi.learning_contributions")
    op.execute("DROP TABLE delphi.learning_runs")
