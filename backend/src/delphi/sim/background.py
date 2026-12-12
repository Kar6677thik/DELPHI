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
- **Fraud.** A layer-1 mule of a ring the payer has not saved yet, saved as a person payee
  ("Family N", numbered after the customer's payees, docs/14 §4) minutes before
  (``payee_lead_minutes``). ATO pays from the attacker's phone, first seen at the attacker's
  login in another city, 30–300 s before saving the mule (docs/14 §4), and drains
  ``drain_share`` of the balance; digital arrest sends ``balance_share`` of it; investment a
  first deposit, capped at ``max_balance_share``. Digital-arrest and investment victims are
  coached at the response models' ``coached_victims`` share (docs/14 §5.2).
- **Login.** Every session starts with a login ``login_lead_s`` before (docs/14 §4), from the
  session's device, in the home city (an ATO's: another city, before it saves the mule).
- **Telemetry.** The scenario's targets (docs/14 §5.1), rendered as the history renders them.

Everything is drawn from the caller's ``rng`` and every id is keyed by ``payment_id``, so a
retried tick redoes the same payments exactly, unless a demo reset ran since the tick was
queued: the reset deleted what its first attempt made, and the retry makes nothing (#385).
``submit_orphans`` submits, at the worker's start, the payments a tick committed but never
submitted (#385). Runs as ``delphi_sim`` in the caller's transaction. A draw that cannot become
a payment (no customer, payee or device, an amount the payer cannot fund, or no room for its
login after the seed's marker) makes none and writes nothing.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import numpy as np
from sqlalchemy import Connection, Engine, and_, column, exists, func, select, table

from delphi.kb.model import ClassifierThresholds
from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError
from delphi.platform.logging import get_logger
from delphi.platform.tables import audit_log, jobs
from delphi.sim.api import current_dataset
from delphi.sim.bank import accounts, customers, devices, login_events, payees, payments
from delphi.sim.catalog import datasets
from delphi.sim.draws import choice
from delphi.sim.generator_config import GeneratorConfig, LogNormal
from delphi.sim.logins import LoginEvent, login_before
from delphi.sim.payments import PaymentStatus
from delphi.sim.phone import PaymentRequest, PhoneTelemetry, initiate_payment
from delphi.sim.population import ACTIVE, HOME_BANK, family_label
from delphi.sim.reset import RESET_ACTION
from delphi.sim.response_models import TelemetryTargets, draw_signals
from delphi.sim.rng import keyed_rng
from delphi.sim.scenarios import ScenarioType, ground_truth_key
from delphi.sim.telemetry import render_telemetry
from delphi.sim.truth import account_truth, payment_truth, scenario_instances

log = get_logger(__name__)

LIVE_ORIGIN = "SIM_LIVE"  # docs/05 §1: a payment the live simulator made
# What marks a background session's scenario instance (BACKGROUND_PRUNE finds them by it, #379).
BACKGROUND_PARAMS = {"background": True}
BACKGROUND_ID_NAMESPACE = uuid5(NAMESPACE_URL, "https://delphi/sim/background")
_PAISE_PER_INR = 100
_FINGERPRINT_BYTES = 16
_LAYER_ONE = 1
_AFTER_MARKER = timedelta(microseconds=1)  # the reset deletes rows strictly after its marker
_FRAUD = (
    ScenarioType.ATO,
    ScenarioType.APP_DIGITAL_ARREST,
    ScenarioType.APP_INVESTMENT,
    ScenarioType.UPI_COLLECT_REFUND,
)
_COACHABLE = (ScenarioType.APP_DIGITAL_ARREST, ScenarioType.APP_INVESTMENT)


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
    home_city: str


@dataclass(frozen=True, slots=True)
class _Device:
    id: UUID
    fingerprint: str
    first_seen_at: datetime


@dataclass(frozen=True, slots=True)
class _Plan:
    payee: UUID
    amount_paise: int
    channel: str
    device: _Device
    new_phone: bool  # an ATO's phone, written with the session
    payee_at: datetime | None  # when a fraud saves the mule; None: a payee saved already
    session_at: datetime  # what the login leads: the payment, or an ATO's saving
    city: str


Submit = Callable[[UUID], UUID]
"""Start a payment's AUTOPLAY session on the worker's Guardian runner; returns the session."""


@dataclass(frozen=True, slots=True)
class BackgroundTraffic:
    """``SIM_TICK`` step 2: each tick makes Poisson(tick / ``mean_interval_s``) background
    payments, from ``keyed_rng(dataset seed, "background", tick job id)``, and submits them.

    The payments' ids are keyed by the tick's job id, so a tick redone after it committed finds
    its payments and submits them again (the runner keeps one session per payment), and a tick
    redone before it committed draws the same ones. A tick redone after a demo reset makes none:
    the reset deleted what it made, and making it again would replay traffic from before the
    reset into the reset bank (#385)."""

    config: GeneratorConfig
    targets: Mapping[ScenarioType, TelemetryTargets]
    thresholds: ClassifierThresholds
    coached_share: float
    submit: Submit
    tick: timedelta

    def make(self, conn: Connection, tick_id: UUID, clock: Clock) -> list[UUID]:
        """This tick's background payments, written in ``conn``'s transaction."""
        dataset = current_dataset(conn)
        if dataset is None:
            return []  # nothing seeded yet: no customers to pay
        # Stamped after the dataset read, as the transfers are: a seed that commits during the
        # tick has written its marker already, so every row here is after it (#375 review).
        at = clock.now()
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
        # After the lookup, so a reset that committed before it is seen (READ COMMITTED). One
        # that commits later either waits for this transaction (a redo then sees it), or holds
        # its table locks first, and these writes wait for it and land after it.
        if reset_since_queued(conn, tick_id):
            return []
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


def reset_since_queued(conn: Connection, job_id: UUID) -> bool:
    """Whether a demo reset committed after the job was queued (#385). The reset writes its
    audit row in its own transaction, so the row is there exactly when its deletes are. A job
    with no row (a caller's own id) has seen none."""
    queued = select(jobs.c.created_at).where(jobs.c.id == job_id).scalar_subquery()
    since = exists().where(audit_log.c.action == RESET_ACTION, audit_log.c.at > queued)
    return bool(conn.execute(select(since)).scalar_one())


# The Guardian's sessions, by payment: read as `delphi_sim`, which reads every schema.
_sessions = table("guardian_sessions", column("payment_id"), schema="delphi")


def submit_orphans(engine: Engine, submit: Submit, *, batch: int, limit: int) -> list[UUID]:
    """At the worker's start (#385): submit the ``SIM_LIVE`` payments still ``PENDING_GUARDIAN``
    with no Guardian session, in id order, ``batch`` per read and at most ``limit`` in all.
    A tick that committed its payments and then died before it submitted them all (its retries
    spent, or the worker stopped between the two) leaves such payments behind.

    A payment another runner starts meanwhile is that runner's: its ``DelphiError`` is logged
    and the next one goes on. Returns the payments submitted."""
    done: list[UUID] = []
    for payment_id in _orphans(engine, batch=batch, limit=limit):
        try:
            submit(payment_id)
        except DelphiError as exc:
            log.warning("sim.orphan_submit_failed", payment=str(payment_id), error=str(exc))
            continue
        done.append(payment_id)
    if done:
        log.info("sim.orphans_submitted", count=len(done))
    return done


def _orphans(engine: Engine, *, batch: int, limit: int) -> Iterator[UUID]:
    """The orphaned payments, by id, in short reads of ``batch``; at most ``limit``. Only a
    tick's own payments (their scenario is ``background``): the seed's window is ``SIM_LIVE``
    and undecided too (docs/14 §4), and the worker must not submit it."""
    p = payments.c
    by_tick = exists().where(
        payment_truth.c.payment_id == p.id,
        scenario_instances.c.id == payment_truth.c.scenario_instance_id,
        scenario_instances.c.params["background"].as_boolean().is_(True),
    )
    after: UUID | None = None
    left = limit
    while left > 0:
        query = (
            select(p.id)
            .where(
                p.origin == LIVE_ORIGIN,
                p.status == PaymentStatus.PENDING_GUARDIAN.value,
                ~exists().where(_sessions.c.payment_id == p.id),
                by_tick,
            )
            .order_by(p.id)
            .limit(min(batch, left))
        )
        if after is not None:
            query = query.where(p.id > after)
        with engine.connect() as conn:
            found = [UUID(str(i)) for i in conn.execute(query).scalars()]
        yield from found
        if len(found) < min(batch, left):
            return
        left -= len(found)
        after = found[-1]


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
    scenario: ScenarioType | None = None,
    payer_account: UUID | None = None,
    origin: str = LIVE_ORIGIN,
    params: Mapping[str, Any] = BACKGROUND_PARAMS,
) -> BackgroundPayment | None:
    """Draw one background session and write its payment, telemetry and ground truth.

    Story S-4 (``delphi.sim.stories``) names the ``scenario`` and the payer's account (an S-4
    victim, or None for any non-persona customer), and marks its sessions with its own
    ``origin`` and scenario ``params``, so the background prune leaves them alone (#379)."""
    if scenario is None:
        scenario = draw_scenario(rng, config)
    payer = _payer(conn, rng) if payer_account is None else _payer_of(conn, payer_account)
    if payer is None:
        return None
    plan = _plan(conn, rng, scenario, payer, payment_id=payment_id, at=at, config=config)
    # Every check comes before the first write, so a skipped draw writes nothing (#379). A
    # payment the payer cannot fund is not made, as in the history (docs/14 §4, #55).
    if plan is None or not 0 < plan.amount_paise <= payer.balance_paise:
        return None
    device = plan.device
    login = login_before(
        rng,
        login_id=uuid5(BACKGROUND_ID_NAMESPACE, f"{payment_id}:login"),
        customer_id=payer.customer_id,
        device_id=device.id,
        fingerprint=device.fingerprint,
        city_name=plan.city,
        city=config.cities[plan.city],
        session_at=plan.session_at,
        lead_s=config.login_lead_s,
        not_before=_login_floor(conn, device.first_seen_at),
    )
    # Just after the seed's marker the floor can push the login past what it leads (an ATO's
    # login would follow its own mule's saving): such a draw is not made.
    if login.at >= plan.session_at:
        return None
    if plan.new_phone:
        _write_phone(conn, rng, device, payer.customer_id, login.at, created_at=at, config=config)
    _write_login(conn, login)
    if plan.payee_at is not None:
        _save_payee(
            conn, payment_id, payer.customer_id, plan.payee, added_at=plan.payee_at, created_at=at
        )
    coached = scenario in _COACHABLE and bool(rng.random() < coached_share)
    signals = draw_signals(rng, targets[scenario])
    shown = render_telemetry(rng, payment_id, signals, config.telemetry, thresholds)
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
        amount_paise=plan.amount_paise,
        channel=plan.channel,
        device_id=device.id,
        payee_account_id=plan.payee,
        telemetry=telemetry,
    )
    # Created at ``at``, as every other row of the session: a seed that commits between the
    # transaction's start and the clock read is before all of them (#385).
    initiate_payment(conn, request, at, payment_id=payment_id, origin=origin, created_at=at)
    _write_truth(conn, payment_id, scenario, coached, at, params=params)
    return BackgroundPayment(
        payment_id, scenario, payer.account_id, plan.payee, plan.amount_paise, coached
    )


def _plan(
    conn: Connection,
    rng: np.random.Generator,
    scenario: ScenarioType,
    payer: _Payer,
    *,
    payment_id: UUID,
    at: datetime,
    config: GeneratorConfig,
) -> _Plan | None:
    """The session's payee, amount, channel, device and timing. Reads only: nothing is written
    until the draw is known to make a payment."""
    scale = config.population.income_amount_scale[payer.income_band]
    fraud = config.fraud
    if scenario is ScenarioType.GENUINE_ROUTINE:
        payee = _saved_payee(conn, rng, payer.customer_id)
        if payee is None:
            return None
        kind = _payee_type(conn, payee)
        amount = _lognormal_paise(rng, config.genuine_routine.amount_inr[kind], scale)
        channel = choice(rng, config.genuine_routine.channel[kind])
        device = _newest_device(conn, payer.customer_id, at)
        if device is None:
            return None
        return _Plan(payee, amount, channel, device, False, None, at, payer.home_city)
    mule = _mule(conn, rng, payer)
    if mule is None:
        return None
    if scenario is ScenarioType.UPI_COLLECT_REFUND:
        # The victim approves a layer-1 mule's collect request, believing it is a refund
        # (docs/14 §4): log-uniform in the scenario's range, from the customer's own phone. The
        # mule asked: the victim never saves it as a payee.
        refund = config.collect_refund
        low, high = math.log(refund.amount_inr.min), math.log(refund.amount_inr.max)
        rupees = round(math.exp(_uniform(rng, low, high)))
        amount = min(
            rupees * _PAISE_PER_INR, _rupees(payer.balance_paise * refund.max_balance_share)
        )
        device = _newest_device(conn, payer.customer_id, at)
        if device is None:
            return None
        return _Plan(mule, amount, refund.channel, device, False, None, at, payer.home_city)
    if scenario is ScenarioType.ATO:
        ato = fraud.ato
        lead = _minutes(rng, ato.payee_lead_minutes.min, ato.payee_lead_minutes.max)
        share = _uniform(rng, ato.drain_share.min, ato.drain_share.max)
        amount = _rupees(payer.balance_paise * share)
        channel = choice(rng, ato.channel)
        others = sorted(c for c in config.cities if c != payer.home_city)
        city = others[int(rng.integers(len(others)))]
        saved_at = at - lead
        # The attacker logs in on a new phone, then saves the mule: the login leads the saving,
        # and the phone is first seen at the login (written with it).
        phone = _Device(
            uuid5(BACKGROUND_ID_NAMESPACE, f"{payment_id}:device"),
            rng.bytes(_FINGERPRINT_BYTES).hex(),
            saved_at - timedelta(seconds=config.login_lead_s.max),
        )
        return _Plan(mule, amount, channel, phone, True, saved_at, saved_at, city)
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
    if device is None:
        return None
    return _Plan(mule, amount, channel, device, False, at - lead, at, payer.home_city)


def _payer(conn: Connection, rng: np.random.Generator) -> _Payer | None:
    a, c = accounts.c, customers.c
    eligible = (
        select(a.id, a.customer_id, a.balance_paise, c.income_band, c.home_city)
        .join(customers, c.id == a.customer_id)
        .where(c.persona_key.is_(None), a.bank_code == HOME_BANK, a.status == ACTIVE)
    )
    count = conn.execute(select(func.count()).select_from(eligible.subquery())).scalar_one()
    if not count:
        return None
    row = conn.execute(eligible.order_by(a.id).offset(int(rng.integers(count))).limit(1)).one()
    return _Payer(
        row.id, row.customer_id, int(row.balance_paise), str(row.income_band), str(row.home_city)
    )


def _payer_of(conn: Connection, account_id: UUID) -> _Payer | None:
    """The payer behind a named account (S-4's victims), if it is an active home account."""
    a, c = accounts.c, customers.c
    row = conn.execute(
        select(a.id, a.customer_id, a.balance_paise, c.income_band, c.home_city)
        .join(customers, c.id == a.customer_id)
        .where(a.id == account_id, a.bank_code == HOME_BANK, a.status == ACTIVE)
    ).one_or_none()
    if row is None:
        return None
    return _Payer(
        row.id, row.customer_id, int(row.balance_paise), str(row.income_band), str(row.home_city)
    )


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


def _mule(conn: Connection, rng: np.random.Generator, payer: _Payer) -> UUID | None:
    """A layer-1 mule account of a ring (docs/14 §4: victims pay layer 1) that the payer has
    not saved yet, so it is saved minutes before the payment, as docs/14 §8 says."""
    t, p = account_truth.c, payees.c
    saved = exists().where(and_(p.customer_id == payer.customer_id, p.account_id == t.account_id))
    mules = (
        conn.execute(
            select(t.account_id)
            .where(
                t.is_mule.is_(True),
                t.layer == _LAYER_ONE,
                t.account_id != payer.account_id,
                ~saved,
            )
            .order_by(t.account_id)
        )
        .scalars()
        .all()
    )
    if not mules:
        return None
    return UUID(str(mules[int(rng.integers(len(mules)))]))


def _newest_device(conn: Connection, customer_id: UUID, at: datetime) -> _Device | None:
    d = devices.c
    found = conn.execute(
        select(d.id, d.fingerprint, d.first_seen_at)
        .where(d.customer_id == customer_id, d.first_seen_at <= at)
        .order_by(d.first_seen_at.desc(), d.id)
        .limit(1)
    ).one_or_none()
    if found is None:
        return None
    return _Device(UUID(str(found.id)), str(found.fingerprint), found.first_seen_at)


def _write_phone(
    conn: Connection,
    rng: np.random.Generator,
    phone: _Device,
    customer_id: UUID,
    seen_at: datetime,
    *,
    created_at: datetime,
    config: GeneratorConfig,
) -> None:
    """The phone an account takeover pays from: the customer's, as the bank sees it, but new,
    first seen at the attacker's login."""
    conn.execute(
        devices.insert().values(
            id=phone.id,
            customer_id=customer_id,
            fingerprint=phone.fingerprint,
            os=choice(rng, config.population.device_os),
            first_seen_at=seen_at,
            created_at=created_at,  # written now: the demo reset deletes by creation time
        )
    )


def _login_floor(conn: Connection, first_seen_at: datetime) -> datetime:
    """The earliest a background login may be: after its device was first seen, and after the
    seed's marker, as the demo reset deletes ``login_events`` by ``at`` (docs/14 §10)."""
    seeded: datetime | None = conn.execute(
        select(func.max(datasets.c.seed_completed_at))
    ).scalar_one()
    if seeded is None:
        return first_seen_at
    return max(first_seen_at, seeded + _AFTER_MARKER)


def _write_login(conn: Connection, login: LoginEvent) -> None:
    """``login_events`` has no ``created_at``: the demo reset deletes its rows by ``at``."""
    conn.execute(
        login_events.insert().values(
            id=login.id,
            customer_id=login.customer_id,
            device_id=login.device_id,
            ip_prefix24=login.ip_prefix24,
            lat=login.lat,
            lon=login.lon,
            city=login.city,
            at=login.at,
        )
    )


def _save_payee(
    conn: Connection,
    payment_id: UUID,
    customer_id: UUID,
    account_id: UUID,
    *,
    added_at: datetime,
    created_at: datetime,
) -> None:
    """Save the mule as the customer's payee, labelled as any person payee: "Family N", N its
    place among all the customer's payees (docs/14 §4), so the label does not show who saved
    it."""
    place = conn.execute(
        select(func.count()).select_from(payees).where(payees.c.customer_id == customer_id)
    ).scalar_one()
    conn.execute(
        payees.insert().values(
            id=uuid5(BACKGROUND_ID_NAMESPACE, f"{payment_id}:payee"),
            customer_id=customer_id,
            account_id=account_id,
            label=family_label(int(place) + 1),
            added_at=added_at,
            created_at=created_at,
        )
    )


def _write_truth(
    conn: Connection,
    payment_id: UUID,
    scenario: ScenarioType,
    coached: bool,
    at: datetime,
    *,
    params: Mapping[str, Any],
) -> None:
    instance = uuid5(BACKGROUND_ID_NAMESPACE, f"{payment_id}:scenario")
    hypothesis = ground_truth_key(scenario)
    conn.execute(
        scenario_instances.insert().values(
            id=instance,
            scenario_type=scenario.value,
            hypothesis_key=hypothesis,
            params=dict(params),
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
