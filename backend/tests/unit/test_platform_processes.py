"""Pure work fanned out over worker processes (docs/22 §1, #302): the result does not depend
on the number of workers."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from delphi.platform import processes
from delphi.platform.processes import map_chunks


def _scaled(factor: int, chunk: Sequence[int]) -> list[int]:
    return [factor * x for x in chunk]


@pytest.mark.parametrize("workers", [1, 2, 3])
@pytest.mark.parametrize("n", [0, 1, 7, 100])
def test_the_result_is_in_the_items_order_for_any_number_of_workers(workers: int, n: int) -> None:
    items = list(range(n))
    assert map_chunks(_scaled, 3, items, workers=workers) == [3 * x for x in items]


def test_one_worker_is_a_plain_call(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_pool(*args: object, **kwargs: object) -> None:
        raise AssertionError("one worker must not start a pool")

    monkeypatch.setattr(processes, "ProcessPoolExecutor", no_pool)
    assert map_chunks(_scaled, 2, [1, 2, 3], workers=1) == [2, 4, 6]
