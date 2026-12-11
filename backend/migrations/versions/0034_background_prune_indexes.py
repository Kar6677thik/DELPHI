"""Indexes for BACKGROUND_PRUNE, the background sessions' retention (docs/14 §8, docs/17 §6, #379).

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-11

The live demo adds a background Guardian session every 20 s on average, about 4,300 a day, and
`delphi.sim.prune` deletes the detail of those decided more than 90 days ago, hourly, in batches:

- `guardian_sessions_background_prune_idx` finds them oldest decision first. Its predicate is
  the prune's (an `AUTOPLAY` session on the worker's runner with no case), so the index holds
  only the sessions the prune may take, and none of the demo stories' cased ones it keeps.
- `shadow_evaluations_session_idx` finds each pruned session's shadow evaluations. The table had
  only `(kb_version_id, at)`, so each batch's delete would have scanned it whole.

Expand/contract (docs/17 §1): this migration only adds indexes, each built `CONCURRENTLY` so the
Guardian's writes are not blocked. As in 0031, an INVALID index left by a failed concurrent
build is dropped first, then built afresh.
"""

from __future__ import annotations

from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None

INDEXES = {
    "delphi.guardian_sessions_background_prune_idx": (
        "ON delphi.guardian_sessions (decided_at)"
        " WHERE mode = 'AUTOPLAY' AND runner = 'WORKER' AND case_id IS NULL"
        " AND decided_at IS NOT NULL"
    ),
    "delphi.shadow_evaluations_session_idx": (
        "ON delphi.shadow_evaluations (subject_id) WHERE subject_type = 'GUARDIAN_SESSION'"
    ),
}


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, definition in INDEXES.items():
            # A failed earlier attempt leaves an INVALID index behind: drop it, then build afresh.
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
            op.execute(f"CREATE INDEX CONCURRENTLY {name.split('.')[1]} {definition}")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name in reversed(INDEXES):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
