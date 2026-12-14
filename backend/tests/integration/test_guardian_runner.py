"""Running Guardian sessions as asyncio tasks, and resuming them after a crash (docs/04 §5.1,
docs/08 §2, FR-GDN-14, #95), on a real database: with the steps on threads, and in a pool of
worker processes (ADR-0016, #285)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator, Mapping
from datetime import timedelta
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from delphi.guardian.channels import SimCustomerChannel
from delphi.guardian.runner import AnswerBoard, SessionRunner
from delphi.guardian.service import (
    GuardianService,
    IssuedProbe,
    NextProbe,
    PassiveClaim,
    PlanOutcome,
    PriorPort,
)
from delphi.guardian.steps import GuardianSteps, PoolSteps, ThreadSteps, install_service
from delphi.guardian.store import (
    GuardianSessionRecord,
    Runner,
    SessionMode,
    SessionStatus,
    TerminalReason,
)
from delphi.guardian.tables import probe_runs
from delphi.kb.loader import load_and_validate
from delphi.platform.clock import FixedClock
from delphi.platform.db import make_session_factory
from delphi.probes.api import PassiveResult, passive_executor
from delphi.probes.registry import CLASSIFIER_NAMES
from delphi.sim.customer import AnswerStep, SimulatedCustomer, load_timings
from delphi.sim.response_models import load_response_models

from ._db import engine_as
from .test_guardian_active import (
    KAMALA_ANSWERS,
    KAMALA_PASSIVE,
    KAMALA_PRIOR,
    signals,
    story_prior,
)
from .test_guardian_service import KB_DIR, OTP_KEY, T0, Env, fetchers, make_env

Script = Mapping[str, tuple[dict[str, Any], float, int]]


# The steps each env's API runners use: threads, or a real pool (ADR-0016 point 6, #285).
_STEPS: dict[int, PoolSteps] = {}


@pytest.fixture(params=["threads", "pool"])
def env(request: pytest.FixtureRequest, create_database: Callable[[], str]) -> Iterator[Env]:
    """Every test here runs twice: with the Guardian's steps on threads (pool size 0) and in a
    pool of two worker processes, each with its own service on the same database."""
    urls: list[str] = []

    def remembered() -> str:
        urls.append(create_database())
        return urls[0]

    for built in make_env(remembered):
        if request.param == "pool":
            _STEPS[id(built)] = PoolSteps(2, partial(install_kamala, urls[0]))
        try:
            yield built
        finally:
            steps = _STEPS.pop(id(built), None)
            if steps is not None:
                steps.shutdown()


def install_story(url: str, prior: PriorPort, outcomes: Mapping[str, str]) -> None:
    """A pool worker's service, built as ``Env.service`` builds the api's: the same database
    (as the api's role), the test's prior and passive outcomes, no exploration. Its clock stays
    at T0: the api's clock, which the tests move, times answers and deadlines."""
    app = engine_as(url, "delphi_app")
    service = GuardianService(
        make_session_factory(app),
        FixedClock(T0),
        prior,
        {k: v for k, v in fetchers(outcomes).items() if k != "_release"},
        passive_executor(threads=2),
        otp_key=OTP_KEY,
        explore=False,
    )
    install_service(lambda: service)


def install_kamala(url: str) -> None:
    install_story(url, story_prior(KAMALA_PRIOR), KAMALA_PASSIVE)


class ScriptedCustomer:
    """A channel whose customer answers from a script, through the service, then signals the
    board: the same path as the phone's probe-responses handler (docs/08 §4)."""

    def __init__(self, env: Env, service: GuardianService, board: AnswerBoard, script: Script):
        self.env, self.service, self.board, self.script = env, service, board, script
        self.asked: list[str] = []

    async def ask(self, issued: IssuedProbe) -> None:
        self.asked.append(issued.probe_key)
        answer, latency, switches = self.script[issued.probe_key]
        sig = signals(self.env, latency, switches)
        await asyncio.to_thread(self.service.respond, issued.probe_run_id, answer, sig)
        self.board.answered(issued.probe_run_id)


class SilentCustomer:
    """A channel whose customer never answers (the phone was closed)."""

    def __init__(self) -> None:
        self.issued: asyncio.Queue[IssuedProbe] = asyncio.Queue()

    async def ask(self, issued: IssuedProbe) -> None:
        await self.issued.put(issued)


def _runner(env: Env, service: GuardianService, channel: Any, board: AnswerBoard) -> SessionRunner:
    return SessionRunner(
        service,
        channel,
        board,
        env.sessions,
        env.clock,
        runner=Runner.API,
        steps=_STEPS.get(id(env)),
    )


def test_a_session_runs_to_its_decision_in_its_own_task(env: Env) -> None:
    async def scenario() -> tuple[list[str], Any]:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        board = AnswerBoard()
        customer = ScriptedCustomer(env, service, board, KAMALA_ANSWERS)
        runner = _runner(env, service, customer, board)
        created = await runner.submit(env.payment(480_000), mode=SessionMode.LIVE)
        task = runner.task(created.id)
        assert task is not None
        return customer.asked, await asyncio.wait_for(task, 60)

    asked, decided = asyncio.run(scenario())
    assert asked[:2] == ["PURPOSE_QUESTION", "SPELL_BREAKER_DIGITAL_ARREST"]
    assert decided.decision == "PROTECTIVE_HOLD"


def test_a_killed_session_task_resumes_and_completes(env: Env) -> None:
    """FR-GDN-14: kill the task while it waits for the customer, start again, finish."""
    payment = env.payment(480_000)

    async def first_life() -> tuple[UUID, IssuedProbe]:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        silent = SilentCustomer()
        runner = _runner(env, service, silent, AnswerBoard())
        created = await runner.submit(payment, mode=SessionMode.LIVE)
        issued = await asyncio.wait_for(silent.issued.get(), 60)
        await runner.shutdown()  # the api process dies here
        return created.id, issued

    session_id, waiting = asyncio.run(first_life())
    assert waiting.probe_key == "PURPOSE_QUESTION"

    async def second_life() -> tuple[list[UUID], Any]:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        board = AnswerBoard()
        customer = ScriptedCustomer(env, service, board, KAMALA_ANSWERS)
        runner = _runner(env, service, customer, board)
        resumed = await runner.resume_all()
        # the phone still shows the probe from before the restart; its answer arrives now
        answer, latency, switches = KAMALA_ANSWERS["PURPOSE_QUESTION"]
        sig = signals(env, latency, switches)
        await asyncio.to_thread(service.respond, waiting.probe_run_id, answer, sig)
        board.answered(waiting.probe_run_id)
        task = runner.task(session_id)
        assert task is not None
        return resumed, await asyncio.wait_for(task, 60)

    resumed, decided = asyncio.run(second_life())
    assert resumed == [session_id]
    assert decided.status is SessionStatus.DECIDED and decided.decision == "PROTECTIVE_HOLD"
    assert env.payment_row(payment).status == "HELD"


def test_a_probe_whose_deadline_passed_while_down_is_timed_out_on_resume(env: Env) -> None:
    payment = env.payment(480_000)

    async def first_life() -> IssuedProbe:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        silent = SilentCustomer()
        runner = _runner(env, service, silent, AnswerBoard())
        await runner.submit(payment, mode=SessionMode.LIVE)
        issued = await asyncio.wait_for(silent.issued.get(), 60)
        await runner.shutdown()
        return issued

    stale = asyncio.run(first_life())
    env.clock.advance(timedelta(seconds=stale.timeout_s + 5))  # down longer than the deadline

    async def second_life() -> Any:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        board = AnswerBoard()
        customer = ScriptedCustomer(env, service, board, KAMALA_ANSWERS)
        runner = _runner(env, service, customer, board)
        [session_id] = await runner.resume_all()
        task = runner.task(session_id)
        assert task is not None
        return customer.asked, await asyncio.wait_for(task, 60)

    asked, decided = asyncio.run(second_life())
    assert "PURPOSE_QUESTION" not in asked  # timed out, not asked again (each source runs once)
    assert decided.status is SessionStatus.DECIDED
    assert decided.terminal_reason in (TerminalReason.STOP, TerminalReason.BUDGET_EXHAUSTED)


def test_resume_after_a_crash_between_planning_and_issuing(env: Env) -> None:
    service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
    started = service.start(env.payment(480_000), mode=SessionMode.LIVE, runner=Runner.API)
    asyncio.run(service.passive(started.id))
    chosen = service.plan(started.id)  # PENDING, never issued: the process died here

    async def resume() -> tuple[list[str], Any]:
        board = AnswerBoard()
        customer = ScriptedCustomer(env, service, board, KAMALA_ANSWERS)
        runner = _runner(env, service, customer, board)
        await runner.resume_all()
        task = runner.task(started.id)
        assert task is not None
        return customer.asked, await asyncio.wait_for(task, 60)

    asked, decided = asyncio.run(resume())
    assert asked[0] == getattr(chosen, "probe_key", None)  # the same probe, not a second one
    assert decided.decision == "PROTECTIVE_HOLD"


def test_a_driver_whose_step_another_driver_took_carries_on(env: Env) -> None:
    """#428 review: two drivers can hold one session (a start failure that hands over a session
    already driven, a rolling update's overlap). The one whose issue is refused because the
    other issued and the customer answered first re-reads and carries on; it never decides
    ENGINE_ERROR for a session that is still going."""
    service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
    started = service.start(env.payment(480_000), mode=SessionMode.LIVE, runner=Runner.API)
    asyncio.run(service.passive(started.id))
    real_issue = service.issue
    rival: list[str] = []

    def raced_issue(probe_run_id: UUID) -> Any:
        service.issue = real_issue  # type: ignore[method-assign]
        other = real_issue(probe_run_id)  # the other driver issues it first...
        assert isinstance(other, IssuedProbe)
        answer, latency, switches = KAMALA_ANSWERS[other.probe_key]
        service.respond(probe_run_id, answer, signals(env, latency, switches))  # ...answered
        rival.append(other.probe_key)
        return real_issue(probe_run_id)  # refused: the run is no longer PENDING

    service.issue = raced_issue  # type: ignore[method-assign]

    async def drive() -> tuple[list[str], Any]:
        board = AnswerBoard()
        customer = ScriptedCustomer(env, service, board, KAMALA_ANSWERS)
        runner = _runner(env, service, customer, board)
        await runner.resume_all()
        task = runner.task(started.id)
        assert task is not None
        return customer.asked, await asyncio.wait_for(task, 60)

    asked, decided = asyncio.run(drive())
    assert rival == ["PURPOSE_QUESTION"]
    assert "PURPOSE_QUESTION" not in asked  # answered through the other driver, not again
    assert decided.terminal_reason is not TerminalReason.ENGINE_ERROR
    assert decided.decision == "PROTECTIVE_HOLD"


class _ClaimTogether:
    """The real steps (threads or the pool), except that a driver's first passive claim waits
    until the other driver has claimed too, so both claims are taken before either applies."""

    def __init__(self, inner: GuardianSteps, barrier: asyncio.Barrier, claims: list[Any]):
        self.inner, self.barrier, self.claims = inner, barrier, claims
        self.waited = False

    async def start(
        self, payment_id: UUID, *, mode: SessionMode, runner: Runner
    ) -> GuardianSessionRecord:
        return await self.inner.start(payment_id, mode=mode, runner=runner)

    async def complete_start(self, session_id: UUID) -> GuardianSessionRecord:
        return await self.inner.complete_start(session_id)

    async def plan(self, session_id: UUID) -> PlanOutcome:
        return await self.inner.plan(session_id)

    async def claim_passive(self, session_id: UUID) -> GuardianSessionRecord | PassiveClaim:
        claimed = await self.inner.claim_passive(session_id)
        if not self.waited:
            self.waited = True
            self.claims.append(claimed)
            await asyncio.wait_for(self.barrier.wait(), 60)
        return claimed

    async def apply_passive(
        self, session_id: UUID, probing_version: int, results: tuple[PassiveResult, ...]
    ) -> GuardianSessionRecord:
        return await self.inner.apply_passive(session_id, probing_version, results)

    def shutdown(self) -> None:
        self.inner.shutdown()


def test_two_drivers_overlapping_from_the_passive_phase_reach_one_decision(env: Env) -> None:
    """#428 review: two drivers (two api processes in a rolling update's overlap) drive the
    same session at once from CREATED, and both claim its passive phase before either applies
    (each claim bumps the version). The session still makes progress, is decided once, and its
    passive probes are applied once."""
    started = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False).start(
        env.payment(480_000), mode=SessionMode.LIVE, runner=Runner.API
    )
    claims: list[Any] = []

    async def both() -> list[Any]:
        board = AnswerBoard()  # the answer reaches both: one database, one phone
        barrier = asyncio.Barrier(2)
        runners = []
        for _ in range(2):
            service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
            customer = ScriptedCustomer(env, service, board, KAMALA_ANSWERS)
            inner = _STEPS.get(id(env)) or ThreadSteps(service)
            runners.append(
                SessionRunner(
                    service,
                    customer,
                    board,
                    env.sessions,
                    env.clock,
                    runner=Runner.API,
                    steps=_ClaimTogether(inner, barrier, claims),
                )
            )
        return await asyncio.wait_for(
            asyncio.gather(*(r.drive(started.id, recover=True) for r in runners)), 120
        )

    ends = asyncio.run(both())
    assert len(claims) == 2 and all(isinstance(c, PassiveClaim) for c in claims)
    assert claims[0].probing.version != claims[1].probing.version  # two claims, overlapping
    assert [e.decision for e in ends] == ["PROTECTIVE_HOLD"] * 2
    assert ends[0].terminal_reason is ends[1].terminal_reason
    assert ends[0].terminal_reason is not TerminalReason.ENGINE_ERROR
    with env.sessions() as s:
        keys = list(
            s.execute(
                select(probe_runs.c.probe_key).where(
                    probe_runs.c.session_id == started.id, probe_runs.c.mode == "PASSIVE"
                )
            ).scalars()
        )
    assert keys and len(keys) == len(set(keys))  # one apply, not one per driver


