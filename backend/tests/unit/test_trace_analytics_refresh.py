"""The trace-analytics refresh lock (docs/12 §6, #122): released exactly once, even by a refresh
that never starts, so a cancelled request can't leave every later miss with a 429."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any, cast

import pytest

from delphi.api.routers import learning


def test_a_refresh_cancelled_before_it_starts_releases_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[int] = []
    monkeypatch.setattr(learning, "_refresh", lambda *_: ran.append(1))
    state = learning._Analytics()
    gate = threading.Event()
    busy = learning._REFRESHER.submit(gate.wait)  # the refreshes' one thread is taken

    async def cancelled_while_queued() -> None:
        assert state.refreshing.acquire(blocking=False)  # as the route does
        request = asyncio.create_task(learning._run_refresh(cast(Any, None), state, 30))
        await asyncio.sleep(0)  # the refresh is submitted, queued behind ``busy``
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request

    try:
        asyncio.run(cancelled_while_queued())
    finally:
        gate.set()  # free the thread even if the check above failed
        busy.result(timeout=5)
    assert state.refreshing.acquire(blocking=False)  # released, though it never ran
    assert ran == []


def test_a_refresh_that_cannot_be_submitted_releases_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Closed:
        def submit(self, *_: Any) -> Any:
            raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(learning, "_REFRESHER", Closed())
    state = learning._Analytics()
    assert state.refreshing.acquire(blocking=False)
    with pytest.raises(RuntimeError):
        asyncio.run(learning._run_refresh(cast(Any, None), state, 30))
    assert state.refreshing.acquire(blocking=False)


def test_a_refresh_queued_whose_thread_could_not_start_leaves_a_newer_lock_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # CPython queues the work before it starts the executor's thread, so a submit that fails
    # can leave a refresh behind that a later submit's thread runs.
    queued: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []

    class ThreadWontStart:
        def submit(self, fn: Callable[..., Any], *args: Any) -> Any:
            queued.append((fn, args))
            raise RuntimeError("can't start new thread")

    ran: list[int] = []
    monkeypatch.setattr(learning, "_REFRESHER", ThreadWontStart())
    monkeypatch.setattr(learning, "_refresh", lambda *_: ran.append(1))
    state = learning._Analytics()
    assert state.refreshing.acquire(blocking=False)
    with pytest.raises(RuntimeError):
        asyncio.run(learning._run_refresh(cast(Any, None), state, 30))
    assert state.refreshing.acquire(blocking=False)  # released by the request; a newer refresh
    [(fn, args)] = queued
    with pytest.raises(learning._Abandoned):
        fn(*args)  # the left-behind refresh runs at last
    assert ran == []
    assert not state.refreshing.acquire(blocking=False)  # the newer refresh still holds it
