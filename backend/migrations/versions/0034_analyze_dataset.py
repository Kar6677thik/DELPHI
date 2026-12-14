"""``delphi.analyze_dataset()``: fresh planner statistics after a dataset is written (#285).

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-11

A dataset write fills the `bank` tables in one transaction. Until autovacuum's analyze reaches
them, the planner plans the Guardian's queries on an empty-table estimate, and the first load
after a seed (or a demo reset) ran at p95 47 s at 20 sessions/s, against 0.3 s once analyzed
(NFR-02, #285). The dataset job runs as ``delphi_sim``, which owns no table, and PostgreSQL 16
lets only a table's owner analyze it, so this function runs ``ANALYZE`` as its owner (the
migrating role) on the `bank` and `delphi` tables. ``delphi_sim`` may only execute it.

Expand/contract (docs/17 §1): a new function only; nothing reads it until the job calls it.
"""

from __future__ import annotations

from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None

SIM_ROLE = "delphi_sim"


def upgrade() -> None:
    op.execute(
        """
CREATE FUNCTION delphi.analyze_dataset() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $fn$
DECLARE t record;
BEGIN
  FOR t IN
    SELECT schemaname, tablename FROM pg_catalog.pg_tables
    WHERE schemaname IN ('bank', 'delphi') ORDER BY schemaname, tablename
  LOOP
    EXECUTE format('ANALYZE %I.%I', t.schemaname, t.tablename);
  END LOOP;
END
$fn$
"""
    )
    op.execute("REVOKE ALL ON FUNCTION delphi.analyze_dataset() FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION delphi.analyze_dataset() TO {SIM_ROLE}")


def downgrade() -> None:
    op.execute("DROP FUNCTION delphi.analyze_dataset()")