def test_a_driver_that_missed_the_next_probe_being_issued_waits_for_it(env: Env) -> None:
    """#428 review: a driver reads no waiting run (the last one just completed), and before it
    reads the session another driver issues the next probe, so the session is AWAITING_CUSTOMER
    again. The driver re-reads and waits for that probe; it never takes it for a bug and holds
    the payment ENGINE_ERROR."""
    service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
    started = service.start(env.payment(480_000), mode=SessionMode.LIVE, runner=Runner.API)
    asyncio.run(service.passive(started.id))
    chosen = service.plan(started.id)
    assert isinstance(chosen, NextProbe)
    issued = service.issue(chosen.probe_run_id)  # the other driver's probe
    assert isinstance(issued, IssuedProbe)
    reads: list[Any] = []
    reread = threading.Event()

    async def drive() -> Any:
        board = AnswerBoard()
        customer = ScriptedCustomer(env, service, board, KAMALA_ANSWERS)
        runner = _runner(env, service, customer, board)
        real_awaited = runner._awaited

        def awaited(session_id: UUID) -> Any:
            found = None if not reads else real_awaited(session_id)  # the first read missed it
            reads.append(found)
            if len(reads) == 2:
                reread.set()  # the driver has read again after the miss: now the answer
            return found

        runner._awaited = awaited  # type: ignore[method-assign]

        async def answer() -> None:  # the customer answers the other driver's probe
            assert await asyncio.to_thread(reread.wait, 60)
            reply, latency, switches = KAMALA_ANSWERS[issued.probe_key]
            sig = signals(env, latency, switches)
            await asyncio.to_thread(service.respond, issued.probe_run_id, reply, sig)
            board.answered(issued.probe_run_id)

        answering = asyncio.create_task(answer())
        decided = await asyncio.wait_for(runner.drive(started.id), 60)
        await answering
        return decided

    decided = asyncio.run(drive())
    assert reads[:2] == [None, (issued.probe_run_id, reads[1][1])]  # missed, then found it
    assert decided.terminal_reason is not TerminalReason.ENGINE_ERROR
    assert decided.decision == "PROTECTIVE_HOLD"


