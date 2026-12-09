"""The Guardian step pool (ADR-0016, #285) on a real database: a session runs to the same
decision with its steps in worker processes, and a crashed step worker costs a retry, not the
sessions (point 4). ``BreakingSteps`` makes a chosen step raise ``BrokenProcessPool`` the way a
dead pool worker does, before or after the step committed."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from concurrent.futures.process import BrokenProcessPool
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update

from delphi.guardian.runner import AnswerBoard, SessionRunner
from delphi.guardian.service import GuardianService, PlanOutcome
from delphi.guardian.steps import PoolSteps, ThreadSteps
from delphi.guardian.store import (
    GuardianSessionRecord,
    Runner,
    SessionMode,
    SessionStatus,
    TerminalReason,
)
from delphi.guardian.tables import guardian_sessions
from delphi.platform.errors import NotFoundError
from delphi.probes.api import PassiveResult
from delphi.sim import api as bank

from .test_guardian_active import KAMALA_ANSWERS, KAMALA_PASSIVE, KAMALA_PRIOR, story_prior
from .test_guardian_runner import ScriptedCustomer, SilentCustomer, install_kamala
from .test_guardian_service import (
    CLEAN,
    GENUINE_SURE,
    Env,
    FixedPrior,
    make_env,
)


@pytest.fixture
def env(create_database: Callable[[], str]) -> Iterator[Env]:
    yield from make_env(create_database)


@pytest.fixture
def pooled(create_database: Callable[[], str]) -> Iterator[tuple[Env, str]]:
    """The env, and its database's URL for the pool workers to connect to."""
    urls: list[str] = []

    def remembered() -> str:
        urls.append(create_database())
        return urls[0]

    for env in make_env(remembered):
        yield env, urls[0]


def test_a_session_runs_to_the_same_decision_with_its_steps_in_a_pool(
    pooled: tuple[Env, str],
) -> None:
    """ADR-0016 point 6: start, the passive claim and apply, and plan run in worker processes
    that each built their own service; the api keeps the task, the probes and the answers."""
    env, url = pooled
    steps = PoolSteps(2, partial(install_kamala, url))

    async def scenario() -> tuple[list[str], Any]:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        board = AnswerBoard()
        customer = ScriptedCustomer(env, service, board, KAMALA_ANSWERS)
        runner = SessionRunner(
            service, customer, board, env.sessions, env.clock, runner=Runner.API, steps=steps
        )
        created = await runner.submit(env.payment(480_000), mode=SessionMode.LIVE)
        task = runner.task(created.id)
        assert task is not None
        return customer.asked, await asyncio.wait_for(task, 120)

    try:
        asked, decided = asyncio.run(scenario())
    finally:
        steps.shutdown()
    assert steps.rebuilds == 0
    assert asked[:2] == ["PURPOSE_QUESTION", "SPELL_BREAKER_DIGITAL_ARREST"]  # as on threads
    assert decided.decision == "PROTECTIVE_HOLD"


class BreakingSteps(ThreadSteps):
    """Thread steps whose next ``breaks[step]`` calls of ``step`` lose their worker. With
    ``after``, the step runs (and commits) first, as when a worker dies on its way back."""

    def __init__(self, service: GuardianService, env: Env, **breaks: int) -> None:
        super().__init__(service)
        self.env = env
        self.breaks = dict(breaks)
        self.after: set[str] = set()
        self.calls: dict[str, int] = {}

    def _breaks(self, step: str) -> bool:
        self.calls[step] = self.calls.get(step, 0) + 1
        if self.breaks.get(step, 0) > 0:
            self.breaks[step] -= 1
            return True
        return False

    async def start(
        self, payment_id: UUID, *, mode: SessionMode, runner: Runner
    ) -> GuardianSessionRecord:
        if not self._breaks("start"):
            if "start_late" in self.after and self.calls["start"] == 2:
                # the first, dying worker's start commits only now, after the lookup
                await super().start(payment_id, mode=mode, runner=runner)
            return await super().start(payment_id, mode=mode, runner=runner)
        if "start" in self.after:  # the CREATED session committed; the prior never did
            created = await super().start(payment_id, mode=mode, runner=runner)
            _drop_prior(self.env, created.id)
        if "start_done" in self.after:  # all of start committed; its record never came back
            await super().start(payment_id, mode=mode, runner=runner)
        raise BrokenProcessPool("a step worker died")

    async def complete_start(self, session_id: UUID) -> GuardianSessionRecord:
        if self._breaks("complete_start"):
            raise BrokenProcessPool("a step worker died")
        return await super().complete_start(session_id)

    async def apply_passive(
        self, session_id: UUID, probing_version: int, results: tuple[PassiveResult, ...]
    ) -> GuardianSessionRecord:
        if self._breaks("apply_passive"):
            raise BrokenProcessPool("a step worker died")
        return await super().apply_passive(session_id, probing_version, results)

    async def plan(self, session_id: UUID) -> PlanOutcome:
        if self._breaks("plan"):
            raise BrokenProcessPool("a step worker died")
        return await super().plan(session_id)


