"""Where the Guardian's start, plan and passive claim and apply run (ADR-0016, #285): on threads
of the api process by default, or in a pool of worker processes, each with its own service."""

from __future__ import annotations

import asyncio
import os
import time
from concurrent.futures.process import BrokenProcessPool
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from delphi.guardian.service import GuardianService, PassiveClaim
from delphi.guardian.steps import PoolSteps, ThreadSteps, install_service
from delphi.guardian.store import GuardianSessionRecord, Runner, SessionMode, SessionStatus
from delphi.kb.loader import load_and_validate
from delphi.platform.clock import SystemClock
from delphi.platform.health import CheckStatus
from delphi.probes.api import PassiveRequest, PassiveResult, PassiveStatus, passive_executor
from delphi.probes.registry import CLASSIFIER_NAMES

KB_DIR = Path(__file__).resolve().parents[3] / "kb"


class _Service:
    """Stands in for ``GuardianService``: it answers with the process it ran in."""

    def start(self, payment_id: UUID, *, mode: SessionMode, runner: Runner) -> Any:
        return (os.getpid(), payment_id, mode, runner)

    def plan(self, session_id: UUID) -> Any:
        return (os.getpid(), session_id)

    def claim_passive(self, session_id: UUID) -> Any:
        return (os.getpid(), "claim", session_id)

    def apply_passive(self, session_id: UUID, version: int, results: tuple[Any, ...]) -> Any:
        return (os.getpid(), "apply", session_id, version, results)


def _install_fake() -> None:
    install_service(_Service)


class _DyingService(_Service):
    def plan(self, session_id: UUID) -> Any:
        os._exit(1)  # the worker process dies mid-step


def _install_dying() -> None:
    install_service(_DyingService)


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


def test_pool_steps_run_the_passive_claim_and_apply_in_a_worker_process() -> None:
    """ADR-0016: the claim and the apply cross the boundary; the results go in as data."""
    steps = PoolSteps(1, _install_fake)
    session = uuid4()
    results = (PassiveResult("BENEFICIARY_INTEL", PassiveStatus.OK, outcome="CLEAN"),)

    async def both() -> tuple[Any, Any]:
        return (
            await steps.claim_passive(session),
            await steps.apply_passive(session, 3, results),
        )

    try:
        claimed, applied = asyncio.run(both())
    finally:
        steps.shutdown()
    assert claimed[0] != os.getpid()
    assert claimed[1:] == ("claim", session)
    assert applied == (claimed[0], "apply", session, 3, results)


def _record(version: int) -> GuardianSessionRecord:
    return GuardianSessionRecord(
        id=uuid4(),
        payment_id=uuid4(),
        status=SessionStatus.PASSIVE_PROBING,
        decision=None,
        terminal_reason=None,
        kb_version_id=1,
        posterior=None,
        unexplained=False,
        mode=SessionMode.LIVE,
        runner=Runner.API,
        rng_seed=0,
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        decided_at=None,
        case_id=None,
        version=version,
    )


class _Passive:
    """Records what the service sends to its passive steps."""

    def __init__(self, claim: PassiveClaim) -> None:
        self.claim = claim
        self.applied: list[tuple[UUID, int, tuple[PassiveResult, ...]]] = []

    async def claim_passive(self, session_id: UUID) -> PassiveClaim:
        return self.claim

    async def apply_passive(
        self, session_id: UUID, probing_version: int, results: tuple[PassiveResult, ...]
    ) -> GuardianSessionRecord:
        self.applied.append((session_id, probing_version, results))
        return self.claim.probing


