"""Orphaned background payments (docs/14 §8, #385): the worker's start-up submit goes on past a
payment another runner started, and reports only the ones it submitted."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest

from delphi.platform.errors import DelphiError
from delphi.sim import background
from delphi.sim.background import submit_orphans


def test_a_payment_another_runner_started_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [uuid4() for _ in range(3)]
    asked: dict[str, Any] = {}

    def orphans(engine: Any, *, batch: int, limit: int) -> Iterator[UUID]:
        asked.update(engine=engine, batch=batch, limit=limit)
        yield from ids

    monkeypatch.setattr(background, "_orphans", orphans)
    submitted: list[UUID] = []

    def submit(payment_id: UUID) -> UUID:
        submitted.append(payment_id)
        if payment_id == ids[1]:
            raise DelphiError("the payment already has a session")
        return uuid4()

    engine = object()
    assert submit_orphans(engine, submit, batch=2, limit=5) == [ids[0], ids[2]]  # type: ignore[arg-type]
    assert submitted == ids
    assert asked == {"engine": engine, "batch": 2, "limit": 5}


def test_an_unexpected_error_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A runner that is not started (or a database error) stops the start-up, as it would
    stop the worker anyway."""
    monkeypatch.setattr(background, "_orphans", lambda engine, **_: iter([uuid4()]))

    def submit(payment_id: UUID) -> UUID:
        raise RuntimeError("the worker's Guardian runner is not started")

    with pytest.raises(RuntimeError):
        submit_orphans(object(), submit, batch=1, limit=1)  # type: ignore[arg-type]
