"""The learning-promotion guard (docs/12 §2, #366): worse by more than the limit, or not scored,
needs an override reason; exactly the limit does not."""

from __future__ import annotations

import pytest

from delphi.learning.promotion import Guard

LIMIT = 0.02  # DELPHI_LEARNING_PROMOTION_MAX_LOSS_INCREASE's default


@pytest.mark.parametrize(
    ("parent", "candidate", "needs_reason"),
    [
        (0.5, 0.48, False),  # better
        (0.5, 0.52, False),  # exactly the limit: 0.52 - 0.5 is 0.020000000000000018 in floats
        (0.3, 0.32, False),
        (0.5, 0.5201, True),  # over it
        (None, 0.4, True),  # not scored: no scoreable held-out subject
        (0.4, None, True),
        (None, None, True),
    ],
)
def test_the_guard(parent: float | None, candidate: float | None, needs_reason: bool) -> None:
    assert Guard(parent, candidate, LIMIT).needs_reason is needs_reason
