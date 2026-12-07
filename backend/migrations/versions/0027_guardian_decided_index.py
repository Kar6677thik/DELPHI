"""An index for the learning run's keyset read of decided sessions.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-07

`delphi.guardian.views.learnable_sessions` (docs/12 §2, #120) reads decided sessions oldest first
after a keyset `(decided_at, id)`, a batch at a time. Without an index on that order each batch
sorted every qualifying session, and a long backlog could reach the run's statement timeout
(#353). This partial index serves `status = 'DECIDED' ORDER BY decided_at, id`. The cases read
already has `cases_opened_at_idx (opened_at, id)`. Expand/contract (docs/17 §1): it only adds an
index, built `CONCURRENTLY` so the build does not block the Guardian's writes.
"""

from __future__ import annotations

from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS guardian_sessions_decided_idx "
            "ON delphi.guardian_sessions (decided_at, id) WHERE status = 'DECIDED'"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS delphi.guardian_sessions_decided_idx")
