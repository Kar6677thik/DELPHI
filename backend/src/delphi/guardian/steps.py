"""Where the Guardian's CPU-bound steps run (ADR-0016, #285).

One api process tops out at a few sessions a second, because every session's steps share its
one core. ADR-0016 moves the CPU-bound synchronous steps into a pool of worker processes. The
api keeps its event loop, the session tasks, the SSE streams, the ``AnswerBoard`` and the rate
limiter. Every step commits, so the database stays the hand-off between processes.

Two implementations of ``GuardianSteps``:
- ``ThreadSteps`` runs each step on a thread of the calling process, as before. It is the
  default (``DELPHI_GUARDIAN_POOL_WORKERS=0``), for tests and for the worker's AUTOPLAY runner.
- ``PoolSteps`` runs each step in a ``ProcessPoolExecutor``. Each pool worker builds its own
  ``GuardianService`` once, through the initializer the composition root gives it
  (``cli._init_guardian_step_worker``): its own settings, database engine, ACTIVE KB and sensing
  models. Nothing is shared in memory.

Only plain, picklable data crosses the process boundary. ``start`` takes the payment id, the
mode and the runner, and returns the ``GuardianSessionRecord``; so does ``complete_start``,
from the session id. ``plan`` takes the session id
and returns ``Decided`` or ``NextProbe``. The passive claim takes the session id and returns
the record or a ``PassiveClaim`` (the KB crosses by version id); the passive apply takes the
session id, the claim's version and the probe results, and returns the record. The passive
probes themselves run in the api, on its event loop and passive pool.

The pool starts its workers with ``spawn``: the api process runs threads (the event loop's
executor, the passive probes' pool), and ``fork`` could copy a lock one of them holds.

A broken pool is replaced once and the failed steps raise ``BrokenProcessPool``; the
``SessionRunner`` re-drives their sessions from the database (ADR-0016 point 4).
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from functools import partial
from typing import Any, Protocol
from uuid import UUID

from delphi.guardian.service import GuardianService, PassiveClaim, PlanOutcome
from delphi.guardian.store import GuardianSessionRecord, Runner, SessionMode
from delphi.platform.health import CheckResult, CheckStatus
from delphi.platform.logging import get_logger
from delphi.probes.api import PassiveResult

log = get_logger(__name__)


class GuardianSteps(Protocol):
    """The steps a ``SessionRunner`` sends off its event loop. It is also the service's
    ``PassiveSteps``: the passive phase's claim and apply."""

    async def start(
        self, payment_id: UUID, *, mode: SessionMode, runner: Runner
    ) -> GuardianSessionRecord: ...

    async def complete_start(self, session_id: UUID) -> GuardianSessionRecord: ...

    async def plan(self, session_id: UUID) -> PlanOutcome: ...

    async def claim_passive(self, session_id: UUID) -> GuardianSessionRecord | PassiveClaim: ...

    async def apply_passive(
        self, session_id: UUID, probing_version: int, results: tuple[PassiveResult, ...]
    ) -> GuardianSessionRecord: ...

    def shutdown(self) -> None: ...


class ThreadSteps:
    """Each step on a thread of this process (pool size 0)."""

    def __init__(self, service: GuardianService) -> None:
        self._service = service

    async def start(
        self, payment_id: UUID, *, mode: SessionMode, runner: Runner
    ) -> GuardianSessionRecord:
        return await asyncio.to_thread(
            partial(self._service.start, payment_id, mode=mode, runner=runner)
        )

    async def complete_start(self, session_id: UUID) -> GuardianSessionRecord:
        return await asyncio.to_thread(self._service.complete_start, session_id)

    async def plan(self, session_id: UUID) -> PlanOutcome:
        return await asyncio.to_thread(self._service.plan, session_id)

    async def claim_passive(self, session_id: UUID) -> GuardianSessionRecord | PassiveClaim:
        return await asyncio.to_thread(self._service.claim_passive, session_id)

    async def apply_passive(
        self, session_id: UUID, probing_version: int, results: tuple[PassiveResult, ...]
    ) -> GuardianSessionRecord:
        return await asyncio.to_thread(
            self._service.apply_passive, session_id, probing_version, results
        )

    def shutdown(self) -> None:
        pass  # the threads belong to the event loop's default executor