def _drop_prior(env: Env, session_id: UUID) -> None:
    """Leave the session as a crash between ``start``'s two transactions does."""
    with env.sessions.begin() as s:
        s.execute(
            update(guardian_sessions)
            .where(guardian_sessions.c.id == session_id)
            .values(prior=None, posterior=None)
        )


def _prior(env: Env, session_id: UUID) -> Any:
    with env.sessions() as s:
        return s.execute(
            select(guardian_sessions.c.prior).where(guardian_sessions.c.id == session_id)
        ).scalar_one()


def _run(env: Env, steps_for: Callable[[GuardianService], BreakingSteps]) -> tuple[Any, Any]:
    """Submit a payment through a runner with these steps; return the POST's record and the
    session's end."""

    async def scenario() -> tuple[Any, Any]:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        board = AnswerBoard()
        customer = ScriptedCustomer(env, service, board, KAMALA_ANSWERS)
        runner = SessionRunner(
            service,
            customer,
            board,
            env.sessions,
            env.clock,
            runner=Runner.API,
            steps=steps_for(service),
        )
        created = await runner.submit(env.payment(480_000), mode=SessionMode.LIVE)
        task = runner.task(created.id)
        assert task is not None
        return created, await asyncio.wait_for(task, 60)

    return asyncio.run(scenario())


def test_a_start_whose_worker_died_after_committing_finishes_its_prior(env: Env) -> None:
    """The POST still returns the session with its prior built, and the session runs on."""
    steps: list[BreakingSteps] = []

    def make(service: GuardianService) -> BreakingSteps:
        broken = BreakingSteps(service, env, start=1)
        broken.after.add("start")
        steps.append(broken)
        return broken

    created, decided = _run(env, make)
    assert _prior(env, created.id) is not None
    assert (steps[0].calls["start"], steps[0].calls["complete_start"]) == (1, 1)
    assert decided.decision == "PROTECTIVE_HOLD"


def test_a_start_that_breaks_twice_runs_on_a_thread(env: Env) -> None:
    """Never a 503: the payment is committed, so its session must be too."""
    steps: list[BreakingSteps] = []

    def make(service: GuardianService) -> BreakingSteps:
        steps.append(BreakingSteps(service, env, start=2))
        return steps[0]

    created, decided = _run(env, make)
    assert steps[0].calls["start"] == 2  # both in the pool; the third went to a thread
    assert _prior(env, created.id) is not None
    assert decided.decision == "PROTECTIVE_HOLD"


def test_a_complete_start_that_breaks_twice_runs_on_a_thread(env: Env) -> None:
    def make(service: GuardianService) -> BreakingSteps:
        broken = BreakingSteps(service, env, start=1, complete_start=2)
        broken.after.add("start")
        return broken

    created, decided = _run(env, make)
    assert _prior(env, created.id) is not None
    assert decided.decision == "PROTECTIVE_HOLD"


def test_a_plan_that_lost_its_worker_is_driven_again(env: Env) -> None:
    _, decided = _run(env, lambda service: BreakingSteps(service, env, plan=1))
    assert decided.status is SessionStatus.DECIDED
    assert decided.decision == "PROTECTIVE_HOLD"  # the same end as without the crash


def test_a_second_break_at_the_same_point_takes_the_fail_safe(env: Env) -> None:
    _, decided = _run(env, lambda service: BreakingSteps(service, env, plan=2))
    assert decided.terminal_reason is TerminalReason.ENGINE_ERROR
    assert decided.decision == "HOLD_FOR_REVIEW"


