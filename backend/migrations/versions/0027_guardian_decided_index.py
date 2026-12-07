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

A concurrent build that fails part-way (a deadlock, a cancelled statement, a lost connection)
leaves the index in the catalog marked INVALID. A plain `IF NOT EXISTS` retry would then skip
the build, Alembic would record 0027 as applied, and the planner would never use the index:
#353 would come back silently. So the upgrade first drops any index of that name, concurrently,
and then builds it. Nothing valid can exist under that name before 0027 has run.
"""

from __future__ import annotations

from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        # A failed earlier attempt leaves an INVALID index behind: drop it, then build afresh.
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS delphi.guardian_sessions_decided_idx")
        op.execute(
            "CREATE INDEX CONCURRENTLY guardian_sessions_decided_idx "
            "ON delphi.guardian_sessions (decided_at, id) WHERE status = 'DECIDED'"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS delphi.guardian_sessions_decided_idx")
