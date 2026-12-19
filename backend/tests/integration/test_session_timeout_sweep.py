"""``SESSION_TIMEOUT_SWEEP`` on a real database (docs/04 §5.4, docs/08 §2 step 8, #513): a session
whose process is gone ends with SESSION_TIMEOUT and its payment is decided, and one that a
customer or a runner may still move is left alone."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import func, select, text, update

from delphi.guardian import service
from delphi.guardian.api import SweepConfig, register_guardian_jobs
from delphi.guardian.runner import AnswerBoard, SessionRunner
from delphi.guardian.service import (
    Decided,
    GuardianService,
    IssuedProbe,
    _Postponed,
    _take_abandoned,
)
from delphi.guardian.store import (
    GuardianSessionRecord,
    Runner,
    SessionMode,
    SessionStatus,
    TerminalReason,
    create_session,
    get_session,
)
from delphi.guardian.tables import guardian_sessions
from delphi.platform.jobs import JobContext, JobQueue, JobRegistry, JobType, Lane, enqueue
from delphi.platform.locks import AUDIT_LOCK_KEY, CHASE_WRITE_LOCK_KEY, OUTBOX_LOCK_KEY
from delphi.platform.scheduler import Scheduler

from ._db import pending_on_advisory_lock
from .test_guardian_active import KAMALA_PASSIVE, KAMALA_PRIOR, _pending, _planning, story_prior
from .test_guardian_active import _run as _probe_run
from .test_guardian_runner import SilentCustomer
from .test_guardian_service import CLEAN, GENUINE, Env, FixedPrior, make_env

CONFIG = SweepConfig(grace=timedelta(seconds=60), max_per_run=200, statement_timeout_ms=5_000)
MAX = timedelta(seconds=900)  # kb guardrails.session_max_duration_s
OVERDUE = MAX + CONFIG.grace + timedelta(seconds=1)


@pytest.fixture
def env(create_database: Callable[[], str]) -> Iterator[Env]:
    yield from make_env(create_database)


def _registry(env: Env, config: SweepConfig = CONFIG) -> JobRegistry:
    registry = JobRegistry()
    register_guardian_jobs(registry, sessions=env.sessions, clock=env.clock, config=config)
    return registry


def _sweep(env: Env, config: SweepConfig = CONFIG) -> dict[str, Any]:
    """One run, as the worker does it: the job is queued, claimed and handled."""
    registry = _registry(env, config)
    with env.sessions.begin() as s:
        enqueue(s, env.clock, JobType.SESSION_TIMEOUT_SWEEP, idempotency_key=f"test:{uuid4()}")
    queue = JobQueue(env.sessions, env.clock)
    job = queue.claim("w", registry.types(Lane.DEFAULT))
    assert job is not None
    result = registry.handlers[job.type](JobContext(job=job, queue=queue, worker_id="w"))
    assert result is not None
    return dict(result)


def _session(env: Env, session_id: UUID) -> GuardianSessionRecord:
    with env.sessions() as s:
        found = get_session(s, session_id)
    assert found is not None
    return found


def _issued(svc: GuardianService, env: Env, session_id: UUID, key: str) -> IssuedProbe:
    issued = svc.issue(_pending(env, session_id, key))
    assert isinstance(issued, IssuedProbe)
    return issued


def test_an_abandoned_session_ends_and_its_payment_is_decided(env: Env) -> None:
    """The reproduction of #513: the runner dies while the customer has the question, and
    nothing starts it again. The scheduler now queues the sweep, and the sweep ends it."""
    payment = env.payment(480_000)

    async def die() -> UUID:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        silent = SilentCustomer()
        runner = SessionRunner(
            service, silent, AnswerBoard(), env.sessions, env.clock, runner=Runner.API
        )
        created = await runner.submit(payment, mode=SessionMode.LIVE)
        await asyncio.wait_for(silent.issued.get(), 60)
        await runner.shutdown()
        return created.id

    session_id = asyncio.run(die())
    before = _session(env, session_id)
    assert before.status is SessionStatus.AWAITING_CUSTOMER
    env.clock.advance(OVERDUE)
    Scheduler(env.sessions, env.clock, _registry(env)).tick()
    assert env.count("SELECT count(*) FROM delphi.jobs WHERE type = 'SESSION_TIMEOUT_SWEEP'") == 1

    assert _sweep(env) == {"found": 1, "ended": 1}
    after = _session(env, session_id)
    assert after.status is SessionStatus.DECIDED
    assert after.terminal_reason is TerminalReason.SESSION_TIMEOUT
    assert after.posterior == before.posterior  # a question nobody answered changes no belief
    assert after.decision in {"HOLD_FOR_REVIEW", "PROTECTIVE_HOLD"} and after.case_id is not None
    assert env.payment_row(payment).status == "HELD"
    assert (
        env.count(
            "SELECT count(*) FROM delphi.probe_runs WHERE session_id = :s"
            " AND status IN ('PENDING', 'AWAITING_CUSTOMER')",
            s=session_id,
        )
        == 0
    )
    assert _sweep(env) == {"found": 0, "ended": 0}  # a finished session is not touched again


def test_the_sweep_decides_what_the_sessions_own_runner_would_have(env: Env) -> None:
    """A step-up nobody answered is failed first, as `timeout` does, then d*(belief)."""
    svc = env.service(FixedPrior(GENUINE), CLEAN, explore=False)
    driven, swept = (_planning(env, svc, env.payment(480_000)) for _ in range(2))
    runs = {s: _issued(svc, env, s, "BIOMETRIC_STEP_UP").probe_run_id for s in (driven, swept)}
    env.clock.advance(OVERDUE)
    svc.timeout(runs[driven])
    own = svc.plan(driven)
    assert isinstance(own, Decided)
    assert _sweep(env) == {"found": 1, "ended": 1}
    after = _session(env, swept)
    assert after.terminal_reason is own.session.terminal_reason is TerminalReason.SESSION_TIMEOUT
    assert (after.decision, after.posterior) == (own.session.decision, own.session.posterior)
    run = _probe_run(env, runs[swept])
    assert (run.status, run.outcome) == ("COMPLETED", "FAILED_OR_ABANDONED")


def test_a_session_within_its_timeouts_is_left_alone(env: Env) -> None:
    svc = env.service(FixedPrior(GENUINE), CLEAN, explore=False)
    session_id = _planning(env, svc, env.payment(480_000))
    env.clock.advance(MAX + CONFIG.grace)  # past its maximum, not yet past the grace
    assert _sweep(env) == {"found": 0, "ended": 0}
    # Old enough now, but its question was issued late: the customer may still answer.
    issued = _issued(svc, env, session_id, "SPELL_BREAKER_INVESTMENT")
    env.clock.advance(timedelta(seconds=issued.timeout_s) + CONFIG.grace - timedelta(seconds=1))
    assert _sweep(env) == {"found": 0, "ended": 0}
    assert _session(env, session_id).status is SessionStatus.AWAITING_CUSTOMER
    env.clock.advance(timedelta(seconds=2))
    assert _sweep(env) == {"found": 1, "ended": 1}


def test_a_cooling_off_window_is_not_cut_short_but_ends(env: Env) -> None:
    """docs/08 §2 step 7: the window (600 + 30 s) doesn't count towards the session's age, and
    one nobody closes stops counting as a window at its deadline."""
    svc = env.service(FixedPrior(GENUINE), CLEAN, explore=False)
    session_id = _planning(env, svc, env.payment(480_000))
    env.clock.advance(timedelta(seconds=400))
    issued = _issued(svc, env, session_id, "COOLING_OFF")
    window = timedelta(seconds=issued.timeout_s)
    env.clock.advance(window - timedelta(seconds=1))  # 1,029 s old, and still cooling off
    assert _sweep(env) == {"found": 0, "ended": 0}
    env.clock.advance(CONFIG.grace + timedelta(seconds=2))  # the window is over; age 461 s
    assert _sweep(env) == {"found": 0, "ended": 0}
    assert _session(env, session_id).status is SessionStatus.AWAITING_CUSTOMER
    env.clock.advance(timedelta(seconds=500))
    assert _sweep(env) == {"found": 1, "ended": 1}
    assert _session(env, session_id).terminal_reason is TerminalReason.SESSION_TIMEOUT


def test_a_cooling_off_closed_late_does_not_make_the_session_young_again(env: Env) -> None:
    """A runner resumed long after the window's deadline closes it: only the window itself is
    left out of the age, so the session is still past its maximum."""
    svc = env.service(FixedPrior(GENUINE), CLEAN, explore=False)
    session_id = _planning(env, svc, env.payment(480_000))
    env.clock.advance(timedelta(seconds=400))
    run = _issued(svc, env, session_id, "COOLING_OFF")  # 600 + 30 s
    env.clock.advance(timedelta(seconds=1_191))  # age 1,591 - 630 = 961 s
    svc.timeout(run.probe_run_id)
    assert _session(env, session_id).status is SessionStatus.PLANNING
    ended = svc.plan(session_id)
    assert isinstance(ended, Decided)
    assert ended.session.terminal_reason is TerminalReason.SESSION_TIMEOUT


def test_sessions_that_must_wait_do_not_take_the_places_of_overdue_ones(env: Env) -> None:
    svc = env.service(FixedPrior(GENUINE), CLEAN, explore=False)
    cooling = _planning(env, svc, env.payment(480_000))
    env.clock.advance(timedelta(seconds=1))
    overdue = _planning(env, svc, env.payment(480_000))
    env.clock.advance(timedelta(seconds=399))
    _issued(svc, env, cooling, "COOLING_OFF")
    env.clock.advance(timedelta(seconds=691))  # 1,091 s old, 461 s without its window
    one = SweepConfig(CONFIG.grace, 1, CONFIG.statement_timeout_ms)
    assert _sweep(env, one) == {"found": 1, "ended": 1}
    assert _session(env, overdue).status is SessionStatus.DECIDED
    assert _session(env, cooling).status is SessionStatus.AWAITING_CUSTOMER


@pytest.mark.parametrize("probe_key", ["SPELL_BREAKER_INVESTMENT", "BIOMETRIC_STEP_UP"])
def test_the_sweep_takes_the_audit_lock_before_the_outbox_lock(env: Env, probe_key: str) -> None:
    """As ``start`` does. The other way round, the two could each hold what the other needs."""
    svc = env.service(FixedPrior(GENUINE), CLEAN, explore=False)
    session_id = _planning(env, svc, env.payment(480_000))
    _issued(svc, env, session_id, probe_key)
    env.clock.advance(OVERDUE)
    swept: list[dict[str, Any]] = []
    sweep = threading.Thread(target=lambda: swept.append(_sweep(env)))
    with env.owner.begin() as conn:
        conn.execute(select(func.pg_advisory_xact_lock(AUDIT_LOCK_KEY)))
        sweep.start()
        waiting = pending_on_advisory_lock(env.owner, AUDIT_LOCK_KEY, "ExclusiveLock")
        outbox_free = conn.execute(
            select(func.pg_try_advisory_xact_lock(OUTBOX_LOCK_KEY))
        ).scalar_one()
    sweep.join(timeout=30)
    assert waiting and outbox_free
    assert swept == [{"found": 1, "ended": 1}]


def test_a_session_locked_by_a_live_step_or_a_demo_reset_waits_for_the_next_sweep(
    env: Env,
) -> None:
    svc = env.service(FixedPrior(GENUINE), CLEAN, explore=False)
    session_id = _planning(env, svc, env.payment(480_000))
    env.clock.advance(OVERDUE)
    row = select(guardian_sessions.c.id).where(guardian_sessions.c.id == session_id)
    reset = select(func.pg_advisory_xact_lock(CHASE_WRITE_LOCK_KEY))
    for held in (row.with_for_update(), reset):
        with env.owner.begin() as conn:
            conn.execute(held)
            assert _sweep(env) == {"found": 1, "ended": 0}
    assert _session(env, session_id).status is SessionStatus.PLANNING
    assert _sweep(env) == {"found": 1, "ended": 1}


def test_a_session_without_its_prior_is_held_for_review(env: Env) -> None:
    """A crash between ``start``'s two transactions: there is no belief to decide on."""
    payment = env.payment(480_000)
    with env.sessions.begin() as s:
        created = create_session(
            s,
            env.clock,
            payment_id=payment,
            mode=SessionMode.LIVE,
            runner=Runner.API,
            rng_seed=7,
        )
    env.clock.advance(OVERDUE)
    assert _sweep(env) == {"found": 1, "ended": 1}
    after = _session(env, created.id)
    assert (after.decision, after.terminal_reason) == (
        "HOLD_FOR_REVIEW",
        TerminalReason.ENGINE_ERROR,
    )
    assert env.payment_row(payment).status == "HELD"


