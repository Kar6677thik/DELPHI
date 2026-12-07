"""Background live payments: ``SIM_TICK`` step 2 (docs/14 §8, #101).

One background payment is one customer session: the kind of session is drawn at the
generator's rates (docs/14 §4: genuine routine at ``genuine_rate_per_10k``, each victim
scenario at its ``rate_per_10k``), and the payment is written ``PENDING_GUARDIAN`` with its
session telemetry and its ground truth, for the worker's Guardian runner (``WORKER``,
``AUTOPLAY``) to decide while the simulated customer answers. It is one payment, not a whole
scenario instance: the live demo shows a steady stream of sessions, not victims' journeys.

- **Who pays.** An active home-bank customer who is not a persona (the personas' scripts stay
  theirs, #64).
- **Genuine routine.** One of the customer's saved payees, on the customer's newest device,
  with the routine's amount and channel for the payee's type (docs/14 §3).
- **Fraud.** A layer-1 mule of a ring, saved as a payee minutes before (``payee_lead_minutes``).
  ATO pays from the attacker's phone, first seen at the payee's saving (docs/14 §4) and drains
  ``drain_share`` of the balance; digital arrest sends ``balance_share`` of it; investment a
  first deposit, capped at ``max_balance_share``. Digital-arrest and investment victims are
  coached at the response models' ``coached_victims`` share (docs/14 §5.2).
- **Telemetry.** The scenario's targets (docs/14 §5.1), rendered as the history renders them.

Everything is drawn from the caller's ``rng`` and every id is keyed by ``payment_id``, so a
retried tick redoes the same payments exactly. Runs as ``delphi_sim`` in the caller's
transaction. A draw that cannot become a payment (no customer, payee or balance) makes none.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

import numpy as np
from sqlalchemy import Connection, and_, exists, func, select

from delphi.kb.model import ClassifierThresholds
from delphi.sim.api import current_dataset
from delphi.sim.bank import accounts, customers, devices, payees, payments
from delphi.sim.draws import choice
from delphi.sim.generator_config import GeneratorConfig, LogNormal
from delphi.sim.phone import PaymentRequest, PhoneTelemetry, initiate_payment
from delphi.sim.population import ACTIVE, HOME_BANK
from delphi.sim.response_models import TelemetryTargets, draw_signals
from delphi.sim.rng import keyed_rng
from delphi.sim.scenarios import ScenarioType, ground_truth_key
from delphi.sim.telemetry import render_telemetry
from delphi.sim.truth import account_truth, payment_truth, scenario_instances

LIVE_ORIGIN = "SIM_LIVE"  # docs/05 §1: a payment the live simulator made
BACKGROUND_ID_NAMESPACE = uuid5(NAMESPACE_URL, "https://delphi/sim/background")
_PAISE_PER_INR = 100
_FINGERPRINT_BYTES = 16
_LAYER_ONE = 1
_FRAUD = (ScenarioType.ATO, ScenarioType.APP_DIGITAL_ARREST, ScenarioType.APP_INVESTMENT)
_COACHABLE = (ScenarioType.APP_DIGITAL_ARREST, ScenarioType.APP_INVESTMENT)
NEW_PAYEE_LABEL = "New payee"


@dataclass(frozen=True, slots=True)
class BackgroundPayment:
    payment_id: UUID
    scenario: ScenarioType
    payer_account_id: UUID
    payee_account_id: UUID
    amount_paise: int
    coached: bool


@dataclass(frozen=True, slots=True)
class _Payer:
    account_id: UUID
    customer_id: UUID
    balance_paise: int
    income_band: str


Submit = Callable[[UUID], UUID]
"""Start a payment's AUTOPLAY session on the worker's Guardian runner; returns the session."""


@dataclass(frozen=True, slots=True)
class BackgroundTraffic:
    """``SIM_TICK`` step 2: each tick makes Poisson(tick / ``mean_interval_s``) background
    payments, from ``keyed_rng(dataset seed, "background", tick job id)``, and submits them.

    The payments' ids are keyed by the tick's job id, so a tick redone after it committed finds
    its payments and submits them again (the runner keeps one session per payment), and a tick
    redone before it committed draws the same ones."""

    config: GeneratorConfig
    targets: Mapping[ScenarioType, TelemetryTargets]
    thresholds: ClassifierThresholds
    coached_share: float
    submit: Submit
    tick: timedelta

    def make(self, conn: Connection, tick_id: UUID, at: datetime) -> list[UUID]:
        """This tick's background payments, written in ``conn``'s transaction."""
        dataset = current_dataset(conn)
        if dataset is None:
            return []  # nothing seeded yet: no customers to pay
        rng = keyed_rng(dataset.seed, "background", str(tick_id))
        mean = self.tick.total_seconds() / self.config.demo_background.mean_interval_s
        ids = [
            uuid5(BACKGROUND_ID_NAMESPACE, f"{tick_id}:{n}") for n in range(int(rng.poisson(mean)))
        ]
        if not ids:
            return []
        made = set(conn.execute(select(payments.c.id).where(payments.c.id.in_(ids))).scalars())
        if made:  # the tick is redone after its first attempt committed
            return [i for i in ids if i in made]
        out: list[UUID] = []
        for payment_id in ids:
            payment = make_background_payment(
                conn,
                rng,
                payment_id=payment_id,
                at=at,
                config=self.config,
                targets=self.targets,
                thresholds=self.thresholds,
                coached_share=self.coached_share,
            )
            if payment is not None:
                out.append(payment.payment_id)
        return out


def draw_scenario(rng: np.random.Generator, config: GeneratorConfig) -> ScenarioType:
    """Genuine routine or a victim scenario, at the generator's rates per 10,000 sessions."""
    weights = {ScenarioType.GENUINE_ROUTINE.value: config.fraud.genuine_rate_per_10k}
    weights.update(config.fraud.rate_per_10k)
    return ScenarioType(choice(rng, weights))


