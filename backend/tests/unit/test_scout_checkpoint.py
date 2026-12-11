"""Where the Scout auto-trigger starts counting new queue items (docs/11 §2 and §6, #119)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from delphi.scout.run import last_checkpoint

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
LOOKBACK = timedelta(days=30)
STARTED = NOW - timedelta(hours=2)


def test_before_any_run_it_counts_in_the_lookback() -> None:
    assert last_checkpoint(None, False, NOW, LOOKBACK) == NOW - LOOKBACK


def test_a_settled_run_is_the_checkpoint() -> None:
    assert last_checkpoint(STARTED, False, NOW, LOOKBACK) == STARTED


def test_a_run_that_saw_active_change_is_no_checkpoint() -> None:
    """It may have left a cluster to the next run, or missed items a rollback put back. They
    entered before it started, so counting from its start would never count them."""
    assert last_checkpoint(STARTED, True, NOW, LOOKBACK) == NOW - LOOKBACK