# The service of this pool worker, set once by ``install_service`` (the pool's initializer).
_service: GuardianService | None = None


def install_service(build: Callable[[], GuardianService]) -> None:
    """The pool's initializer: build this worker's own ``GuardianService``."""
    global _service  # noqa: PLW0603 - one service per worker process, by design
    _service = build()


def _worker_service() -> GuardianService:
    if _service is None:
        raise RuntimeError("this process has no Guardian service: install_service never ran")
    return _service


# How long each warm-up step holds its worker (#285). While one step holds a worker, the next
# goes to another, so once every worker has built its service a round of ``workers`` steps
# reaches each of them once.
WARM_HOLD_S = 0.2


def _warm_in_worker(hold_s: float) -> int:
    """The readiness step: it runs only once the worker's initializer built its service, and
    answers with the worker's process id."""
    _worker_service()
    time.sleep(hold_s)
    return os.getpid()


def _warm_every_worker(pool: ProcessPoolExecutor, workers: int, hold_s: float) -> Future[bool]:
    """One warm-up step per worker, submitted together: each submit starts a worker while none
    is idle, so the pool starts all of them now, not one by one under the first payments
    (#285: a cold start takes seconds, and sessions queue behind it). The future is True once
    every worker answered a step, False if some steps went to the same worker (one was still
    starting), and fails with the first step that failed."""
    steps = [pool.submit(_warm_in_worker, hold_s) for _ in range(workers)]
    combined: Future[bool] = Future()
    lock = threading.Lock()
    left = [len(steps)]

    def one_done(_: Future[int]) -> None:
        with lock:
            left[0] -= 1
            if left[0]:
                return
        failed = next((f for f in steps if f.cancelled() or f.exception() is not None), None)
        if failed is None:
            combined.set_result(len({f.result() for f in steps}) == workers)
        elif failed.cancelled():
            combined.cancel()
            combined.set_running_or_notify_cancel()
        else:
            exception = failed.exception()
            assert exception is not None
            combined.set_exception(exception)

    for step in steps:
        step.add_done_callback(one_done)
    return combined


def _succeeded(future: Future[bool]) -> bool:
    return not future.cancelled() and future.exception() is None and future.result() is True


def _start_in_worker(payment_id: UUID, mode: SessionMode, runner: Runner) -> GuardianSessionRecord:
    return _worker_service().start(payment_id, mode=mode, runner=runner)


def _complete_start_in_worker(session_id: UUID) -> GuardianSessionRecord:
    return _worker_service().complete_start(session_id)


def _plan_in_worker(session_id: UUID) -> PlanOutcome:
    return _worker_service().plan(session_id)


def _claim_passive_in_worker(session_id: UUID) -> GuardianSessionRecord | PassiveClaim:
    return _worker_service().claim_passive(session_id)


def _apply_passive_in_worker(
    session_id: UUID, probing_version: int, results: tuple[PassiveResult, ...]
) -> GuardianSessionRecord:
    return _worker_service().apply_passive(session_id, probing_version, results)


class WorkersStillStarting(Exception):
    """Not every worker answered a warm-up step yet."""