def test_resume_finishes_a_start_cut_off_before_its_prior(env: Env) -> None:
    """``resume_all`` after a restart: the CREATED session gets its prior before probing."""
    service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
    started = service.start(env.payment(480_000), mode=SessionMode.LIVE, runner=Runner.API)
    _drop_prior(env, started.id)
    with env.sessions.begin() as s:  # as committed by start's first transaction
        s.execute(
            update(guardian_sessions)
            .where(guardian_sessions.c.id == started.id)
            .values(status=SessionStatus.CREATED.value)
        )

    async def resume() -> Any:
        board = AnswerBoard()
        customer = ScriptedCustomer(env, service, board, KAMALA_ANSWERS)
        runner = SessionRunner(service, customer, board, env.sessions, env.clock, runner=Runner.API)
        await runner.resume_all()
        task = runner.task(started.id)
        assert task is not None
        return await asyncio.wait_for(task, 60)

    decided = asyncio.run(resume())
    assert _prior(env, started.id) is not None
    assert decided.decision == "PROTECTIVE_HOLD"


def test_a_fast_path_decision_whose_worker_died_is_still_returned_and_finished(
    env: Env,
) -> None:
    """The worker commits the fast-path decision (the payment executed) and dies before it
    returns the record. The POST still returns the decided session, ``_finished`` still tells
    the phone, and no second session or payment is made (CodeRabbit on #413)."""
    finished: list[GuardianSessionRecord] = []

    async def on_finished(record: GuardianSessionRecord) -> None:
        finished.append(record)

    async def scenario() -> tuple[GuardianSessionRecord, BreakingSteps, UUID]:
        service = env.service(FixedPrior(GENUINE_SURE, p_mule=None), CLEAN)
        steps = BreakingSteps(service, env, start=1)
        steps.after.add("start_done")
        runner = SessionRunner(
            service,
            SilentCustomer(),
            AnswerBoard(),
            env.sessions,
            env.clock,
            runner=Runner.API,
            on_finished=on_finished,
            steps=steps,
        )
        payment = env.payment(2_000)
        decided = await runner.submit(payment, mode=SessionMode.LIVE)
        assert runner.task(decided.id) is None  # a terminal start is never handed to a task
        return decided, steps, payment

    decided, steps, payment = asyncio.run(scenario())
    assert (decided.decision, decided.terminal_reason) == ("RELEASE", TerminalReason.FAST_PATH)
    assert steps.calls["start"] == 1  # found committed: not started again
    assert [r.id for r in finished] == [decided.id]
    assert env.payment_row(payment).status == "EXECUTED"
    assert (
        env.count("SELECT count(*) FROM delphi.guardian_sessions WHERE payment_id = :p", p=payment)
        == 1
    )


def test_a_passive_apply_that_keeps_dying_takes_the_fail_safe(env: Env) -> None:
    """Each re-drive re-claims the passive phase, which bumps the session's version; that is
    no progress, so the second break still takes the fail-safe (CodeRabbit on #415)."""
    steps: list[BreakingSteps] = []

    def make(service: GuardianService) -> BreakingSteps:
        steps.append(BreakingSteps(service, env, apply_passive=5))
        return steps[0]

    _, decided = _run(env, make)
    assert decided.terminal_reason is TerminalReason.ENGINE_ERROR
    assert decided.decision == "HOLD_FOR_REVIEW"
    assert steps[0].calls["apply_passive"] == 2  # a re-drive, then the fail-safe: no third


def test_a_start_committed_late_by_a_dying_worker_is_finished_not_raised(env: Env) -> None:
    """The lookup after the break finds nothing; the dying worker's start commits; the retry
    then meets the payment's session (``SessionExistsError``) and finishes that one."""
    steps: list[BreakingSteps] = []

    def make(service: GuardianService) -> BreakingSteps:
        broken = BreakingSteps(service, env, start=1)
        broken.after.add("start_late")
        steps.append(broken)
        return broken

    created, decided = _run(env, make)
    assert steps[0].calls["start"] == 2
    assert _prior(env, created.id) is not None
    assert decided.decision == "PROTECTIVE_HOLD"


