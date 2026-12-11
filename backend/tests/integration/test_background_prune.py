"""BACKGROUND_PRUNE on a seeded bank (docs/14 §8, docs/17 §6, #379): an old background session's
detail goes, children first; a recent one, one the bank still needs, and a payment that is not
background stay; a run prunes at most its limit, in batches; a second run at once does nothing."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4, uuid5

import pytest
from sqlalchemy import Engine, func, select, text

from delphi.kb.model import KnowledgeBase
from delphi.kb.store import ensure_kb_v1
from delphi.platform.clock import FixedClock
from delphi.platform.db import make_session_factory
from delphi.platform.jobs import JobQueue, JobRegistry, JobType, QueueConfig, enqueue
from delphi.platform.locks import BACKGROUND_PRUNE_LOCK_KEY
from delphi.platform.worker import run_job
from delphi.sim.background import BACKGROUND_ID_NAMESPACE, make_background_payment
from delphi.sim.bank import payments, session_telemetry
from delphi.sim.generator_config import load_generator_config
from delphi.sim.jobs import register_sim_jobs
from delphi.sim.prune import BackgroundPruneJob
from delphi.sim.response_models import load_config
from delphi.sim.rng import keyed_rng
from delphi.sim.truth import payment_truth, scenario_instances

from ._db import engine_as, upgrade

PAID = datetime(2026, 11, 8, 6, 0, tzinfo=UTC)  # after the `test` history ends
SEEDED = PAID - timedelta(hours=1)
NOW = PAID + timedelta(days=200)
RETENTION = timedelta(days=90)
OLD = NOW - RETENTION - timedelta(days=1)
RECENT = NOW - timedelta(days=1)
WORKER = "worker-1"
MAX_DRAWS = 400


@dataclass(frozen=True, slots=True)
class Bank:
    owner: Engine
    sim: Engine
    kb_version_id: int


@pytest.fixture(scope="module")
def bank(create_database: Callable[[], str], kb: KnowledgeBase) -> Iterator[Bank]:
    """A migrated bank holding the `test` dataset with its personas, and KB v1."""
    url = create_database()
    upgrade(url)
    owner, sim, app = engine_as(url), engine_as(url, "delphi_sim"), engine_as(url, "delphi_app")
    clock = FixedClock(SEEDED)
    with make_session_factory(owner).begin() as s:
        version = ensure_kb_v1(s, clock, kb)
    assert version is not None
    sessions = make_session_factory(app)
    queue = JobQueue(sessions, clock, QueueConfig())
    registry = JobRegistry()
    register_sim_jobs(registry, sim_engine=sim, clock=clock, kb=kb)
    with sessions.begin() as s:
        enqueue(
            s,
            clock,
            JobType.GENERATE_DATASET,
            idempotency_key="seed",
            params={"profile": "test", "personas": True},
        )
    job = queue.claim(WORKER, frozenset({JobType.GENERATE_DATASET}))
    assert job is not None
    run_job(queue, registry, job, WORKER)
    yield Bank(owner, sim, version)
    for engine in (owner, sim, app):
        engine.dispose()


def _background(bank: Bank, kb: KnowledgeBase, key: str, n: int) -> list[UUID]:
    """``n`` background payments (docs/14 §8 step 2), each with a decided AUTOPLAY session on
    the worker's runner, a probe run and a shadow evaluation, decided at ``OLD``."""
    config, models = load_generator_config(), load_config()
    rng = keyed_rng(1, "prune-test", key)
    made: list[UUID] = []
    with bank.sim.begin() as conn:
        for draw in range(MAX_DRAWS):
            payment = make_background_payment(
                conn,
                rng,
                payment_id=uuid5(BACKGROUND_ID_NAMESPACE, f"prune:{key}:{draw}"),
                at=PAID,
                config=config,
                targets=models.telemetry_targets,
                thresholds=kb.config.classifiers,
                coached_share=models.coached_victims.share,
            )
            if payment is not None:
                made.append(payment.payment_id)
            if len(made) == n:
                break
    assert len(made) == n
    with bank.owner.begin() as conn:
        for payment_id in made:
            _decide(conn, bank.kb_version_id, payment_id)
    return made


def _decide(conn: Any, kb_version_id: int, payment_id: UUID) -> None:
    session_id = uuid4()
    conn.execute(
        text(
            "INSERT INTO delphi.guardian_sessions (id, payment_id, status, decision,"
            " terminal_reason, kb_version_id, mode, runner, rng_seed, started_at, decided_at)"
            " VALUES (:id, :p, 'DECIDED', 'RELEASE', 'STOP', :kb, 'AUTOPLAY', 'WORKER', 1,"
            " :at, :at)"
        ),
        {"id": session_id, "p": payment_id, "kb": kb_version_id, "at": OLD},
    )
    conn.execute(
        text(
            "INSERT INTO delphi.probe_runs (id, session_id, seq, probe_key, mode, status,"
            " started_at) VALUES (:id, :s, 1, 'DEVICE_POSTURE', 'PASSIVE', 'PENDING', :at)"
        ),
        {"id": uuid4(), "s": session_id, "at": OLD},
    )
    conn.execute(
        text(
            "INSERT INTO delphi.shadow_evaluations (kb_version_id, subject_type, subject_id,"
            " posterior, decision, agrees, at)"
            " VALUES (:kb, 'GUARDIAN_SESSION', :s, '{}', 'RELEASE', true, :at)"
        ),
        {"kb": kb_version_id, "s": session_id, "at": OLD},
    )


