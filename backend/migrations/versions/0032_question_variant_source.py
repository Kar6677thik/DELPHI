"""The question-bank variants record the revision of the question they were drafted from (docs/07
§9, docs/17, #376).

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-10

A variant is approved against the canonical English question (its text and option meanings) of
the ACTIVE KB it was drafted from. If a later ACTIVE KB rewords that question without changing
the probe or option keys, the approval no longer matches it, but the structural checks of a
batch still pass. ``source_sha256`` is the hash of that question as drafted from, and approve
batch refuses a variant whose question has changed since (422, naming it for withdrawal). A
variant drafted before this migration has none, so nothing is checked for it.

Expand/contract (docs/17 §1): this migration only adds a nullable column, without a default, so
it rewrites no row and holds its table lock only for the catalog change.
"""

from __future__ import annotations

from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE delphi.question_variants ADD COLUMN source_sha256 text")


def downgrade() -> None:
    op.execute("ALTER TABLE delphi.question_variants DROP COLUMN source_sha256")
