"""The demo reset's view of typology drafts (#352): it names their statuses without importing
the Scout, so they must stay the Scout's own."""

from __future__ import annotations

from delphi.scout.drafts import DraftStatus
from delphi.sim import reset


def test_the_reset_names_the_scouts_draft_statuses() -> None:
    assert DraftStatus.IN_SHADOW.value == reset._IN_SHADOW
    assert DraftStatus.BACKTESTED.value == reset._BACKTESTED


def test_the_reset_locks_kb_versions_before_typology_drafts() -> None:
    """Why it takes the lifecycle lock first: a draft's lifecycle change locks its row, then
    writes kb_versions, the reverse of this order (#352)."""
    order = reset.LOCKED_TABLES
    assert order.index("delphi.kb_versions") < order.index("delphi.typology_drafts")
