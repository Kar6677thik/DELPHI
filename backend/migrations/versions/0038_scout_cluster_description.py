"""The suggested name and description of a Scout cluster (docs/11 §2, docs/15 §1, #530).

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-18

A Scout run queues `LLM_TYPOLOGY_DESCRIPTION` for each candidate cluster. The job writes the
suggested name and description here, by the model or by the template (docs/15 §2), and says
which in `description_source`. They are NULL until the job has run, and stay NULL when it ends
without text: the Scout screen then shows the run's template name.

Expand/contract (docs/17 §1): three nullable columns. The CHECK is added `NOT VALID`, in its own
statement, as 0036 does, so adding it does not scan `scout_clusters` under the table's exclusive
lock. Every existing row is NULL in all three, so nothing is skipped and no later VALIDATE is
needed.
"""

from __future__ import annotations

from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE delphi.scout_clusters ADD COLUMN described_name text,"
        " ADD COLUMN description text, ADD COLUMN description_source text"
    )
    op.execute(
        "ALTER TABLE delphi.scout_clusters ADD CONSTRAINT scout_clusters_description_whole"
        " CHECK ((described_name IS NULL AND description IS NULL AND description_source IS NULL)"
        " OR (described_name IS NOT NULL AND description IS NOT NULL"
        " AND description_source IN ('LLM', 'TEMPLATE'))) NOT VALID"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE delphi.scout_clusters DROP COLUMN described_name,"
        " DROP COLUMN description, DROP COLUMN description_source"
    )