def test_the_answer_board_times_out_and_ignores_strays() -> None:
    async def scenario() -> tuple[bool, bool]:
        board = AnswerBoard()
        run = UUID(int=1)
        board.answered(UUID(int=2))  # nobody waits for it: harmless
        late = await board.wait(run, 0.01)
        loop = asyncio.get_running_loop()
        loop.call_later(0.01, board.answered, run)
        on_time = await board.wait(run, 5)
        return late, on_time

    assert asyncio.run(scenario()) == (False, True)


# ---------------------------------------------------------------- simulated customers (part 2)


def _truth(env: Env, payment: UUID, scenario: str, *, coached: bool = False) -> None:
    """The ground truth the simulated customer reads (worker only, docs/04 §5.1)."""
    instance = uuid4()
    now = env.clock.now()
    with env.owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO sim_truth.scenario_instances"
                " (id, scenario_type, hypothesis_key, params, started_at, created_at)"
                " VALUES (:i, :s, :s, '{}', :t, :t)"
            ),
            {"i": instance, "s": scenario, "t": now},
        )
        conn.execute(
            text(
                "INSERT INTO sim_truth.payment_truth"
                " (payment_id, scenario_instance_id, is_fraud, hypothesis_key, coached, created_at)"
                " VALUES (:p, :i, :f, :s, :c, :t)"
            ),
            {
                "p": payment,
                "i": instance,
                "f": scenario != "GENUINE_ROUTINE",
                "s": scenario,
                "c": coached,
                "t": now,
            },
        )


