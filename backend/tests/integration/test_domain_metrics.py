"""The Guardian, case and KB metrics on a real database (docs/20 §2, #526). The Guardian's are
checked with its steps on threads and in a pool of processes (ADR-0016): they must reach the
registry of the process that serves ``/metrics``."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import timedelta
from typing import Any

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import text

from delphi import cli
from delphi.guardian.runner import AnswerBoard, SessionRunner
from delphi.guardian.store import Runner, SessionMode, TerminalReason
from delphi.kb.store import active_version_id
from delphi.navigator.api import sample_case_gauges
from delphi.platform.settings import Settings
from delphi.platform.worker import GaugeSampler

from .test_cases import Env as CaseEnv
from .test_cases import _held_case
from .test_cases import env as case_env  # noqa: F401 - pytest fixture
from .test_guardian_active import KAMALA_ANSWERS, KAMALA_PASSIVE, KAMALA_PRIOR, story_prior
from .test_guardian_runner import ScriptedCustomer, SilentCustomer, _runner, env  # noqa: F401
from .test_guardian_service import CLEAN, GENUINE, GENUINE_SURE, Env, FixedPrior


def _value(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_a_session_is_measured_in_the_process_that_serves_metrics(env: Env) -> None:  # noqa: F811
    ended = {"decision": "PROTECTIVE_HOLD"}
    reasons = [r.value for r in TerminalReason]

    def sessions() -> float:
        return sum(
            _value("delphi_guardian_sessions_total", terminal_reason=r, **ended) for r in reasons
        )

    def runs(key: str, status: str) -> float:
        return _value("delphi_probe_runs_total", probe_key=key, status=status)

    asked = ("PURPOSE_QUESTION", "SPELL_BREAKER_DIGITAL_ARREST")
    before = (
        sessions(),
        [runs(k, "COMPLETED") for k in asked],
        runs("CALL_STATUS", "COMPLETED"),
        _value("delphi_guardian_planner_seconds_count"),
        _value("delphi_guardian_planner_seconds_sum"),
        _value("delphi_guardian_passive_phase_seconds_count"),
    )

    async def scenario() -> list[str]:
        service = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        board = AnswerBoard()
        customer = ScriptedCustomer(env, service, board, KAMALA_ANSWERS)
        runner = _runner(env, service, customer, board)
        created = await runner.submit(env.payment(480_000), mode=SessionMode.LIVE)
        task = runner.task(created.id)
        assert task is not None
        await asyncio.wait_for(task, 60)
        return customer.asked

    questions = asyncio.run(scenario())
    assert sessions() == before[0] + 1
    assert [runs(k, "COMPLETED") for k in asked] == [n + 1 for n in before[1]]
    assert runs("CALL_STATUS", "COMPLETED") == before[2] + 1  # a passive probe's run
    # One planning step per question, and the one that stopped.
    planned = _value("delphi_guardian_planner_seconds_count") - before[3]
    assert planned == len(questions) + 1
    assert _value("delphi_guardian_planner_seconds_sum") > before[4]
    assert _value("delphi_guardian_passive_phase_seconds_count") == before[5] + 1


def test_a_fast_path_and_a_cancelled_session_are_counted(env: Env) -> None:  # noqa: F811
    fast = {"decision": "RELEASE", "terminal_reason": TerminalReason.FAST_PATH.value}
    cancelled = {"decision": "NONE", "terminal_reason": TerminalReason.CUSTOMER_CANCELLED.value}
    name = "delphi_guardian_sessions_total"
    before = (_value(name, **fast), _value(name, **cancelled))

    async def scenario() -> None:
        # On threads: the pool's own service has the other story's prior.
        sure = env.service(FixedPrior(GENUINE_SURE, p_mule=None), CLEAN, explore=False)
        quick = SessionRunner(
            sure, SilentCustomer(), AnswerBoard(), env.sessions, env.clock, runner=Runner.API
        )
        await quick.submit(env.payment(2_000), mode=SessionMode.LIVE)
        doubtful = env.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
        board, silent = AnswerBoard(), SilentCustomer()
        runner = _runner(env, doubtful, silent, board)
        created = await runner.submit(env.payment(480_000), mode=SessionMode.LIVE)
        issued = await asyncio.wait_for(silent.issued.get(), 60)
        task = runner.task(created.id)
        assert task is not None
        await asyncio.to_thread(doubtful.cancel, created.id)
        board.answered(issued.probe_run_id)  # as the cancel route signals it
        await asyncio.wait_for(task, 60)

    asyncio.run(scenario())
    assert (_value(name, **fast), _value(name, **cancelled)) == (before[0] + 1, before[1] + 1)


def _sampler(e: CaseEnv) -> GaugeSampler:
    return GaugeSampler(
        e.sessions, e.clock, sample_case_gauges, interval_s=60, statement_timeout_ms=2_000
    )


def test_the_planner_is_timed_without_the_reads_before_it(
    env: Env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = env.service(FixedPrior(GENUINE), CLEAN, explore=False)
    record = service.start(env.payment(480_000), mode=SessionMode.LIVE, runner=Runner.API)
    asyncio.run(service.passive(record.id))
    read = service._facts

    def slow(*args: Any, **kwargs: Any) -> Any:
        time.sleep(1.0)  # a slow database
        return read(*args, **kwargs)

    monkeypatch.setattr(service, "_facts", slow)
    step = service.plan(record.id)
    assert step.planner_s is not None and step.planner_s < 1.0


def test_the_case_gauges_follow_the_queue(case_env: CaseEnv) -> None:  # noqa: F811
    def gauges() -> tuple[float, float, float]:
        return (
            _value("delphi_cases_open", type="PAYMENT_HOLD", protocol="COERCION"),
            _value("delphi_cases_open", type="PAYMENT_HOLD", protocol="STANDARD"),
            _value("delphi_case_sla_breached", type="PAYMENT_HOLD"),
        )

    sample = _sampler(case_env)
    case = _held_case(case_env)
    _held_case(case_env)
    _held_case(case_env, "HOLD_FOR_REVIEW")
    sample()
    assert gauges() == (2, 1, 0)
    for kind, protocol in (("ACCOUNT_REVIEW", "STANDARD"), ("ACCOUNT_REVIEW", "COERCION")):
        labels = {"type": kind, "protocol": protocol}
        assert REGISTRY.get_sample_value("delphi_cases_open", labels) == 0  # a series, not a gap
    with case_env.owner.begin() as conn:
        conn.execute(
            text(
                "UPDATE delphi.cases SET status = 'DISPOSED', disposition = 'RELEASE',"
                " disposition_confidence = 4, disposed_at = :t WHERE id = :c"
            ),
            {"t": case.opened_at, "c": case.id},
        )
    case_env.clock.advance(timedelta(days=30))
    sample()
    assert gauges() == (1, 1, 2)  # the disposed case counts in neither


def test_a_sample_is_bounded_and_its_failure_is_harmless(
    case_env: CaseEnv,  # noqa: F811
) -> None:
    calls: list[str] = []

    def sample(session: Any, _now: Any) -> None:
        calls.append(session.execute(text("SHOW statement_timeout")).scalar_one())
        raise RuntimeError("the database is down")

    stop = threading.Event()
    sampler = GaugeSampler(
        case_env.sessions, case_env.clock, sample, interval_s=60, statement_timeout_ms=2_000
    )
    loop = threading.Thread(target=sampler.run, args=(stop,))
    loop.start()
    deadline = time.monotonic() + 30
    while not calls and time.monotonic() < deadline:
        time.sleep(0.02)
    stop.set()  # the failure was logged and the loop went on to wait for its next interval
    loop.join(timeout=30)
    assert not loop.is_alive() and calls == ["2s"]


def _worker_sampler(e: CaseEnv) -> GaugeSampler:
    class _Platform:
        sessions, clock = e.sessions, e.clock
        settings = Settings(database_url="postgresql://unused/db")

    return cli.gauge_sampler(_Platform())  # type: ignore[arg-type]


def test_the_worker_samples_the_active_kb(case_env: CaseEnv) -> None:  # noqa: F811
    _worker_sampler(case_env)()
    with case_env.sessions() as s:
        assert _value("delphi_kb_active_version") == active_version_id(s)


def test_a_sample_that_fails_halfway_changes_no_gauge(
    case_env: CaseEnv,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = _worker_sampler(case_env)
    labels = {"type": "PAYMENT_HOLD", "protocol": "COERCION"}
    sample()
    before = _value("delphi_cases_open", **labels)
    _held_case(case_env)

    def fail(_session: Any) -> int:
        raise RuntimeError("the read of the KB version timed out")

    with monkeypatch.context() as m:
        m.setattr(cli, "active_version_id", fail)
        sample()  # its read of the cases had succeeded
    assert _value("delphi_cases_open", **labels) == before
    sample()
    assert _value("delphi_cases_open", **labels) == before + 1
