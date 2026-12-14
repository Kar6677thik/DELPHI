"""The planner's exploration set E on each active probe run (docs/06 §10, docs/12 §3, #319).

Revision ID: 0036
Revises: 0035
Create Date: 2026-11-29

Off-policy evaluation needs the set E the planner drew an active probe from. Until now it was
rebuilt from the stored candidates, whose nets are rounded to paise, so it could differ from the
planner's own (a net of −0.4 paise rounds into it; 100.6 against 99.5 rounds to a tie that
changes a*). `probe_runs.exploration_set` stores E as a sorted JSON array of source keys, set
whenever the run has a propensity. It holds the run's own probe, which E always contains.

Expand/contract (docs/17 §1): one nullable column. Runs before this one keep NULL, and OPE
rebuilds E for them as before (#210).

The CHECK is added `NOT VALID`, in its own statement after the column (as 0022 does), so adding
it does not scan `probe_runs` under the table's exclusive lock while Guardian waits (#333
review). It still checks every new and updated row, and every existing row is NULL, so nothing
is skipped and no later VALIDATE is needed.
"""

from __future__ import annotations

from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE delphi.probe_runs ADD COLUMN exploration_set jsonb")
    op.execute(
        "ALTER TABLE delphi.probe_runs ADD CONSTRAINT probe_runs_exploration_set_logged"
        " CHECK (exploration_set IS NULL OR ("
        "mode = 'ACTIVE' AND propensity IS NOT NULL"
        " AND jsonb_typeof(exploration_set) = 'array' AND exploration_set ? probe_key)) NOT VALID"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE delphi.probe_runs DROP COLUMN exploration_set")
