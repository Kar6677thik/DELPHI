"""Background live payments on a seeded bank (docs/14 §8 step 2, #101): each is a pending
payment with its telemetry and ground truth, paid as its scenario pays, never by a persona."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid5

import pytest
from sqlalchemy import Connection, Engine, Row, Table, func, select

from delphi.kb.model import KnowledgeBase
from delphi.platform.clock import FixedClock
from delphi.platform.db import make_session_factory
from delphi.platform.jobs import JobQueue, JobRegistry, JobType, QueueConfig, enqueue
from delphi.platform.worker import run_job
from delphi.sim import background
from delphi.sim.background import (
    BACKGROUND_ID_NAMESPACE,
    LIVE_ORIGIN,
    BackgroundPayment,
    make_background_payment,
)
from delphi.sim.bank import (
    accounts,
    customers,
    devices,
    login_events,
    payees,
    payments,
    session_telemetry,
)
from delphi.sim.generator_config import load_generator_config
from delphi.sim.jobs import register_sim_jobs
from delphi.sim.response_models import load_config
from delphi.sim.rng import keyed_rng
from delphi.sim.scenarios import ScenarioType
from delphi.sim.truth import account_truth, payment_truth

from ._db import engine_as, upgrade

T0 = datetime(2026, 11, 8, 6, 0, tzinfo=UTC)  # after the `test` history ends
# Seeded an hour before the payments: room for an ATO's payee lead and its login lead after
# the seed's marker, which the demo reset deletes back to.
SEEDED = T0 - timedelta(hours=1)
WORKER = "worker-1"
DRAWS = 40


@pytest.fixture(scope="module")
def sim(create_database: Callable[[], str], kb: KnowledgeBase) -> Iterator[Engine]:
    """A migrated bank holding the `test` dataset with its personas; the ``delphi_sim`` engine."""
    url = create_database()
    upgrade(url)
    sim_engine, app = engine_as(url, "delphi_sim"), engine_as(url, "delphi_app")
    clock = FixedClock(SEEDED)
    sessions = make_session_factory(app)
    queue = JobQueue(sessions, clock, QueueConfig())
    registry = JobRegistry()
    register_sim_jobs(registry, sim_engine=sim_engine, clock=clock, kb=kb)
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
    yield sim_engine
    sim_engine.dispose()
    app.dispose()


def _make(
    sim: Engine, kb: KnowledgeBase, key: str, scenario: ScenarioType | None = None
) -> list[BackgroundPayment]:
    """``DRAWS`` background payments from the stream ``key``, in one transaction."""
    config = load_generator_config()
    models = load_config()
    made: list[BackgroundPayment] = []
    rng = keyed_rng(1, "background-test", key)
    with sim.begin() as conn:
        for n in range(DRAWS):
            payment = make_background_payment(
                conn,
                rng,
                payment_id=uuid5(BACKGROUND_ID_NAMESPACE, f"{key}:{n}"),
                at=T0,
                config=config,
                targets=models.telemetry_targets,
                thresholds=kb.config.classifiers,
                coached_share=models.coached_victims.share,
            )
            if payment is not None:
                made.append(payment)
    assert made
    return made


def test_each_payment_is_pending_with_telemetry_and_truth(sim: Engine, kb: KnowledgeBase) -> None:
    made = _make(sim, kb, "plain")
    with sim.connect() as conn:
        for m in made:
            row = conn.execute(select(payments).where(payments.c.id == m.payment_id)).one()
            assert (row.status, row.origin) == ("PENDING_GUARDIAN", LIVE_ORIGIN)
            assert (row.payer_account_id, row.payee_account_id) == (
                m.payer_account_id,
                m.payee_account_id,
            )
            assert row.amount_paise == m.amount_paise > 0
            # Created at the tick's clock read, as its other rows are, not at the transaction's
            # start: the demo reset deletes by it (#385).
            assert row.created_at == T0
            assert (
                conn.execute(
                    select(session_telemetry.c.created_at).where(
                        session_telemetry.c.payment_id == m.payment_id
                    )
                ).scalar_one()
                == T0
            )
            truth = conn.execute(
                select(payment_truth).where(payment_truth.c.payment_id == m.payment_id)
            ).one()
            assert truth.is_fraud == (m.scenario is not ScenarioType.GENUINE_ROUTINE)
            # The payer is a customer of the bank, and never a persona (#64).
            persona = conn.execute(
                select(customers.c.persona_key)
                .join(accounts, accounts.c.customer_id == customers.c.id)
                .where(accounts.c.id == m.payer_account_id)
            ).scalar_one()
            assert persona is None


@pytest.mark.parametrize(
    "scenario",
    [ScenarioType.ATO, ScenarioType.APP_DIGITAL_ARREST, ScenarioType.APP_INVESTMENT],
)
def test_a_fraud_pays_a_layer_one_mule_saved_minutes_before(
    sim: Engine, kb: KnowledgeBase, scenario: ScenarioType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(background, "draw_scenario", lambda rng, config: scenario)
    made = _make(sim, kb, f"fraud-{scenario.value}")
    with sim.connect() as conn:
        for m in made:
            assert m.scenario is scenario
            layer = conn.execute(
                select(account_truth.c.layer).where(
                    account_truth.c.account_id == m.payee_account_id,
                    account_truth.c.is_mule.is_(True),
                )
            ).scalar_one()
            assert layer == 1
            customer = conn.execute(
                select(accounts.c.customer_id).where(accounts.c.id == m.payer_account_id)
            ).scalar_one()
            # A mule the payer had not saved: saved now, minutes before, as a family payee.
            saved = conn.execute(
                select(payees.c.added_at, payees.c.label).where(
                    payees.c.customer_id == customer, payees.c.account_id == m.payee_account_id
                )
            ).one()
            assert T0 - timedelta(minutes=30) <= saved.added_at < T0
            assert re.fullmatch(r"Family \d+", saved.label)
            device = conn.execute(
                select(devices.c.first_seen_at)
                .join(payments, payments.c.device_id == devices.c.id)
                .where(payments.c.id == m.payment_id)
            ).scalar_one()
            login = _login(conn, m)
            if scenario is ScenarioType.ATO:
                # The attacker's new phone, first seen at its login, before the mule is saved.
                assert device == login.at < saved.added_at
            truth = conn.execute(
                select(payment_truth.c.hypothesis_key, payment_truth.c.coached).where(
                    payment_truth.c.payment_id == m.payment_id
                )
            ).one()
            assert truth.hypothesis_key == scenario.value
            if scenario is ScenarioType.ATO:
                assert not truth.coached


def _login(conn: Connection, m: BackgroundPayment) -> Row[Any]:
    """The payment's session login (docs/14 §4): from the payment's device, before it."""
    login = conn.execute(
        select(login_events).where(
            login_events.c.id == uuid5(BACKGROUND_ID_NAMESPACE, f"{m.payment_id}:login")
        )
    ).one()
    paid = conn.execute(select(payments).where(payments.c.id == m.payment_id)).one()
    assert login.device_id == paid.device_id
    assert login.at < T0
    home = conn.execute(
        select(customers.c.home_city)
        .join(accounts, accounts.c.customer_id == customers.c.id)
        .where(accounts.c.id == m.payer_account_id)
    ).scalar_one()
    # An attacker logs in from another city; everyone else from home.
    assert (login.city != home) == (m.scenario is ScenarioType.ATO)
    return login


def test_every_session_starts_with_a_login(sim: Engine, kb: KnowledgeBase) -> None:
    made = _make(sim, kb, "logins")
    with sim.connect() as conn:
        for m in made:
            _login(conn, m)


def test_a_skipped_draw_writes_nothing(
    sim: Engine, kb: KnowledgeBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fraud draw with no device to pay from makes no payment, and saves no payee (#379)."""
    monkeypatch.setattr(
        background, "draw_scenario", lambda rng, config: ScenarioType.APP_DIGITAL_ARREST
    )
    monkeypatch.setattr(background, "_newest_device", lambda conn, customer_id, at: None)
    config, models = load_generator_config(), load_config()
    with sim.begin() as conn:
        before = [_count(conn, t) for t in (payees, devices, login_events, payments)]
        made = make_background_payment(
            conn,
            keyed_rng(1, "background-test", "skipped"),
            payment_id=uuid5(BACKGROUND_ID_NAMESPACE, "skipped"),
            at=T0,
            config=config,
            targets=models.telemetry_targets,
            thresholds=kb.config.classifiers,
            coached_share=models.coached_victims.share,
        )
        assert made is None
        assert [_count(conn, t) for t in (payees, devices, login_events, payments)] == before