def test_the_passive_phase_claims_and_applies_through_the_given_steps() -> None:
    """The service runs the probes itself; the claim and the apply go to ``steps``, and the
    claim's KB is resolved by version id."""
    executor = passive_executor(1)
    service = GuardianService(
        None,  # type: ignore[arg-type]  # the steps do every database read
        SystemClock(),
        None,  # type: ignore[arg-type]
        {},
        executor,
        otp_key=b"k" * 32,
    )
    service._kbs[1] = load_and_validate(KB_DIR, CLASSIFIER_NAMES)
    probing = _record(version=7)
    request = PassiveRequest(probing.payment_id, uuid4(), uuid4(), None, probing.started_at)
    steps = _Passive(PassiveClaim(probing, (), request, kb_version_id=1))
    try:
        after = asyncio.run(service.passive(probing.id, steps))
    finally:
        executor.shutdown()
    assert after is probing
    assert steps.applied == [(probing.id, 7, ())]


def test_a_dead_worker_breaks_the_step_and_the_pool_is_replaced_once() -> None:
    """ADR-0016 point 4: the step raises ``BrokenProcessPool`` for its caller to re-drive, and
    the next step runs on a new pool."""
    steps = PoolSteps(1, _install_dying)
    payment = uuid4()

    async def scenario() -> Any:
        with pytest.raises(BrokenProcessPool):
            await steps.plan(uuid4())
        return await steps.start(payment, mode=SessionMode.LIVE, runner=Runner.API)

    try:
        started = asyncio.run(scenario())
    finally:
        steps.shutdown()
    assert steps.rebuilds == 1
    assert started[1] == payment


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


def _install_once_ready(flag: str) -> None:
    """An initializer that fails until ``flag`` exists: a database still down at start-up."""
    if not os.path.exists(flag):
        raise RuntimeError("the database is not up yet")
    _install_fake()


class _Clock:
    """A monotonic clock the test moves: retries are paced by time, never by sleeping."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _settle(steps: PoolSteps) -> None:
    warming = steps._warming
    if warming is not None:
        warming.join(120)


def test_a_pool_is_ready_once_a_worker_has_run_a_step() -> None:
    """#285: /ready reports the pool not started until a worker has built its service."""
    steps = PoolSteps(1, _install_fake)
    try:
        steps.start_warming(60)
        _settle(steps)
        assert steps.readiness(60).status is CheckStatus.OK
    finally:
        steps.shutdown()


def test_every_worker_starts_and_answers_before_the_pool_is_ready() -> None:
    """#285: warming starts every worker at once, not one under each new payment, and /ready
    is OK only once each worker has answered a step (a worker still starting sends its step
    to another, and the next attempt reaches it)."""
    clock = _Clock()
    steps = PoolSteps(3, _install_fake, warm_retry_s=5, monotonic=clock)
    try:
        steps.start_warming(60)
        _settle(steps)
        assert len(steps._pool._processes) == 3  # all started by the one warm-up
        for _ in range(10):
            if steps.readiness(60).status is CheckStatus.OK:
                break
            clock.now += 5
            _settle(steps)
        assert steps.readiness(60).status is CheckStatus.OK
        assert steps.rebuilds == 0
    finally:
        steps.shutdown()


def test_a_pool_whose_workers_cannot_start_is_not_ready_until_they_can(tmp_path: Path) -> None:
    """A worker that cannot build its service breaks the pool: /ready says so, the pool is
    replaced, and the next /ready tries again, so the api becomes ready once it can."""
    flag = tmp_path / "database-up"
    clock = _Clock()
    steps = PoolSteps(1, partial(_install_once_ready, str(flag)), warm_retry_s=5, monotonic=clock)
    try:
        steps.start_warming(60)
        _settle(steps)
        assert steps.rebuilds == 1  # the broken pool was replaced
        flag.touch()  # the database is back
        clock.now += 5  # the retry interval has passed
        failed = steps.readiness(60)  # reports the failure, and starts another attempt
        assert failed.status is CheckStatus.FAILED
        assert failed.detail == "Guardian step pool not started (BrokenProcessPool)"
        _settle(steps)
        assert steps.readiness(60).status is CheckStatus.OK
    finally:
        steps.shutdown()


