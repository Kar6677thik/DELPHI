"""Running Guardian sessions (docs/04 §5.1, docs/08 §2, FR-GDN-14, #95).

Each session's steps run as **one asyncio task** in the process that owns it
(`guardian_sessions.runner`: API for the mock phone, WORKER for simulated customers). The task
drives ``GuardianService`` step by step; every step commits, so the task can die anywhere and
``resume_all`` picks the session up again on the next start-up:

- CREATED / PASSIVE_PROBING → the passive phase (re-run safely, docs/08 §2)
- PLANNING                  → plan (a PENDING run chosen before the crash is reused) and issue
- AWAITING_CUSTOMER         → wait out the rest of the run's deadline, then time it out

Answers do not come through the task. Whoever receives one (the api's probe-responses handler
for the phone, the simulated customer in the worker) calls ``GuardianService.respond`` itself,
so validation errors reach the caller, and then signals the ``AnswerBoard``; the waiting task
wakes and plans the next step. A deadline that passes first makes the task call ``timeout``.

The service's steps are synchronous (SQLAlchemy Core); the task runs them in threads, so the
event loop never blocks on the database. The passive phase is already async. Start and plan, the
CPU-bound steps, go through ``GuardianSteps`` (ADR-0016): threads by default, or a pool of
processes when ``DELPHI_GUARDIAN_POOL_WORKERS`` > 0.

The Guardian's metrics (docs/20 §2, #526) are recorded here, never in a step: a step may run in a
pool process that nobody scrapes, while the runner is in the process that serves ``/metrics``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from delphi.guardian.service import (
    DONE,
    Decided,
    GuardianService,
    IssuedProbe,
    NextProbe,
)
from delphi.guardian.steps import GuardianSteps, ThreadSteps
from delphi.guardian.store import (
    GuardianSessionRecord,
    ProbeRunStatus,
    Runner,
    SessionMode,
    SessionStatus,
    TerminalReason,
    get_session,
    session_for_payment,
)
from delphi.guardian.tables import guardian_sessions, probe_runs
from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, NotFoundError, ProblemCode
from delphi.platform.logging import get_logger
from delphi.platform.metrics import (
    GUARDIAN_PASSIVE_PHASE,
    GUARDIAN_PLANNER,
    GUARDIAN_SESSIONS,
    PROBE_RUNS,
)

log = get_logger(__name__)

NO_DECISION = "NONE"  # the metric's label for a session the customer cancelled


class CustomerChannel(Protocol):
    """Puts an issued probe in front of the customer (docs/08 §4): the mock phone's SSE stream,
    or a simulated customer. It does not wait for the answer."""

    async def ask(self, issued: IssuedProbe) -> None: ...


@dataclass
class AnswerBoard:
    """An in-process rendezvous between the code that records an answer and the session task
    waiting for it, keyed by probe run. The runner ``expect``s a run before asking, so an answer
    that arrives before it starts waiting is not lost; a signal for a run nobody expects (a
    stray, a late answer after the session ended) is dropped, so nothing accumulates."""

    _events: dict[UUID, asyncio.Event] = field(default_factory=dict)

    def expect(self, probe_run_id: UUID) -> None:
        self._events.setdefault(probe_run_id, asyncio.Event())

    def answered(self, probe_run_id: UUID) -> None:
        """Called once the answer is recorded, or the session ended (e.g. a cancel)."""
        event = self._events.get(probe_run_id)
        if event is not None:
            event.set()

    async def wait(self, probe_run_id: UUID, timeout_s: float) -> bool:
        """True if signalled within ``timeout_s`` seconds. Forgets the run either way."""
        event = self._events.setdefault(probe_run_id, asyncio.Event())
        try:
            await asyncio.wait_for(event.wait(), max(timeout_s, 0.0))
            return True
        except TimeoutError:
            return False
        finally:
            self._events.pop(probe_run_id, None)


Finished = Callable[[GuardianSessionRecord], Awaitable[None]]


@dataclass
class _Progress:
    """How many steps of one session task completed: a re-drive's retry budget (ADR-0016)."""

    steps: int = 0