def _sim_customer(env: Env) -> SimulatedCustomer:
    kb = load_and_validate(KB_DIR, CLASSIFIER_NAMES)
    return SimulatedCustomer(
        sim_engine=env.owner,
        models=load_response_models(),
        thresholds=kb.config.classifiers,
        seed=7,
        history_start=env.clock.now() - timedelta(days=150),
    )


# The simulated customer draws its answers keyed by the payment id, so the id is fixed: with a
# random one, some runs draw a cancel during the cooling-off and the session never decides (#225).
SIM_PAYMENT = UUID("5e1f0c3a-7b2d-4c88-9a61-0d4e2f7b9c15")


def test_a_simulated_customer_answers_through_the_channel_contract(env: Env) -> None:
    payment = env.payment(480_000, payment_id=SIM_PAYMENT)
    _truth(env, payment, "APP_DIGITAL_ARREST")
    customer = _sim_customer(env)

    async def advance(seconds: float) -> None:  # the customer takes its time on the fixed clock
        env.clock.advance(timedelta(seconds=seconds))

    async def scenario() -> Any:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        board = AnswerBoard()
        channel = SimCustomerChannel(service, board, customer, env.clock, wait=advance)
        runner = SessionRunner(
            service, channel, board, env.sessions, env.clock, runner=Runner.WORKER
        )
        created = await runner.submit(payment, mode=SessionMode.AUTOPLAY)
        task = runner.task(created.id)
        assert task is not None
        return await asyncio.wait_for(task, 60)

    decided = asyncio.run(scenario())
    assert decided.status is SessionStatus.DECIDED and decided.runner is Runner.WORKER
    with env.owner.connect() as conn:
        active = conn.execute(
            select(probe_runs.c.probe_key, probe_runs.c.status, probe_runs.c.outcome).where(
                probe_runs.c.session_id == decided.id, probe_runs.c.mode == "ACTIVE"
            )
        ).all()
    assert active, "the planner asked at least one active probe"
    # every probe was answered through respond (none timed out, none left open)
    assert all(r.status == "COMPLETED" and r.outcome is not None for r in active)