def _detail(bank: Bank, payment_id: UUID) -> dict[str, int]:
    """How many of each row the payment's background session has."""
    with bank.owner.connect() as conn:
        session = conn.execute(
            text("SELECT id FROM delphi.guardian_sessions WHERE payment_id = :p"),
            {"p": payment_id},
        ).scalar_one_or_none()

        def count(sql: str, **params: Any) -> int:
            return int(conn.execute(text(sql), params).scalar_one())

        return {
            "payment": count("SELECT count(*) FROM bank.payments WHERE id = :p", p=payment_id),
            "session": 0 if session is None else 1,
            "probe_runs": count(
                "SELECT count(*) FROM delphi.probe_runs WHERE session_id = :s", s=session
            ),
            "shadow": count(
                "SELECT count(*) FROM delphi.shadow_evaluations WHERE subject_id = :s", s=session
            ),
            "telemetry": int(
                conn.execute(
                    select(func.count()).where(session_telemetry.c.payment_id == payment_id)
                ).scalar_one()
            ),
            "truth": int(
                conn.execute(
                    select(func.count()).where(payment_truth.c.payment_id == payment_id)
                ).scalar_one()
            ),
        }


KEPT = {"payment": 1, "session": 1, "probe_runs": 1, "shadow": 1, "telemetry": 1, "truth": 1}
PRUNED = {"payment": 1, "session": 0, "probe_runs": 0, "shadow": 0, "telemetry": 0, "truth": 0}


def _job(bank: Bank, *, batch: int = 500, max_per_run: int = 10_000) -> BackgroundPruneJob:
    return BackgroundPruneJob(
        sim_engine=bank.sim,
        clock=FixedClock(NOW),
        retention=RETENTION,
        batch=batch,
        max_per_run=max_per_run,
        statement_timeout_ms=30_000,
    )


def test_old_background_detail_goes_and_everything_else_stays(
    bank: Bank, kb: KnowledgeBase
) -> None:
    old, recent, labelled, complained, story = _background(bank, kb, "kinds", 5)
    instance = _instance(bank, old)
    with bank.owner.begin() as conn:
        conn.execute(
            text("UPDATE delphi.guardian_sessions SET decided_at = :at WHERE payment_id = :p"),
            {"at": RECENT, "p": recent},
        )
        conn.execute(
            text(
                "INSERT INTO delphi.labels (id, subject_type, subject_id, hypothesis_key,"
                " label_source, known_at) VALUES (:id, 'PAYMENT', :p, 'GENUINE',"
                " 'NO_COMPLAINT_60D', :at)"
            ),
            {"id": uuid4(), "p": labelled, "at": OLD},
        )
        conn.execute(
            text(
                "INSERT INTO bank.complaints (id, reported_at, victim_customer_id, channel,"
                " category, payment_ids) SELECT :id, :at, a.customer_id, 'NCRP_1930',"
                " 'UNAUTHORISED_TRANSACTION', ARRAY[p.id] FROM bank.payments p JOIN bank.accounts a"
                " ON a.id = p.payer_account_id WHERE p.id = :p"
            ),
            {"id": uuid4(), "p": complained, "at": OLD},
        )
        # A payment a story or a persona made: its scenario instance is not background.
        conn.execute(
            text(
                "UPDATE sim_truth.scenario_instances SET params = '{}' WHERE id ="
                " (SELECT scenario_instance_id FROM sim_truth.payment_truth WHERE payment_id = :p)"
            ),
            {"p": story},
        )

    result = _job(bank)(_ctx())

    assert result["sessions"] >= 1
    assert _detail(bank, old) == PRUNED
    with bank.owner.connect() as conn:
        assert (
            conn.execute(
                select(func.count()).where(scenario_instances.c.id == instance)
            ).scalar_one()
            == 0
        )
        status = conn.execute(select(payments.c.status).where(payments.c.id == old)).scalar_one()
    assert status == "PENDING_GUARDIAN"  # the payment itself is the bank's: it stays as it was
    for kept in (recent, labelled, complained, story):
        assert _detail(bank, kept) == KEPT, kept


def test_a_run_prunes_at_most_its_limit_in_batches(bank: Bank, kb: KnowledgeBase) -> None:
    _job(bank)(_ctx())  # nothing older is left from another test
    made = _background(bank, kb, "limit", 7)

    first = _job(bank, batch=2, max_per_run=5)(_ctx())
    assert (first["sessions"], first["batches"]) == (5, 3)  # 2 + 2 + 1
    assert first["shadow_evaluations"] == first["telemetry"] == first["truth"] == 5
    assert sum(_detail(bank, p)["session"] for p in made) == 2

    second = _job(bank, batch=2, max_per_run=5)(_ctx())
    assert second["sessions"] == 2
    assert all(_detail(bank, p) == PRUNED for p in made)
    assert _job(bank)(_ctx())["sessions"] == 0


def test_a_run_that_finds_another_does_nothing(bank: Bank, kb: KnowledgeBase) -> None:
    made = _background(bank, kb, "locked", 1)
    with bank.owner.connect() as other:
        held = other.begin()
        assert other.execute(
            select(func.pg_try_advisory_xact_lock(BACKGROUND_PRUNE_LOCK_KEY))
        ).scalar_one()
        result = _job(bank)(_ctx())
        held.rollback()
    assert "skipped" in result and result["sessions"] == 0
    assert _detail(bank, made[0]) == KEPT
    assert _job(bank)(_ctx())["sessions"] == 1


def _instance(bank: Bank, payment_id: UUID) -> UUID:
    with bank.owner.connect() as conn:
        found: UUID = conn.execute(
            select(payment_truth.c.scenario_instance_id).where(
                payment_truth.c.payment_id == payment_id
            )
        ).scalar_one()
    return found


def _ctx() -> Any:
    """The job reads nothing from its context."""
    return None