def test_a_session_that_cannot_be_decided_takes_the_fail_safe(env: Env) -> None:
    """Its payment moved on without it, so the decision is refused every time: the session still
    ends, instead of coming back every 30 seconds, and the other sessions are swept."""
    svc = env.service(FixedPrior(GENUINE), CLEAN, explore=False)
    stuck_payment = env.payment(480_000)
    stuck, other = _planning(env, svc, stuck_payment), _planning(env, svc, env.payment(480_000))
    with env.owner.begin() as conn:
        conn.execute(
            text("UPDATE bank.payments SET status = 'CANCELLED' WHERE id = :p"),
            {"p": stuck_payment},
        )
    env.clock.advance(OVERDUE)
    assert _sweep(env) == {"found": 2, "ended": 2}
    assert _session(env, stuck).terminal_reason is TerminalReason.ENGINE_ERROR
    assert (  # an open monitor hears that it ended
        env.count(
            "SELECT count(*) FROM delphi.outbox_events WHERE entity_id = :s"
            " AND type = 'guardian.session.updated' AND payload->>'status' = 'DECIDED'",
            s=str(stuck),
        )
        == 1
    )
    assert _session(env, other).terminal_reason is TerminalReason.SESSION_TIMEOUT


def test_the_fail_safe_keeps_the_sweeps_limits(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """It must not outwait the statement timeout, nor work while a demo reset runs: either way the
    session waits for the next sweep."""
    monkeypatch.setattr(service, "log", Mock())  # rendering its tracebacks takes seconds
    svc = env.service(FixedPrior(GENUINE), CLEAN, explore=False)
    payment = env.payment(480_000)
    stuck = _planning(env, svc, payment)
    with env.owner.begin() as conn:
        conn.execute(
            text("UPDATE bank.payments SET status = 'CANCELLED' WHERE id = :p"), {"p": payment}
        )
    env.clock.advance(OVERDUE)
    swept: list[dict[str, Any]] = []
    quick = SweepConfig(CONFIG.grace, CONFIG.max_per_run, statement_timeout_ms=1_000)
    sweep = threading.Thread(target=lambda: swept.append(_sweep(env, quick)))
    with env.owner.begin() as conn:  # its last step, the audit entry, waits for this
        conn.execute(select(func.pg_advisory_xact_lock(AUDIT_LOCK_KEY)))
        sweep.start()
        sweep.join(timeout=20)
        gave_up = not sweep.is_alive()
    sweep.join(timeout=30)
    assert gave_up and swept == [{"found": 1, "ended": 0}]
    assert _session(env, stuck).status is SessionStatus.PLANNING

    def enter(s: Any) -> None:
        _take_abandoned(s, stuck, 1_000)

    with env.owner.begin() as conn:
        conn.execute(select(func.pg_advisory_xact_lock(CHASE_WRITE_LOCK_KEY)))
        with pytest.raises(_Postponed):
            svc.fail_safe(stuck, RuntimeError("the expiry failed"), enter=enter)
    assert _session(env, stuck).status is SessionStatus.PLANNING
    assert _sweep(env) == {"found": 1, "ended": 1}


def test_a_run_is_bounded_and_takes_the_oldest_first(env: Env) -> None:
    svc = env.service(FixedPrior(GENUINE), CLEAN, explore=False)
    ids = []
    for _ in range(3):
        ids.append(_planning(env, svc, env.payment(480_000)))
        env.clock.advance(timedelta(seconds=1))
    with env.owner.begin() as conn:  # the worker's sessions are swept too
        conn.execute(
            update(guardian_sessions)
            .where(guardian_sessions.c.id == ids[0])
            .values(runner=Runner.WORKER.value)
        )
    env.clock.advance(OVERDUE)
    two = SweepConfig(CONFIG.grace, 2, CONFIG.statement_timeout_ms)
    assert _sweep(env, two) == {"found": 2, "ended": 2}
    assert [_session(env, i).status is SessionStatus.DECIDED for i in ids] == [True, True, False]
    assert _sweep(env, two) == {"found": 1, "ended": 1}


def _ended_total(metric: str, **labels: str) -> float:
    """The sum of ``metric``'s ``_total`` samples whose labels include ``labels``."""
    return sum(
        sample.value
        for family in REGISTRY.collect()
        if family.name == metric
        for sample in family.samples
        if sample.name.endswith("_total") and labels.items() <= sample.labels.items()
    )


def test_the_sweep_counts_what_it_ends_and_a_runner_does_not_count_it_again(env: Env) -> None:
    """docs/20 §2 (#550): the sweep counts the session and its probe runs in the worker, where it
    runs. A session it leaves alone isn't counted, and a runner that wakes up to find the session
    swept leaves it uncounted."""
    timed_out = {"terminal_reason": TerminalReason.SESSION_TIMEOUT.value}

    async def scenario() -> tuple[float, float, float, float, int]:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        board, silent = AnswerBoard(), SilentCustomer()
        runner = SessionRunner(service, silent, board, env.sessions, env.clock, runner=Runner.API)
        created = await runner.submit(env.payment(480_000), mode=SessionMode.LIVE)
        issued = await asyncio.wait_for(silent.issued.get(), 60)
        before = (
            _ended_total("delphi_guardian_sessions", **timed_out),
            _ended_total("delphi_probe_runs"),
        )
        assert await asyncio.to_thread(_sweep, env) == {"found": 0, "ended": 0}
        alone = _ended_total("delphi_guardian_sessions", **timed_out)
        env.clock.advance(OVERDUE)
        assert await asyncio.to_thread(_sweep, env) == {"found": 1, "ended": 1}
        swept = _ended_total("delphi_guardian_sessions", **timed_out)
        runs = _ended_total("delphi_probe_runs") - before[1]
        task = runner.task(created.id)
        assert task is not None
        board.answered(issued.probe_run_id)  # the runner wakes, and finds the session decided
        ended = await asyncio.wait_for(task, 60)
        assert ended.terminal_reason is TerminalReason.SESSION_TIMEOUT
        after = _ended_total("delphi_guardian_sessions", **timed_out)
        rows = env.count(
            "SELECT count(*) FROM delphi.probe_runs WHERE session_id = :s", s=created.id
        )
        return before[0], alone, swept - before[0], after - before[0], rows - int(runs)

    before, alone, swept, after, uncounted_runs = asyncio.run(scenario())
    assert alone == before  # the session it left alone
    assert (swept, after) == (1, 1)  # counted by the sweep, and once
    assert uncounted_runs == 0  # each of its probe runs, by its final status