def test_a_pool_worker_without_a_service_is_not_ready() -> None:
    steps = PoolSteps(1, partial(print, end=""))  # an initializer that installs nothing
    try:
        steps.start_warming(60)
        _settle(steps)
        assert steps.readiness(60).detail == "Guardian step pool not started (RuntimeError)"
    finally:
        steps.shutdown()


def _install_when(flag: str) -> None:
    """An initializer that stalls until ``flag`` exists (a database that does not answer),
    then installs; bounded so a broken test cannot hang the suite."""
    import time

    deadline = time.monotonic() + 120
    while not os.path.exists(flag) and time.monotonic() < deadline:
        time.sleep(0.05)
    _install_fake()


def test_a_warm_up_that_times_out_is_waited_on_again_not_queued_again(tmp_path: Path) -> None:
    """#431 review: a timed-out warm-up stays queued on the stalled worker; the next attempt
    waits on that same step instead of queuing another, and the pool becomes ready once the
    initializer can finish. The stall is a gate the test opens, not a race with a sleep."""
    gate = tmp_path / "database-answers"
    clock = _Clock()
    steps = PoolSteps(1, partial(_install_when, str(gate)), warm_retry_s=5, monotonic=clock)
    try:
        steps.start_warming(0.5)
        _settle(steps)
        first = steps._warm_future
        assert first is not None and not first.done()
        clock.now += 5
        timed_out = steps.readiness(0.5)  # reports the timeout and tries again
        assert timed_out.detail == "Guardian step pool not started (TimeoutError)"
        _settle(steps)
        assert steps._warm_future is first  # the gate is still closed: the same step
        gate.touch()
        clock.now += 5
        steps.readiness(60)
        _settle(steps)
        assert steps._warm_future is first
        assert steps.readiness(60).status is CheckStatus.OK
    finally:
        steps.shutdown()


def test_a_replaced_pool_is_not_ready_until_its_own_worker_has_run_a_step() -> None:
    """#431 review: readiness belongs to the pool that earned it. A step that breaks the pool
    replaces it, and /ready reports the new pool not started until one of its workers runs."""
    steps = PoolSteps(1, _install_dying)
    try:
        steps.start_warming(60)
        _settle(steps)
        assert steps.readiness(60).status is CheckStatus.OK
        with pytest.raises(BrokenProcessPool):
            asyncio.run(steps.plan(uuid4()))  # the worker dies; the pool is replaced
        assert steps.rebuilds == 1
        replaced = steps.readiness(60)  # reports it, and warms the new pool
        assert replaced.detail == "Guardian step pool not started (BrokenProcessPool)"
        _settle(steps)
        assert steps.readiness(60).status is CheckStatus.OK
    finally:
        steps.shutdown()


def test_ready_answers_while_a_warm_up_is_being_submitted() -> None:
    """#431 review: submitting the warm-up starts a worker process. /ready reads the pool's
    state under the same lock, so the submission must not hold it."""
    import threading
    import time

    steps = PoolSteps(1, _install_fake)
    released = threading.Event()
    submitting = threading.Event()
    real_submit = steps._pool.submit

    def slow_submit(fn: Any, /, *args: Any) -> Any:
        submitting.set()
        released.wait(60)  # a process launch that takes a while
        return real_submit(fn, *args)

    steps._pool.submit = slow_submit  # type: ignore[method-assign]
    try:
        steps.start_warming(60)
        assert submitting.wait(60)
        began = time.monotonic()
        assert steps.readiness(60).status is CheckStatus.FAILED
        assert time.monotonic() - began < 5  # answered without waiting for the launch
        released.set()
        _settle(steps)
        assert steps.readiness(60).status is CheckStatus.OK
    finally:
        released.set()
        steps.shutdown()