def test_a_late_prior_never_overwrites_a_session_that_moved_on(env: Env) -> None:
    """A ``complete_start`` that read the session as CREATED with no prior, then waited, finds
    under the row lock that it moved on, and leaves it alone (CodeRabbit on #415)."""
    service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
    payment = env.payment(480_000)
    started = service.start(payment, mode=SessionMode.LIVE, runner=Runner.API)
    moved = asyncio.run(service.passive(started.id))
    assert moved.status is SessionStatus.PLANNING
    with env.sessions() as s:
        view = bank.get_payment(s, payment)
    assert view is not None
    late = service._with_prior(started.id, view)  # the late half of a complete_start
    assert (late.status, late.version, late.posterior) == (
        moved.status,
        moved.version,
        moved.posterior,
    )


def test_a_terminal_start_committed_late_is_returned_and_finished(env: Env) -> None:
    """The first start breaks with nothing committed and the lookup finds nothing; the dying
    worker then commits a fast-path RELEASE. The retry meets a payment that is no longer
    waiting (INVALID_STATE_TRANSITION), and the POST still returns the decided session (#418)."""
    finished: list[GuardianSessionRecord] = []

    async def on_finished(record: GuardianSessionRecord) -> None:
        finished.append(record)

    async def scenario() -> tuple[GuardianSessionRecord, BreakingSteps, UUID]:
        service = env.service(FixedPrior(GENUINE_SURE, p_mule=None), CLEAN)
        steps = BreakingSteps(service, env, start=1)
        steps.after.add("start_late")
        runner = SessionRunner(
            service,
            SilentCustomer(),
            AnswerBoard(),
            env.sessions,
            env.clock,
            runner=Runner.API,
            on_finished=on_finished,
            steps=steps,
        )
        payment = env.payment(2_000)
        decided = await runner.submit(payment, mode=SessionMode.LIVE)
        assert runner.task(decided.id) is None
        return decided, steps, payment

    decided, steps, payment = asyncio.run(scenario())
    assert steps.calls["start"] == 2
    assert (decided.decision, decided.terminal_reason) == ("RELEASE", TerminalReason.FAST_PATH)
    assert [r.id for r in finished] == [decided.id]
    assert env.payment_row(payment).status == "EXECUTED"


def test_a_late_prior_failure_never_ends_a_session_that_moved_on(env: Env) -> None:
    """A second caller finishing the same start whose inference fails, after the first moved
    the session on, leaves the session alone instead of taking the fail-safe (#418)."""
    service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
    payment = env.payment(480_000)
    started = service.start(payment, mode=SessionMode.LIVE, runner=Runner.API)
    moved = asyncio.run(service.passive(started.id))
    assert moved.status is SessionStatus.PLANNING
    failing = env.service(FixedPrior(GENUINE_SURE, raises=True), KAMALA_PASSIVE)
    with env.sessions() as s:
        view = bank.get_payment(s, payment)
    assert view is not None
    late = failing._with_prior(started.id, view)  # its prior_inputs raises
    assert (late.status, late.version, late.decision) == (moved.status, moved.version, None)


def test_a_prior_failure_still_fails_a_start_that_waits_for_it(env: Env) -> None:
    """The guard only spares a session that moved on: a CREATED session with no prior still
    takes the fail-safe when its inference fails (FR-GDN-13)."""
    failing = env.service(FixedPrior(GENUINE_SURE, raises=True), CLEAN)
    started = failing.start(env.payment(2_000), mode=SessionMode.LIVE, runner=Runner.API)
    assert (started.decision, started.terminal_reason) == (
        "HOLD_FOR_REVIEW",
        TerminalReason.ENGINE_ERROR,
    )


