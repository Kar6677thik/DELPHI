"""Chase taint flows, for the Chase screen's graph (docs/10 §7, docs/17, #115).

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-07

Each trace and re-trace of a chase operation rewrites the operation's flows: one row per payment
that carried taint onward (docs/10 §3), with the hop of each end, so ``ChaseView`` can draw the
graph without tracing again on a read. The reported payments themselves are not flows: the view
reads them from ``bank.payments``.

0001's default privileges give both application roles DML on the table. Expand/contract
(docs/17 §1): this migration only adds a table and its index.
"""

from __future__ import annotations

from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None

TABLE = """
CREATE TABLE delphi.chase_flows (
  operation_id    uuid NOT NULL REFERENCES delphi.chase_operations (id) ON DELETE CASCADE,
  seq             integer NOT NULL CHECK (seq >= 0),
  payment_id      uuid NOT NULL REFERENCES bank.payments (id),
  from_account_id uuid NOT NULL REFERENCES bank.accounts (id),
  -- None: cashed out, or the payee's credit is not visible yet (in_flight).
  to_account_id   uuid REFERENCES bank.accounts (id),
  from_hop        integer NOT NULL CHECK (from_hop >= 1),
  to_hop          integer CHECK (to_hop >= 1),
  at              timestamptz NOT NULL,
  taint_paise     bigint NOT NULL CHECK (taint_paise > 0),
  in_flight       boolean NOT NULL,
  PRIMARY KEY (operation_id, seq)
);
CREATE INDEX chase_flows_payment_idx ON delphi.chase_flows (payment_id);
"""


def upgrade() -> None:
    op.execute(TABLE)


def downgrade() -> None:
    op.execute("DROP TABLE delphi.chase_flows")