def test_a_takeover_with_no_room_after_the_seed_is_not_made(
    sim: Engine, kb: KnowledgeBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#373 review: a minute after the seed's marker, an ATO's login cannot both follow the
    marker and lead its mule's saving, so the draw makes nothing and writes nothing."""
    monkeypatch.setattr(background, "draw_scenario", lambda rng, config: ScenarioType.ATO)
    config, models = load_generator_config(), load_config()
    with sim.begin() as conn:
        before = [_count(conn, t) for t in (payees, devices, login_events, payments)]
        for n in range(DRAWS):
            made = make_background_payment(
                conn,
                keyed_rng(1, "background-test", "early", str(n)),
                payment_id=uuid5(BACKGROUND_ID_NAMESPACE, f"early:{n}"),
                at=SEEDED + timedelta(minutes=1),
                config=config,
                targets=models.telemetry_targets,
                thresholds=kb.config.classifiers,
                coached_share=models.coached_victims.share,
            )
            assert made is None
        assert [_count(conn, t) for t in (payees, devices, login_events, payments)] == before


def _count(conn: Connection, t: Table) -> int:
    return int(conn.execute(select(func.count()).select_from(t)).scalar_one())


def test_a_retry_makes_the_same_payments(sim: Engine, kb: KnowledgeBase) -> None:
    """The draws come from the caller's stream and the ids from the payment id: a tick that is
    redone makes exactly what the first attempt made."""
    config, models = load_generator_config(), load_config()

    def attempt() -> list[BackgroundPayment | None]:
        rng = keyed_rng(1, "background-test", "retry")
        with sim.connect() as conn, conn.begin() as tx:
            out = [
                make_background_payment(
                    conn,
                    rng,
                    payment_id=uuid5(BACKGROUND_ID_NAMESPACE, f"retry:{n}"),
                    at=T0,
                    config=config,
                    targets=models.telemetry_targets,
                    thresholds=kb.config.classifiers,
                    coached_share=models.coached_victims.share,
                )
                for n in range(DRAWS)
            ]
            tx.rollback()  # the first attempt dies before it commits
        return out

    first = attempt()
    assert any(first)
    assert attempt() == first