class PoolSteps:
    """Each step in a pool of ``workers`` processes (ADR-0016). ``initializer`` runs once in
    each worker and must call ``install_service``; it is pickled to the worker (``spawn``), so
    it is a module-level function or a ``functools.partial`` of one.

    A worker that dies breaks the whole pool: CPython fails every pending step with
    ``BrokenProcessPool``. The first step to see it replaces the pool, once, and every step
    that failed raises it, so its caller can re-drive the session from the database
    (``SessionRunner``, ADR-0016 point 4). A step submitted while the pool is being replaced
    waits for the new one."""

    def __init__(
        self,
        workers: int,
        initializer: Callable[[], None],
        *,
        shutdown_timeout_s: float = 10.0,
        warm_retry_s: float = 5.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if workers < 1:
            raise ValueError("a step pool needs at least one worker; 0 means ThreadSteps")
        self._workers = workers
        self._initializer = initializer
        self._shutdown_timeout_s = shutdown_timeout_s
        self._warm_retry_s = warm_retry_s
        self._monotonic = monotonic
        self._pool = self._new_pool()
        # A thread lock, not an asyncio one: nothing awaits while holding it, and the steps
        # outlive any one event loop (a restart's resume, the tests' asyncio.run calls).
        self._replacing = threading.Lock()
        # Shutdown reads the workers only once nothing can add one: a warm-up submit (which
        # starts a worker) runs outside the lock, so shutdown waits for any in flight, and no
        # new one starts once it is closing (#435 review).
        self._submits_done = threading.Condition(self._replacing)
        self._submitting = 0
        self._closing = False
        self.rebuilds = 0
        # Readiness (#285): the pool is ready once a worker has built its service. It is the
        # pool, not a flag: a replacement pool has to prove itself again (#431 review).
        self._warm_lock = threading.Lock()
        self._warming: threading.Thread | None = None
        self._ready_pool: ProcessPoolExecutor | None = None
        self._warm_error = "not started"
        self._warm_future: Future[bool] | None = None
        self._warm_pool: ProcessPoolExecutor | None = None  # the pool _warm_future runs on
        # When the last attempt failed (None: none has, or the last one succeeded). /ready is
        # public and not rate limited, so the pool, not the caller, paces the retries.
        self._failed_at: float | None = None

    def _new_pool(self) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(
            max_workers=self._workers,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=self._initializer,
        )

    async def _call[T](self, step: Callable[..., T], *args: Any) -> T:
        with self._replacing:  # a step never goes to a pool being replaced
            pool = self._pool
        try:
            return await asyncio.get_running_loop().run_in_executor(pool, step, *args)
        except BrokenProcessPool:
            with self._replacing:
                if self._pool is pool:  # the first to see this pool broken replaces it
                    log.warning("guardian.step_pool_broken", workers=self._workers)
                    pool.shutdown(wait=False, cancel_futures=True)
                    self._pool = self._new_pool()
                    self.rebuilds += 1
                    self._warm_error = "BrokenProcessPool"
            raise

    async def start(
        self, payment_id: UUID, *, mode: SessionMode, runner: Runner
    ) -> GuardianSessionRecord:
        return await self._call(_start_in_worker, payment_id, mode, runner)

    async def complete_start(self, session_id: UUID) -> GuardianSessionRecord:
        return await self._call(_complete_start_in_worker, session_id)

    async def plan(self, session_id: UUID) -> PlanOutcome:
        return await self._call(_plan_in_worker, session_id)

    async def claim_passive(self, session_id: UUID) -> GuardianSessionRecord | PassiveClaim:
        return await self._call(_claim_passive_in_worker, session_id)

    async def apply_passive(
        self, session_id: UUID, probing_version: int, results: tuple[PassiveResult, ...]
    ) -> GuardianSessionRecord:
        return await self._call(_apply_passive_in_worker, session_id, probing_version, results)

    def start_warming(self, timeout_s: float) -> None:
        """Start every worker in the background and run one trivial step on each, so a worker that
        cannot build its service (no database, no ACTIVE KB) shows at ``readiness``, before
        the first payment, not at the first LIVE start (#285). A pool the failure broke is
        replaced, as a step's would be. Does nothing while an attempt is running."""
        with self._warm_lock:
            if self._is_ready() or (self._warming is not None and self._warming.is_alive()):
                return
            self._warming = threading.Thread(
                target=self._warm, args=(timeout_s,), name="guardian-pool-warm", daemon=True
            )
            self._warming.start()

    def _warm(self, timeout_s: float) -> None:
        with self._replacing:
            pool = self._pool
            # A warm-up step that timed out is still queued on a worker whose initializer
            # stalls: wait on it again rather than queue another, so retries never pile up. One
            # that has since succeeded counts; a failed one, or one queued on a pool since
            # replaced, proves nothing about this pool and is submitted again.
            pending = self._warm_future if self._warm_pool is pool else None
            if self._closing:
                return
            submit = pending is None or (pending.done() and not _succeeded(pending))
            if submit:
                self._submitting += 1
        try:
            if submit:
                # Outside the lock: submitting starts a worker process, and /ready takes the
                # lock to read the state, so it never waits for a process to launch.
                try:
                    submitted = _warm_every_worker(pool, self._workers, WARM_HOLD_S)
                finally:
                    with self._replacing:
                        self._submitting -= 1
                        self._submits_done.notify_all()
                with self._replacing:
                    if self._pool is not pool:  # replaced meanwhile: the new pool is unproven
                        submitted.cancel()
                        return
                    self._warm_future, self._warm_pool = submitted, pool
                pending = submitted
            assert pending is not None
            if not pending.result(timeout=timeout_s):
                # A worker still starting left its step to another: the next attempt, once
                # they have all started, reaches each of them.
                raise WorkersStillStarting

        except Exception as exc:
            if isinstance(exc, BrokenProcessPool):
                with self._replacing:
                    if self._pool is pool:
                        pool.shutdown(wait=False, cancel_futures=True)
                        self._pool = self._new_pool()
                        self.rebuilds += 1
            # Workers still starting is expected at start-up, not a fault.
            report = log.info if isinstance(exc, WorkersStillStarting) else log.error
            report("guardian.step_pool_not_ready", error=type(exc).__name__)
            self._warm_error = type(exc).__name__
            self._failed_at = self._monotonic()
            return
        with self._replacing:
            if self._pool is not pool:  # replaced while warming: the new pool is unproven
                return
            self._ready_pool = pool
            self._failed_at = None
        log.info("guardian.step_pool_ready", workers=self._workers)

    def _is_ready(self) -> bool:
        with self._replacing:
            return self._ready_pool is not None and self._ready_pool is self._pool

    def readiness(self, timeout_s: float) -> CheckResult:
        """The ``/ready`` check: OK once every worker has run a step. Until then it is FAILED, and
        a failed attempt is tried again in the background, so a pool that could not start
        while the database was down becomes ready once it is back. A pool replaced after a
        broken step is not ready until one of its own workers has run a step.

        Another attempt starts only ``warm_retry_s`` after the last one failed: polling /ready
        faster (it is public and not rate limited) never starts workers faster."""
        if self._is_ready():
            return CheckResult(CheckStatus.OK)
        failed_at = self._failed_at
        if failed_at is None or self._monotonic() - failed_at >= self._warm_retry_s:
            self.start_warming(timeout_s)
        return CheckResult(
            CheckStatus.FAILED, f"Guardian step pool not started ({self._warm_error})"
        )

    def shutdown(self) -> None:
        """Stop the pool within ``shutdown_timeout_s``: queued steps are cancelled, and a
        warm-up submit in flight and the running steps share that one deadline to finish. A
        worker still busy then is terminated, and its exit is waited for at most as long
        again. Waiting unbounded would let a worker stalled in its initializer (a database
        that does not answer) hold the api's shutdown (#431, #435 reviews)."""
        deadline = time.monotonic() + self._shutdown_timeout_s
        with self._replacing:
            self._closing = True  # no warm-up submits from now on
            self._submits_done.wait_for(
                lambda: self._submitting == 0, timeout=max(0.0, deadline - time.monotonic())
            )
            pool = self._pool
            # The live worker processes (CPython's own map; it starts them as work arrives).
            # Read now: shutdown sets it to None.
            workers = list((pool._processes or {}).values())
        pool.shutdown(wait=False, cancel_futures=True)
        for worker in workers:
            worker.join(max(0.0, deadline - time.monotonic()))
        stuck = [w for w in workers if w.is_alive()]
        if stuck:
            log.warning("guardian.step_pool_terminated", workers=len(stuck))
            for worker in stuck:
                worker.terminate()
            for worker in stuck:
                worker.join(self._shutdown_timeout_s)
