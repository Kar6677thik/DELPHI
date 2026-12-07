"""Fan pure work out over worker processes (docs/22 §1, #302).

``map_chunks(fn, shared, items, workers=n)`` splits ``items`` into contiguous chunks, calls
``fn(shared, chunk)`` on each in a worker process, and joins the results in the items' order.
With one worker it is a plain call. ``fn`` must be a module-level function, and it must depend
only on ``shared`` and its chunk: then the result is the same for any number of workers.

``shared`` reaches each worker through the pool's initializer. With ``fork`` (Linux, macOS)
the workers inherit it without a copy. Before forking, the parent's objects are frozen
(``gc.freeze``): the workers' cyclic collector then never scans them, so it never writes to
their pages and the workers do not copy them. Where ``fork`` does not exist (Windows),
``spawn`` pickles ``shared`` to each worker instead: correct, but slower and larger.
"""

from __future__ import annotations

import gc
import math
import multiprocessing
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from typing import Any

# Each worker holds many chunks, so one slow chunk does not hold up the others for long.
CHUNKS_PER_WORKER = 4

# Set in each worker by ``_share``.
_SHARED: dict[str, Any] = {}


def start_method() -> str:
    """``fork`` where the platform has it, else ``spawn`` (Windows)."""
    return "fork" if "fork" in multiprocessing.get_all_start_methods() else "spawn"


def _share(fn: Callable[[Any, Sequence[Any]], list[Any]], shared: object) -> None:
    _SHARED.update(fn=fn, shared=shared)


def _call(chunk: Sequence[Any]) -> list[Any]:
    result: list[Any] = _SHARED["fn"](_SHARED["shared"], chunk)
    return result


def map_chunks[S, T, R](
    fn: Callable[[S, Sequence[T]], list[R]],
    shared: S,
    items: Sequence[T],
    *,
    workers: int,
) -> list[R]:
    """``fn(shared, items)``, computed in up to ``workers`` processes."""
    if workers <= 1 or len(items) < 2:  # noqa: PLR2004 (one item is one chunk)
        return fn(shared, items)
    size = math.ceil(len(items) / (workers * CHUNKS_PER_WORKER))
    chunks = [items[i : i + size] for i in range(0, len(items), size)]
    # Collect first, so garbage isn't frozen with the rest; freeze until the workers end.
    gc.collect()
    gc.freeze()
    try:
        with ProcessPoolExecutor(
            max_workers=workers,
            mp_context=multiprocessing.get_context(start_method()),
            initializer=_share,
            initargs=(fn, shared),
        ) as pool:
            out: list[R] = []
            for part in pool.map(_call, chunks):
                out.extend(part)
    finally:
        gc.unfreeze()
    return out