def make_background_payment(
    conn: Connection,
    rng: np.random.Generator,
    *,
    payment_id: UUID,
    at: datetime,
    config: GeneratorConfig,
    targets: Mapping[ScenarioType, TelemetryTargets],
    thresholds: ClassifierThresholds,
    coached_share: float,
) -> BackgroundPayment | None:
    """Draw one background session and write its payment, telemetry and ground truth."""
    scenario = draw_scenario(rng, config)
    payer = _payer(conn, rng)
    if payer is None:
        return None
    scale = config.population.income_amount_scale[payer.income_band]
    fraud = config.fraud
    device: UUID | None
    if scenario is ScenarioType.GENUINE_ROUTINE:
        payee = _saved_payee(conn, rng, payer.customer_id)
        if payee is None:
            return None
        kind = _payee_type(conn, payee)
        amount = _lognormal_paise(rng, config.genuine_routine.amount_inr[kind], scale)
        channel = choice(rng, config.genuine_routine.channel[kind])
        device = _newest_device(conn, payer.customer_id, at)
    else:
        mule = _mule(conn, rng, payer.account_id)
        if mule is None:
            return None
        payee = mule
        if scenario is ScenarioType.ATO:
            lead = _minutes(rng, fraud.ato.payee_lead_minutes.min, fraud.ato.payee_lead_minutes.max)
            share = _uniform(rng, fraud.ato.drain_share.min, fraud.ato.drain_share.max)
            amount = _rupees(payer.balance_paise * share)
            channel = choice(rng, fraud.ato.channel)
            device = _attacker_phone(
                conn,
                rng,
                payment_id=payment_id,
                customer_id=payer.customer_id,
                seen_at=at - lead,
                created_at=at,
                config=config,
            )
        else:
            lead = _minutes(rng, fraud.payee_lead_minutes.min, fraud.payee_lead_minutes.max)
            if scenario is ScenarioType.APP_DIGITAL_ARREST:
                arrest = fraud.digital_arrest
                share = _uniform(rng, arrest.balance_share.min, arrest.balance_share.max)
                amount = _rupees(payer.balance_paise * share)
                channel = choice(rng, arrest.channel)
            else:
                invest = fraud.investment
                planned = _lognormal_paise(rng, invest.first_amount_inr, scale)
                amount = min(planned, _rupees(payer.balance_paise * invest.max_balance_share))
                channel = choice(rng, invest.channel)
            device = _newest_device(conn, payer.customer_id, at)
        _save_payee(conn, payment_id, payer.customer_id, payee, added_at=at - lead, created_at=at)
    coached = scenario in _COACHABLE and bool(rng.random() < coached_share)
    signals = draw_signals(rng, targets[scenario])
    shown = render_telemetry(rng, payment_id, signals, config.telemetry, thresholds)
    if device is None or amount <= 0:
        return None
    telemetry = PhoneTelemetry(
        typing_cadence_z=shown.typing_cadence_z,
        paste_on_account_field=shown.paste_on_account_field,
        max_field_dwell_s=shown.max_field_dwell_s,
        remote_access_active=shown.remote_access_active,
        screen_share_active=shown.screen_share_active,
        on_call=shown.on_call,
        call_counterparty_known=shown.call_counterparty_known,
        session_duration_s=shown.session_duration_s,
    )
    request = PaymentRequest(
        payer_account_id=payer.account_id,
        amount_paise=amount,
        channel=channel,
        device_id=device,
        payee_account_id=payee,
        telemetry=telemetry,
    )
    initiate_payment(conn, request, at, payment_id=payment_id, origin=LIVE_ORIGIN)
    _write_truth(conn, payment_id, scenario, coached, at)
    return BackgroundPayment(payment_id, scenario, payer.account_id, payee, amount, coached)


def _payer(conn: Connection, rng: np.random.Generator) -> _Payer | None:
    a, c = accounts.c, customers.c
    eligible = (
        select(a.id, a.customer_id, a.balance_paise, c.income_band)
        .join(customers, c.id == a.customer_id)
        .where(c.persona_key.is_(None), a.bank_code == HOME_BANK, a.status == ACTIVE)
    )
    count = conn.execute(select(func.count()).select_from(eligible.subquery())).scalar_one()
    if not count:
        return None
    row = conn.execute(eligible.order_by(a.id).offset(int(rng.integers(count))).limit(1)).one()
    return _Payer(row.id, row.customer_id, int(row.balance_paise), str(row.income_band))