class FailingStart(ThreadSteps):
    """A start that raises something unexpected once (#417): ``before`` its session's first
    transaction, ``between`` its two transactions, or ``after`` both committed. With
    ``lost_ack``, it fails before committing and the runner's retry then commits its session
    (between the two transactions) but raises as if the commit's acknowledgement were lost."""

    def __init__(
        self, service: GuardianService, env: Env, *, when: str, lost_ack: bool = False
    ) -> None:
        super().__init__(service)
        self.env = env
        self.when = when
        self.failed = False
        if lost_ack:
            start = service.start

            def start_then_lose_ack(
                payment_id: UUID, *, mode: SessionMode, runner: Runner
            ) -> GuardianSessionRecord:
                created = start(payment_id, mode=mode, runner=runner)
                _drop_prior(env, created.id)
                raise OSError("server closed the connection unexpectedly")

            service.start = start_then_lose_ack  # type: ignore[method-assign]

    async def start(
        self, payment_id: UUID, *, mode: SessionMode, runner: Runner
    ) -> GuardianSessionRecord:
        if self.failed:
            return await super().start(payment_id, mode=mode, runner=runner)
        self.failed = True
        if self.when != "before":
            created = await super().start(payment_id, mode=mode, runner=runner)
            if self.when == "between":
                _drop_prior(self.env, created.id)
        raise RuntimeError("the database went away")


def _submit_failing(env: Env, *, when: str, lost_ack: bool = False) -> tuple[Any, list[Any], UUID]:
    finished: list[GuardianSessionRecord] = []

    async def on_finished(record: GuardianSessionRecord) -> None:
        finished.append(record)

    async def scenario() -> tuple[Any, UUID]:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        steps = FailingStart(service, env, when=when, lost_ack=lost_ack)
        board = AnswerBoard()
        runner = SessionRunner(
            service,
            ScriptedCustomer(env, service, board, KAMALA_ANSWERS),
            board,
            env.sessions,
            env.clock,
            runner=Runner.API,
            on_finished=on_finished,
            steps=steps,
        )
        payment = env.payment(480_000)
        record = await runner.submit(payment, mode=SessionMode.LIVE)
        task = runner.task(record.id)
        return (await asyncio.wait_for(task, 60) if task else record), payment

    end, payment = asyncio.run(scenario())
    return end, finished, payment


def _sessions_of(env: Env, payment: UUID) -> int:
    return env.count(
        "SELECT count(*) FROM delphi.guardian_sessions WHERE payment_id = :p", p=payment
    )


def test_a_start_that_fails_after_committing_its_session_holds_the_payment(env: Env) -> None:
    """FR-GDN-13 at the POST: the committed session takes the fail-safe, the payment is held,
    and the POST returns that session, so a same-key retry replays it (#417)."""
    end, finished, payment = _submit_failing(env, when="between")
    assert (end.decision, end.terminal_reason) == ("HOLD_FOR_REVIEW", TerminalReason.ENGINE_ERROR)
    assert [r.id for r in finished] == [end.id]
    assert env.payment_row(payment).status == "HELD"
    assert _sessions_of(env, payment) == 1


def test_a_start_that_fails_before_its_session_is_tried_once_more(env: Env) -> None:
    """Nothing committed: the start runs again on a thread and the session runs as usual."""
    end, _, _ = _submit_failing(env, when="before")
    assert end.decision == "PROTECTIVE_HOLD"


def test_a_retry_whose_commit_is_unacknowledged_still_holds_its_session(env: Env) -> None:
    """The retry committed its session but raised: the session is looked for again and takes
    the fail-safe, not left CREATED without a task (#421 review)."""
    end, finished, payment = _submit_failing(env, when="before", lost_ack=True)
    assert (end.decision, end.terminal_reason) == ("HOLD_FOR_REVIEW", TerminalReason.ENGINE_ERROR)
    assert [r.id for r in finished] == [end.id]
    assert _sessions_of(env, payment) == 1


def test_a_start_failure_never_ends_a_session_that_moved_on(env: Env) -> None:
    """The session's prior was built before the error (here, or by a runner that resumed it in
    a rolling update): the failed start does not decide for it, and it runs as usual (#421
    review)."""
    end, _, payment = _submit_failing(env, when="after")
    assert end.decision == "PROTECTIVE_HOLD"
    assert end.terminal_reason != TerminalReason.ENGINE_ERROR
    assert _sessions_of(env, payment) == 1


def test_a_callers_error_from_start_still_reaches_the_caller(env: Env) -> None:
    async def scenario() -> None:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        runner = SessionRunner(
            service, SilentCustomer(), AnswerBoard(), env.sessions, env.clock, runner=Runner.API
        )
        await runner.submit(uuid4(), mode=SessionMode.LIVE)  # no such payment

    with pytest.raises(NotFoundError):
        asyncio.run(scenario())