class SessionRunner:
    """Owns the session tasks of one process (one ``Runner`` kind). ``on_finished`` hears about
    every session that ends here (decided, cancelled, or the fail-safe): the mock phone's
    ``session.decided`` (docs/08 §4). It never affects the session."""

    def __init__(
        self,
        service: GuardianService,
        channel: CustomerChannel,
        board: AnswerBoard,
        sessions: sessionmaker[Session],
        clock: Clock,
        *,
        runner: Runner,
        on_finished: Finished | None = None,
        steps: GuardianSteps | None = None,
    ) -> None:
        self._service = service
        # Start and plan (ADR-0016): on threads here, or in a pool of processes.
        self._steps = steps or ThreadSteps(service)
        self._channel = channel
        self._board = board
        self._sessions = sessions
        self._clock = clock
        self._runner = runner
        self._on_finished = on_finished
        self._tasks: dict[UUID, asyncio.Task[GuardianSessionRecord]] = {}

    # ------------------------------------------------------------------ entry points

    async def submit(self, payment_id: UUID, *, mode: SessionMode) -> GuardianSessionRecord:
        """Start a session for a payment and drive it in its own task. Returns the session as
        created (or already decided, on the fast path); the task carries on in the background.

        The payment is already PENDING_GUARDIAN, so an unexpected error from ``start`` must not
        leave it without a decided session (#417): ``_start_failed`` ends it through the
        fail-safe (FR-GDN-13), and the POST returns that session. A ``DelphiError`` (no such
        payment, no ACTIVE KB, a wrong state) stays the caller's."""
        try:
            record = await self._start(payment_id, mode)
        except DelphiError:
            raise
        except Exception as exc:
            record = await self._start_failed(payment_id, mode, exc)
        if record.status not in DONE:
            self._spawn(record.id)
        else:
            await self._finished(record)  # the fast path, or the fail-safe at the prior
        return record

    async def _start(self, payment_id: UUID, mode: SessionMode) -> GuardianSessionRecord:
        """``start`` that a broken pool slows down but never fails (ADR-0016 point 4). The
        payment is already PENDING_GUARDIAN, and no payment is left without its session: an
        error here would leave one, and a same-key retry would make a second payment. A start
        is tried in the pool twice, then on a thread of this process; a session a broken start
        committed is finished with ``complete_start`` before the POST returns.

        A dying worker can commit its start after the lookup found nothing; the retry then meets
        the payment's session, or a payment its fast path already decided, and finishes that
        session instead (``_started_late``). The first attempt's errors are the caller's, as
        without a pool."""
        try:
            return await self._steps.start(payment_id, mode=mode, runner=self._runner)
        except BrokenProcessPool:
            log.warning("guardian.start_pool_broken", payment=str(payment_id))
        found = await _off_loop(lambda: self._session_for(payment_id))
        if found is not None:
            return await self._complete_start(found.id)
        try:
            return await self._steps.start(payment_id, mode=mode, runner=self._runner)
        except BrokenProcessPool:
            log.warning("guardian.start_pool_broken", payment=str(payment_id))
            found = await _off_loop(lambda: self._session_for(payment_id))
            if found is None:
                try:
                    return await _off_loop(
                        lambda: self._service.start(payment_id, mode=mode, runner=self._runner)
                    )
                except DelphiError as exc:
                    found = await self._started_late(payment_id, exc)
        except DelphiError as exc:
            found = await self._started_late(payment_id, exc)
        return await self._complete_start(found.id)

    async def _start_failed(
        self, payment_id: UUID, mode: SessionMode, error: Exception
    ) -> GuardianSessionRecord:
        """``start`` raised something unexpected. A session it committed and left CREATED
        without its prior takes the fail-safe: HOLD_FOR_REVIEW holds the payment, and the POST
        returns that session, so a same-key retry replays the response instead of making a
        second payment. One that has moved on (its prior built, here or by a runner that resumed
        it during a rolling update) is not ended: it is returned and driven as usual, so a
        failed start never decides for a session another caller advanced. With no session (the
        first transaction failed), the start is tried once more on a thread; if that fails too,
        the session is looked for again, since a lost commit acknowledgement does not mean
        nothing committed, and the original error is raised only when there is none (#417)."""
        log.error("guardian.start_failed", payment=str(payment_id), exc_info=error)
        found = await _off_loop(lambda: self._session_for(payment_id))
        if found is None:
            try:
                return await _off_loop(
                    lambda: self._service.start(payment_id, mode=mode, runner=self._runner)
                )
            except Exception:  # SessionExistsError, or a retry whose outcome is unknown
                found = await _off_loop(lambda: self._session_for(payment_id))
                if found is None:
                    raise error from None
        return await asyncio.to_thread(
            self._service.fail_safe, found.id, error, unless_moved_on=True
        )

    async def _started_late(self, payment_id: UUID, error: DelphiError) -> GuardianSessionRecord:
        """A retry of a broken start failed: the payment already has a session
        (``SessionExistsError``) or is no longer waiting for one (a fast-path decision moved
        it on, ``INVALID_STATE_TRANSITION``). Either way the dying worker's start committed
        after the lookup, and its session is the one to finish (#418). With no session, the
        retry's error is the caller's."""
        found = await _off_loop(lambda: self._session_for(payment_id))
        if found is None:
            raise error
        log.warning("guardian.start_committed_late", payment=str(payment_id))
        return found

    async def _complete_start(self, session_id: UUID) -> GuardianSessionRecord:
        """``complete_start`` for ``submit``: in the pool twice, then on a thread."""
        for _ in range(2):
            try:
                return await self._steps.complete_start(session_id)
            except BrokenProcessPool:
                log.warning("guardian.start_pool_broken", session=str(session_id))
        return await _off_loop(lambda: self._service.complete_start(session_id))

    async def resume_all(self) -> list[UUID]:
        """FR-GDN-14: drive every unfinished session this process owns (docs/04 §5.1)."""
        with self._sessions() as s:
            ids = list(
                s.execute(
                    select(guardian_sessions.c.id).where(
                        guardian_sessions.c.runner == self._runner.value,
                        guardian_sessions.c.status.not_in([d.value for d in DONE]),
                    )
                ).scalars()
            )
        for session_id in ids:
            self._spawn(session_id, recover=True)  # a CREATED one may lack its prior
        log.info("guardian.sessions_resumed", runner=self._runner.value, count=len(ids))
        return ids

    def task(self, session_id: UUID) -> asyncio.Task[GuardianSessionRecord] | None:
        return self._tasks.get(session_id)

    async def shutdown(self) -> int:
        """Stop every task; their sessions are resumed on the next start-up. The runner can
        take new sessions afterwards (the demo reset drops the ones it is driving). Returns how
        many tasks it stopped."""
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        return len(tasks)

    # ------------------------------------------------------------------ the session task

    def _spawn(self, session_id: UUID, *, recover: bool = False) -> None:
        if session_id in self._tasks and not self._tasks[session_id].done():
            return  # already driven by this process
        task = asyncio.create_task(
            self.drive(session_id, recover=recover), name=f"guardian-{session_id}"
        )
        self._tasks[session_id] = task
        task.add_done_callback(lambda done: self._forget(session_id, done))

    def _forget(self, session_id: UUID, done: asyncio.Task[GuardianSessionRecord]) -> None:
        if self._tasks.get(session_id) is done:  # never a newer task for the same session
            del self._tasks[session_id]

    async def drive(self, session_id: UUID, *, recover: bool = False) -> GuardianSessionRecord:
        """Run the session to its end from wherever it is (docs/08 §2 steps 4–9). Anything
        unexpected ends it through the fail-safe (FR-GDN-13); a cancelled task just stops, and
        the session is resumed on the next start-up.

        A step that lost its pool worker (``BrokenProcessPool``, ADR-0016 point 4) failed
        through no fault of the session's: the session is re-driven from what it committed.
        Only a second break with no step completed in between takes the fail-safe: the
        session's version is no measure of progress, since a re-claim of the passive phase
        bumps it without getting anywhere. ``recover`` (a resume, a re-drive) first finishes a
        start that a crash cut off before the prior."""
        progress = _Progress()
        broken_after: int | None = None
        while True:
            try:
                record = await self._drive(session_id, recover=recover, progress=progress)
                break
            except asyncio.CancelledError:
                raise
            except BrokenProcessPool as exc:
                if progress.steps != broken_after:  # a step completed since the last break
                    log.warning("guardian.step_redriven", session=str(session_id))
                    broken_after, recover = progress.steps, True
                    continue
                error: Exception = exc
            except Exception as exc:
                error = exc
            record = await asyncio.to_thread(self._service.fail_safe, session_id, error)
            break
        await self._finished(record)
        return record

    async def _finished(self, record: GuardianSessionRecord) -> None:
        if self._on_finished is not None:
            try:
                await self._on_finished(record)
            except Exception as exc:  # telling the customer must never change the session
                log.warning("guardian.on_finished_failed", session=str(record.id), exc_info=exc)
        await self._count(record)

    async def _count(self, record: GuardianSessionRecord) -> None:
        """The ended session and its probe runs, by their final status. A failed read loses
        only the count."""
        reason = record.terminal_reason
        GUARDIAN_SESSIONS.labels(
            record.decision or NO_DECISION, reason.value if reason else NO_DECISION
        ).inc()
        if reason is TerminalReason.FAST_PATH:
            return  # it ran no probe: the payment's POST does not wait for a read
        try:
            for probe_key, status, runs in await _off_loop(lambda: self._run_counts(record.id)):
                PROBE_RUNS.labels(probe_key, status).inc(runs)
        except Exception as exc:
            log.warning("guardian.probe_runs_not_counted", session=str(record.id), exc_info=exc)

    async def _drive(
        self, session_id: UUID, *, recover: bool, progress: _Progress
    ) -> GuardianSessionRecord:
        while True:
            current = await _off_loop(lambda: self._session(session_id))
            if current.status in DONE:
                return current
            if recover and current.status is SessionStatus.CREATED:
                await self._steps.complete_start(session_id)  # no-op once the prior is built
                recover = False
                continue
            try:
                if current.status in (SessionStatus.CREATED, SessionStatus.PASSIVE_PROBING):
                    started = time.perf_counter()
                    await self._service.passive(session_id, self._steps)
                    GUARDIAN_PASSIVE_PHASE.observe(time.perf_counter() - started)
                elif current.status is SessionStatus.PLANNING:
                    await self._plan_and_ask(session_id)
                else:  # AWAITING_CUSTOMER: an answer, or the deadline
                    await self._await_answer(session_id)
            except DelphiError as exc:
                if exc.code is not ProblemCode.INVALID_STATE_TRANSITION:
                    raise
                # Another driver moved the session first (a start whose failure handed over a
                # session already driven, or a rolling update's overlap): its step stands, and
                # this one re-reads instead of deciding ENGINE_ERROR for it (#428 review). A
                # refusal with nothing moved is a real error, and takes the fail-safe.
                after = await _off_loop(lambda: self._session(session_id))
                if (after.status, after.version) == (current.status, current.version):
                    raise
                log.info("guardian.step_superseded", session=str(session_id))
                continue
            progress.steps += 1

    async def _plan_and_ask(self, session_id: UUID) -> None:
        step = await self._steps.plan(session_id)
        if step.planner_s is not None:
            GUARDIAN_PLANNER.observe(step.planner_s)
        if isinstance(step, Decided):
            return
        assert isinstance(step, NextProbe)
        issued = await _off_loop(lambda: self._service.issue(step.probe_run_id))
        if isinstance(issued, IssuedProbe):
            self._board.expect(issued.probe_run_id)  # before asking: a fast answer is not lost
            await self._channel.ask(issued)

    async def _await_answer(self, session_id: UUID) -> None:
        waiting = await _off_loop(lambda: self._awaited(session_id))
        if waiting is None:
            current = await _off_loop(lambda: self._session(session_id))
            if current.status is not SessionStatus.AWAITING_CUSTOMER:
                return  # the run was answered or closed meanwhile: the loop re-reads
            # Another driver may have issued the next probe between the two reads (#428
            # review): read again, and only a session that stayed the same while still
            # awaiting nothing is a bug. Never loop on that.
            if await _off_loop(lambda: self._awaited(session_id)) is not None:
                return
            again = await _off_loop(lambda: self._session(session_id))
            if (again.status, again.version) != (current.status, current.version):
                return
            raise RuntimeError(f"session {session_id} awaits no probe run")
        run_id, deadline = waiting
        self._board.expect(run_id)
        if await _off_loop(lambda: self._awaited(session_id)) != waiting:
            self._board.answered(run_id)  # answered between the two reads: do not wait
        remaining = (deadline - self._clock.now()).total_seconds()
        if await self._board.wait(run_id, remaining):
            return  # the answer is recorded; the next loop plans
        if self._clock.now() < deadline:
            return  # the timer fired a little early: the loop waits out the rest
        try:
            await _off_loop(lambda: self._service.timeout(run_id))
        except DelphiError as exc:
            if exc.code is not ProblemCode.INVALID_STATE_TRANSITION:
                raise
            # answered (or cancelled) just as the deadline passed: nothing to time out

    # ------------------------------------------------------------------ reads

    def _session_for(self, payment_id: UUID) -> GuardianSessionRecord | None:
        with self._sessions() as s:
            return session_for_payment(s, payment_id)

    def _session(self, session_id: UUID) -> GuardianSessionRecord:
        with self._sessions() as s:
            current = get_session(s, session_id)
        if current is None:
            raise NotFoundError(f"No Guardian session {session_id}.")
        return current

    def _run_counts(self, session_id: UUID) -> list[tuple[str, str, int]]:
        r = probe_runs.c
        with self._sessions() as s:
            rows = s.execute(
                select(r.probe_key, r.status, func.count())
                .where(r.session_id == session_id)
                .group_by(r.probe_key, r.status)
            ).all()
        return [(key, status, int(n)) for key, status, n in rows]

    def _awaited(self, session_id: UUID) -> tuple[UUID, datetime] | None:
        with self._sessions() as s:
            row = s.execute(
                select(probe_runs.c.id, probe_runs.c.raw_response).where(
                    probe_runs.c.session_id == session_id,
                    probe_runs.c.status == ProbeRunStatus.AWAITING_CUSTOMER.value,
                )
            ).one_or_none()
        if row is None:
            return None
        return row.id, datetime.fromisoformat(row.raw_response["deadline_at"])


async def _off_loop[T](step: Callable[[], T]) -> T:
    """A synchronous service step, off the event loop."""
    return await asyncio.to_thread(step)
