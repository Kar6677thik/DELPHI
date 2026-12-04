"""Shadow evaluations (docs/11 §5, docs/17, #119).

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-04

A SHADOW KB version is evaluated on the same observations as ACTIVE for every new Guardian
session and every case update (docs/11 §5). Each evaluation stores the shadow's posterior and
decision, the probe it would have chosen first, and whether its decision agrees with ACTIVE's.
Promotion needs at least `scout.shadow_min_sessions` of them (docs/11 §6).

0001's default privileges give both application roles DML on the table. Expand/contract
(docs/17 §1): this migration only adds a table and an index.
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
CREATE TABLE delphi.shadow_evaluations (
  id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kb_version_id      integer NOT NULL REFERENCES delphi.kb_versions (id),
  subject_type       text NOT NULL CHECK (subject_type IN ('GUARDIAN_SESSION', 'CASE')),
  -- no foreign key: a Guardian session or a case (polymorphic, docs/17 §1)
  subject_id         uuid NOT NULL,
  posterior          jsonb NOT NULL,
  decision           text NOT NULL,
  would_select_first text,
  agrees             boolean NOT NULL,
  at                 timestamptz NOT NULL
);
CREATE INDEX shadow_evaluations_version_idx ON delphi.shadow_evaluations (kb_version_id, at);
"""
    )


def downgrade() -> None:
    op.execute("DROP TABLE delphi.shadow_evaluations")
