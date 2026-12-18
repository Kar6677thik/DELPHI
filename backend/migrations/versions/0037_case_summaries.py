"""The case summary at the top of the DD pack (docs/15 §1, docs/09 §7, #530).

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-18

`LLM_CASE_SUMMARY` writes one paragraph per case about its current evidence records, by the
model or by the template (docs/15 §2). One row per case: `record_ids` are the records it
summarises, oldest first, so the DD pack shows it only while they are still the case's current
records. A newer set of records gets a new summary, which replaces the row. `source` says who
wrote the text (`LLM` or `TEMPLATE`), and `citations` are the record ids it cites.

The row goes with its case (ON DELETE CASCADE), as `case_entities` does, so the demo reset needs
no step of its own. 0001's default privileges give both application roles DML on the table.
Expand/contract (docs/17 §1): this migration only adds a table.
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
CREATE TABLE delphi.case_summaries (
  case_id     uuid PRIMARY KEY REFERENCES delphi.cases (id) ON DELETE CASCADE,
  record_ids  jsonb NOT NULL CHECK (jsonb_typeof(record_ids) = 'array'),
  summary     text NOT NULL,
  source      text NOT NULL CHECK (source IN ('LLM', 'TEMPLATE')),
  citations   jsonb NOT NULL CHECK (jsonb_typeof(citations) = 'array'),
  created_at  timestamptz NOT NULL,
  updated_at  timestamptz NOT NULL
)
"""
    )


def downgrade() -> None:
    op.execute("DROP TABLE delphi.case_summaries")
