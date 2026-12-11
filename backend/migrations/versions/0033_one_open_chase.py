"""A complaint has at most one OPEN chase, in the database too (docs/10 §1, docs/17, #449).

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-11

#442 keeps the rule in the api: a start takes the complaint's lock and looks for an OPEN chase.
An api pod from before #442 does neither, and one can still serve the database during a rolling
update (docs/23) or after a rollback, so two OPEN chases could be committed for one complaint.
Databases from before #442 may already hold some.

First, each complaint with more than one OPEN chase keeps its oldest and the others are closed,
the way the system closes a chase (``delphi.chase.tickets.close_duplicate_open_operations``:
status CLOSED, its metrics, an audit entry and a CHASE_UPDATED event). Then the partial unique
``chase_operations_one_open_idx`` holds the rule for every pod; the api answers its violation
with the same 409 as its own check.

Expand/contract (docs/17 §1): the index is built ``CONCURRENTLY``, so starts and closes are not
blocked. An old pod that commits a second OPEN chase between the two steps fails the build: as in
0031, the INVALID index left behind is dropped first, so the migrate Job's retry closes the new
duplicate and builds afresh. The dedup is not undone by a downgrade: a closed chase stays closed.
"""

from __future__ import annotations

from alembic import op
from sqlalchemy.orm import Session

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

INDEX = "delphi.chase_operations_one_open_idx"


def upgrade() -> None:
    # Imported here, not when alembic reads the revisions: only this step runs domain code.
    from delphi.chase.tickets import close_duplicate_open_operations  # noqa: PLC0415
    from delphi.platform.clock import SystemClock  # noqa: PLC0415

    # Plain SQL on columns 0033 knows, so a fresh database (no chases) never runs the domain
    # code, whose table definition grows with later migrations; only a database that holds
    # duplicates today closes them through it.
    duplicates = op.get_bind().exec_driver_sql(
        "SELECT 1 FROM delphi.chase_operations WHERE status = 'OPEN'"
        " AND complaint_id IS NOT NULL GROUP BY complaint_id HAVING count(*) > 1 LIMIT 1"
    )
    if duplicates.first() is not None:
        with Session(bind=op.get_bind()) as session:
            close_duplicate_open_operations(session, SystemClock())
    with op.get_context().autocommit_block():  # commits the closes first
        # A failed earlier attempt leaves an INVALID index behind: drop it, then build afresh.
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
        op.execute(
            f"CREATE UNIQUE INDEX CONCURRENTLY {INDEX.split('.')[1]}"
            " ON delphi.chase_operations (complaint_id) WHERE status = 'OPEN'"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