def _saved_payee(conn: Connection, rng: np.random.Generator, customer_id: UUID) -> UUID | None:
    """One of the customer's saved payees, uniformly (the history's Zipf ranks are not kept)."""
    saved = (
        conn.execute(
            select(payees.c.account_id)
            .where(payees.c.customer_id == customer_id)
            .order_by(payees.c.added_at, payees.c.id)
        )
        .scalars()
        .all()
    )
    if not saved:
        return None
    return UUID(str(saved[int(rng.integers(len(saved)))]))


def _payee_type(conn: Connection, account_id: UUID) -> str:
    row = conn.execute(
        select(accounts.c.is_merchant, accounts.c.merchant_category).where(
            accounts.c.id == account_id
        )
    ).one()
    if not row.is_merchant:
        return "FAMILY"
    return "UTILITY" if row.merchant_category == "UTILITY" else "MERCHANT"


def _mule(conn: Connection, rng: np.random.Generator, payer: UUID) -> UUID | None:
    """A layer-1 mule account of a ring (docs/14 §4: victims pay layer 1)."""
    t = account_truth.c
    mules = (
        conn.execute(
            select(t.account_id)
            .where(t.is_mule.is_(True), t.layer == _LAYER_ONE, t.account_id != payer)
            .order_by(t.account_id)
        )
        .scalars()
        .all()
    )
    if not mules:
        return None
    return UUID(str(mules[int(rng.integers(len(mules)))]))


def _newest_device(conn: Connection, customer_id: UUID, at: datetime) -> UUID | None:
    d = devices.c
    found = conn.execute(
        select(d.id)
        .where(d.customer_id == customer_id, d.first_seen_at <= at)
        .order_by(d.first_seen_at.desc(), d.id)
        .limit(1)
    ).scalar_one_or_none()
    return UUID(str(found)) if found is not None else None


def _attacker_phone(
    conn: Connection,
    rng: np.random.Generator,
    *,
    payment_id: UUID,
    customer_id: UUID,
    seen_at: datetime,
    created_at: datetime,
    config: GeneratorConfig,
) -> UUID:
    """The phone an account takeover pays from: the customer's, as the bank sees it, but new."""
    device_id = uuid5(BACKGROUND_ID_NAMESPACE, f"{payment_id}:device")
    conn.execute(
        devices.insert().values(
            id=device_id,
            customer_id=customer_id,
            fingerprint=rng.bytes(_FINGERPRINT_BYTES).hex(),
            os=choice(rng, config.population.device_os),
            first_seen_at=seen_at,
            created_at=created_at,  # written now: the demo reset deletes by creation time
        )
    )
    return device_id


def _save_payee(
    conn: Connection,
    payment_id: UUID,
    customer_id: UUID,
    account_id: UUID,
    *,
    added_at: datetime,
    created_at: datetime,
) -> None:
    """Save the mule as the customer's payee, unless it is one already."""
    p = payees.c
    known = exists().where(and_(p.customer_id == customer_id, p.account_id == account_id))
    if conn.execute(select(known)).scalar_one():
        return
    conn.execute(
        payees.insert().values(
            id=uuid5(BACKGROUND_ID_NAMESPACE, f"{payment_id}:payee"),
            customer_id=customer_id,
            account_id=account_id,
            label=NEW_PAYEE_LABEL,
            added_at=added_at,
            created_at=created_at,
        )
    )


def _write_truth(
    conn: Connection, payment_id: UUID, scenario: ScenarioType, coached: bool, at: datetime
) -> None:
    instance = uuid5(BACKGROUND_ID_NAMESPACE, f"{payment_id}:scenario")
    hypothesis = ground_truth_key(scenario)
    conn.execute(
        scenario_instances.insert().values(
            id=instance,
            scenario_type=scenario.value,
            hypothesis_key=hypothesis,
            params={"background": True},
            started_at=at,
            created_at=at,
        )
    )
    conn.execute(
        payment_truth.insert().values(
            payment_id=payment_id,
            scenario_instance_id=instance,
            is_fraud=scenario in _FRAUD,
            hypothesis_key=hypothesis,
            coached=coached,
            created_at=at,
        )
    )


def _lognormal_paise(rng: np.random.Generator, amount: LogNormal, scale: float) -> int:
    """A log-normal amount in whole rupees, as the history draws it."""
    inr = amount.median * scale * math.exp(amount.sigma * rng.standard_normal())
    return max(round(inr), 1) * _PAISE_PER_INR


def _rupees(paise: float) -> int:
    return int(paise) // _PAISE_PER_INR * _PAISE_PER_INR


def _uniform(rng: np.random.Generator, low: float, high: float) -> float:
    return low + float(rng.random()) * (high - low)


def _minutes(rng: np.random.Generator, low: float, high: float) -> timedelta:
    return timedelta(minutes=_uniform(rng, low, high))