def test_the_simulated_customer_answers_the_same_way_every_time(env: Env) -> None:
    payment = env.payment(480_000)
    _truth(env, payment, "APP_INVESTMENT", coached=True)
    customer = _sim_customer(env)
    options = ["FAMILY_OR_FRIEND", "INVESTMENT", "RECEIVING_REFUND_OR_PRIZE"]

    def ask() -> list[Any]:
        return customer.answer(
            payment_id=payment,
            probe_key="PURPOSE_QUESTION",
            options=options,
            otp_code=None,
            timeout_s=60,
            at=env.clock.now(),
        )

    assert ask() == ask()  # keyed by payment and probe: replays answer identically
    customer.script(
        payment, {"PURPOSE_QUESTION": [AnswerStep({"option_key": "FAMILY_OR_FRIEND"}, 6.0)]}
    )
    assert ask() == [AnswerStep({"option_key": "FAMILY_OR_FRIEND"}, 6.0)]  # a persona script wins
    # A scripted cooling-off is sent when a drawn one is: just before its deadline (#473).
    timings = load_timings()
    waits = AnswerStep({"cooling_off": {"cancelled": False}}, 0)
    customer.script(payment, {"COOLING_OFF": [waits]})
    waited = customer.answer(
        payment_id=payment,
        probe_key="COOLING_OFF",
        options=(),
        otp_code=None,
        timeout_s=90,
        at=env.clock.now(),
    )
    assert waited == [
        AnswerStep({"cooling_off": {"cancelled": False}}, 90 - timings.cooling_off_slack_s)
    ]
    with pytest.raises(LookupError, match="no simulated truth"):
        customer.answer(
            payment_id=uuid4(),
            probe_key="PURPOSE_QUESTION",
            options=options,
            otp_code=None,
            timeout_s=60,
            at=env.clock.now(),
        )


def test_the_board_keeps_an_early_answer_only_for_an_expected_run() -> None:
    async def scenario() -> tuple[bool, bool, int]:
        board = AnswerBoard()
        expected, stray = UUID(int=10), UUID(int=11)
        board.expect(expected)
        board.answered(expected)  # answered before the runner started waiting: kept
        board.answered(stray)  # nobody expects it: dropped, nothing accumulates
        kept = await board.wait(expected, 0.01)
        dropped = await board.wait(stray, 0.01)
        return kept, dropped, len(board._events)

    assert asyncio.run(scenario()) == (True, False, 0)
