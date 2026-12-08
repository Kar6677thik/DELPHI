"""Where the Guardian's start and plan run (ADR-0016, #285): on threads of the api process by
default, or in a pool of worker processes, each with its own service."""

from __future__ import annotations

import asyncio
import os
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import pytest

from delphi.guardian.steps import PoolSteps, ThreadSteps, install_service
from delphi.guardian.store import Runner, SessionMode


class _Service:
    """Stands in for ``GuardianService``: it answers with the process it ran in."""

    def start(self, payment_id: UUID, *, mode: SessionMode, runner: Runner) -> Any:
        return (os.getpid(), payment_id, mode, runner)

    def plan(self, session_id: UUID) -> Any:
        return (os.getpid(), session_id)


def _install_fake() -> None:
    install_service(_Service)


def test_thread_steps_run_the_service_in_this_process() -> None:
    steps = ThreadSteps(_Service())  # type: ignore[arg-type]
    payment, session = uuid4(), uuid4()

    async def both() -> tuple[Any, Any]:
        return (
            await steps.start(payment, mode=SessionMode.LIVE, runner=Runner.API),
            await steps.plan(session),
        )

    started, planned = asyncio.run(both())
    assert started == (os.getpid(), payment, SessionMode.LIVE, Runner.API)
    assert planned == (os.getpid(), session)


def test_pool_steps_run_the_service_in_a_worker_process() -> None:
    steps = PoolSteps(1, _install_fake)
    payment, session = uuid4(), uuid4()

    async def both() -> tuple[Any, Any]:
        return (
            await steps.start(payment, mode=SessionMode.LIVE, runner=Runner.API),
            await steps.plan(session),
        )

    try:
        started, planned = asyncio.run(both())
    finally:
        steps.shutdown()
    worker = started[0]
    assert worker != os.getpid()
    assert started[1:] == (payment, SessionMode.LIVE, Runner.API)
    assert planned == (worker, session)  # the same worker kept its service


def test_a_pool_worker_without_a_service_says_so() -> None:
    steps = PoolSteps(1, partial(print, end=""))  # an initializer that installs nothing
    try:
        with pytest.raises(RuntimeError, match="install_service never ran"):
            asyncio.run(steps.plan(uuid4()))
    finally:
        steps.shutdown()


def test_a_pool_needs_a_worker() -> None:
    with pytest.raises(ValueError, match="at least one worker"):
        PoolSteps(0, _install_fake)