def test_a_warm_up_that_finishes_after_its_wait_counts(tmp_path: Path) -> None:
    """#431 review: a warm-up whose wait timed out but which then succeeded on the current pool
    makes it ready; no second step is submitted for it."""
    gate = tmp_path / "database-answers"
    steps = PoolSteps(1, partial(_install_when, str(gate)))
    try:
        steps.start_warming(0.5)
        _settle(steps)
        first = steps._warm_future
        assert first is not None and not first.done()
        gate.touch()
        assert first.result(120) is True  # it finished after the wait gave up
        steps.start_warming(60)
        _settle(steps)
        assert steps._warm_future is first
        assert steps.readiness(60).status is CheckStatus.OK
    finally:
        steps.shutdown()


def test_a_worker_stalled_in_its_initializer_never_holds_shutdown(tmp_path: Path) -> None:
    """#431 review: shutdown waits ``shutdown_timeout_s`` for the workers, then terminates one
    still stuck in its initializer (a database that does not answer), instead of waiting for
    it. The gate never opens: without the bound, shutdown waits out the initializer's 120 s."""
    steps = PoolSteps(
        1, partial(_install_when, str(tmp_path / "never-answers")), shutdown_timeout_s=0.5
    )
    steps.start_warming(0.5)
    _settle(steps)  # the warm-up timed out: the worker is still in its initializer
    [worker] = list(steps._pool._processes.values())
    assert worker.is_alive()
    began = time.monotonic()
    steps.shutdown()
    assert time.monotonic() - began < 30
    assert not worker.is_alive()


def test_polling_ready_never_retries_a_failed_start_faster_than_the_interval() -> None:
    """#431 security review: /ready is public and not rate limited. A pool whose workers fail
    fast makes one attempt however often it is polled within ``warm_retry_s``, and another once
    the interval has passed. The clock is the test's, so no sleeps."""
    clock = _Clock()
    steps = PoolSteps(1, partial(print, end=""), warm_retry_s=5, monotonic=clock)
    try:
        steps.start_warming(60)  # the startup's attempt; the worker installs nothing
        _settle(steps)
        first = steps._warming
        for _ in range(20):
            clock.now += 0.2  # polled every 200 ms, up to 4 s after the failure
            assert steps.readiness(60).status is CheckStatus.FAILED
            assert steps._warming is first  # no second attempt
        clock.now += 1  # 5 s after the failure
        steps.readiness(60)
        assert steps._warming is not first  # the second attempt
        _settle(steps)
    finally:
        steps.shutdown()


def test_shutdown_during_a_warm_up_submit_still_terminates_the_late_worker(
    tmp_path: Path,
) -> None:
    """#435 review: the warm-up submits outside the lock, and submitting starts the worker.
    A shutdown that overlaps it waits for the submit before reading the workers, so the late
    worker, stalled in its initializer, is terminated too, not left running."""
    import threading

    steps = PoolSteps(
        1, partial(_install_when, str(tmp_path / "never-answers")), shutdown_timeout_s=2
    )
    pool = steps._pool
    real_submit = pool.submit
    submitting, released = threading.Event(), threading.Event()
    late: list[Any] = []

    def slow_submit(fn: Any, /, *args: Any) -> Any:
        submitting.set()
        released.wait(60)  # a process launch that takes a while
        future = real_submit(fn, *args)
        late.extend((pool._processes or {}).values())
        return future

    pool.submit = slow_submit  # type: ignore[method-assign]
    steps.start_warming(60)
    assert submitting.wait(60)
    stopping = threading.Thread(target=steps.shutdown)
    began = time.monotonic()
    stopping.start()
    deadline = time.monotonic() + 60
    while not steps._closing and time.monotonic() < deadline:  # shutdown has begun
        time.sleep(0.01)
    released.set()  # the submit finishes and starts its worker, after shutdown began
    stopping.join(60)
    assert not stopping.is_alive()
    # One deadline for the submit and the workers, plus the wait for a terminated one to exit.
    assert time.monotonic() - began < 2 * 2 + 5
    assert late and not any(w.is_alive() for w in late)
    _settle(steps)
