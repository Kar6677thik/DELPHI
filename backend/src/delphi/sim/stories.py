"""The demo story runner, `DEMO_STORY` (docs/14 §6, §10, #101, #116, #119): stories S-1 to S-4.

The job stages a story's scripted payment from `sim/config/personas.yaml` for its persona, with
the ids from the dataset's persona manifest (`sim_truth`, so this runs only in the worker, as
`delphi_sim`): the persona's home account, the story payee, the amount, the channel, the
story's session telemetry and the persona's device. S-2's "new phone today" is a device of the
persona first seen at the story's T; it is keyed by the dataset, so running S-2 again before a
demo reset finds the same phone (still new, docs/08 §5).

- **autoplay**: the payment is created `PENDING_GUARDIAN` (origin `DEMO`) with its ground truth
  (the story's scenario and coaching), the story's scripted answers are registered for it with
  the simulated customer (docs/14 §5.2), and it is submitted to the worker's Guardian runner
  (runner `WORKER`, mode `AUTOPLAY`). Probes the script leaves out are answered from the
  scenario's response model.
- **interactive**: the presenter is the customer, on the mock phone, whose sessions the api's
  runner drives. The api never reads the manifest, so the job only resolves the payment (and
  stages S-2's new phone) and returns it as the `POST /guardian/sessions` body the phone pays
  with (docs/16).

Jobs run at least once, so the payment's id is keyed by the job: a retry after a lost lease
finds the payment its earlier attempt wrote, and the runner finds its session (one per
payment), instead of making a second one. Each run is one short transaction.

The story's T is the clock's now. S-1's scripted `local_time` (23:40 IST) goes on the payment
(`story_local_time`, #291), and the prior's hour features read it instead of the real time,
which is when the presenter runs it; everything else about the payment stays real.

S-3 (#116) is the same in both modes: the money already left. The job writes the persona's
payments, released and executed ``minutes_before_t0`` before T, to the ring's layer-1 accounts
(split evenly over ``layer_1_payments`` of them), with their truth; schedules the ring's onward
payments from those credits (`delphi.sim.forwarding`, drawn from ``keyed_rng(dataset seed,
"story", name, "flow", n)``) as the TRANSFER rows `SIM_TICK` executes; files the complaint at T;
and runs the tick's transfer step (holding the tick's lock), so what fell due before T has
moved. It starts no chase (docs/10 §1): an investigator does, from the complaint.

S-4 (#119, docs/11 §7) is the same in both modes too, and runs in steps, each run the one the
KB's state calls for (``S4StepFn``, read by the worker's composition root):

- **VICTIMS** (nothing in shadow, no collect-refund typology ACTIVE): each of the 15 victims
  approves a collect request from a layer-1 mule, as the hidden `UPI_COLLECT_REFUND` scenario
  draws it (`delphi.sim.background`); once per seed, as a second set would double the Scout
  queue.
- **SHADOW** (a version in shadow): ``shadow_sessions`` mixed sessions, ``shadow_refunds`` of
  them collect-refund (distinct victims) and the rest genuine routine, for the shadow minimum.
- **FRESH** (ACTIVE has the scenario's hypothesis): one more victim's collect-refund payment.

All of a run's payments are written in one transaction (origin `DEMO`, their truth marked
``{"story": "S4"}``, so the background prune keeps them), then submitted to the worker's
Guardian runner one every ``interval_s``; the simulated customer answers from the scenario's
response model. Ids are keyed by the job, so a retry submits what its first attempt wrote; a
run that a demo reset overtook writes nothing.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol, cast, get_args
from uuid import UUID, uuid5

from sqlalchemy import Connection, Engine, and_, exists, func, literal, or_, select, tuple_

from delphi.kb.model import ClassifierThresholds
from delphi.platform.clock import Clock
from delphi.platform.jobs import JobContext, JobRegistry, JobStatus, JobType
from delphi.platform.locks import SIM_TICK_LOCK_KEY, STORY_S3_LOCK_KEY, STORY_S4_LOCK_KEY
from delphi.platform.tables import jobs
from delphi.sim.api import (
    RUNNABLE_STORIES,
    S4,
    DatasetInfo,
    S4Step,
    StoryMode,
    current_dataset,
    s4_victims_paid,
)
from delphi.sim.background import make_background_payment, reset_since_queued
from delphi.sim.bank import accounts, complaints, devices, payments, sim_schedule
from delphi.sim.customer import AnswerStep
from delphi.sim.forwarding import Forwarder, Hop, plan_flows
from delphi.sim.generator_config import GeneratorConfig, load_generator_config
from delphi.sim.history import MULE_FORWARDING_REASON
from delphi.sim.jobs import LeaseLostError
from delphi.sim.payments import PaymentStatus, apply_guardian_decision
from delphi.sim.persona_config import (
    COOLING_OFF,
    PersonaConfig,
    Story,
    StoryAnswer,
    load_persona_config,
)
from delphi.sim.personas import PersonaManifest, load_manifest
from delphi.sim.phone import DEMO_ORIGIN, PaymentRequest, PhoneTelemetry, initiate_payment
from delphi.sim.response_models import TelemetryTargets, load_config
from delphi.sim.rng import keyed_rng
from delphi.sim.scenarios import SCENARIO_HYPOTHESIS, ScenarioType
from delphi.sim.tick import BATCH, TRANSFER, HeldPaise, advance_transfers
from delphi.sim.truth import payment_truth, persona_manifests, scenario_instances, schedule_truth

# Story S-4's next step, from the KB's state (`delphi.sim.api.s4_step`).
S4StepFn = Callable[[], S4Step]
# A genuine draw can make no payment (docs/14 §4): S-4 tries this many times over per session.
_S4_TRIES = 4

# The namespace of the ids a story keys (its payment, its truth, S-2's new phone).
STORY_ID_NAMESPACE = UUID("4f0c2a52-1d8e-4b7a-9a43-6d2b5e8c1f70")
_PAISE_PER_INR = 100
_GENUINE = "GENUINE"
# The answer body of each scripted probe (docs/08 §4): an option, a biometric result, or a
# cooling-off's counts. A cooling-off is scripted by its outcome: waiting it out, or cancelling
# (the counts a persisting customer sends depend on the KB's thresholds, so it isn't scripted).
_BIOMETRIC_PROBES = frozenset({"BIOMETRIC_STEP_UP"})
_OPTION_PREFIXES = ("PURPOSE_QUESTION", "SPELL_BREAKER_", "COLLECT_INTENT_CHECK")
_COOLING_OFF_ANSWERS = frozenset({"WAITED_NORMALLY", "CANCELLED_BY_CUSTOMER"})


class ScriptRegistry(Protocol):
    """Where a story's scripted answers go: the worker's simulated customer."""

    def script(self, payment_id: UUID, answers: Mapping[str, Sequence[AnswerStep]]) -> None: ...


# Submits a payment to the worker's Guardian runner; returns its session's id. Idempotent: a
# payment that already has a session returns that one.
StorySubmit = Callable[[UUID], UUID]


@dataclass(frozen=True, slots=True)
class StoryParams:
    story: str
    mode: StoryMode

    @staticmethod
    def of(params: Mapping[str, Any]) -> StoryParams:
        story, mode = params.get("story"), params.get("mode")
        if story not in RUNNABLE_STORIES:
            raise ValueError(f"story must be one of {list(RUNNABLE_STORIES)}, not {story!r}")
        if mode not in get_args(StoryMode):
            raise ValueError(f"mode must be one of {list(get_args(StoryMode))}, not {mode!r}")
        return StoryParams(str(story), cast(StoryMode, mode))


def scripted_steps(answers: Sequence[StoryAnswer]) -> dict[str, list[AnswerStep]]:
    """The story's answers as the steps the simulated customer sends (docs/08 §4 bodies)."""
    steps: dict[str, list[AnswerStep]] = {}
    for a in answers:
        if a.probe in _BIOMETRIC_PROBES:
            body: dict[str, Any] = {"biometric": a.answer}
        elif a.probe.startswith(_OPTION_PREFIXES):
            body = {"option_key": a.answer}
        elif a.probe == COOLING_OFF:
            if a.answer not in _COOLING_OFF_ANSWERS:
                raise ValueError(
                    f"a story scripts a cooling-off as one of {sorted(_COOLING_OFF_ANSWERS)},"
                    f" not {a.answer!r}"
                )
            body = {"cooling_off": {"cancelled": a.answer == "CANCELLED_BY_CUSTOMER"}}
        else:
            raise ValueError(f"a story cannot script an answer to {a.probe}")
        # A cooling-off's latency is set when it is asked, from its deadline (the customer's).
        latency = a.after_s if a.after_s is not None else 0.0
        steps.setdefault(a.probe, []).append(AnswerStep(body, latency, a.app_switches))
    return steps


@dataclass(frozen=True, slots=True)
class StagedStory:
    customer_id: UUID
    request: PaymentRequest


def _manifest(conn: Connection, config: PersonaConfig) -> tuple[DatasetInfo, PersonaManifest]:
    dataset = current_dataset(conn)
    if dataset is None:
        raise LookupError("the bank holds no dataset")
    stored = conn.execute(
        select(persona_manifests.c.manifest).where(persona_manifests.c.dataset_id == dataset.id)
    ).scalar_one_or_none()
    if stored is None:
        raise LookupError(f"dataset {dataset.id} has no personas: seed one with personas")
    return dataset, load_manifest(stored, config)


def _new_phone(
    conn: Connection, dataset_id: UUID, name: str, story: Story, *, customer: UUID, at: datetime
) -> UUID:
    """S-2's new phone: first seen at the story's T, once per dataset."""
    device_id = uuid5(STORY_ID_NAMESPACE, f"{dataset_id}:{name}:new-device")
    known = conn.execute(select(exists().where(devices.c.id == device_id))).scalar_one()
    if not known:
        conn.execute(
            devices.insert().values(
                id=device_id,
                customer_id=customer,
                fingerprint=f"story-{device_id}",
                os=story.new_device_os,
                first_seen_at=at,
                created_at=at,
            )
        )
    return device_id


def stage(conn: Connection, config: PersonaConfig, name: str, at: datetime) -> StagedStory:
    """The story's payment request for its persona (and S-2's new phone, staged)."""
    story = config.stories[name]
    dataset, manifest = _manifest(conn, config)
    customer = manifest.customers[story.customer]
    if story.new_device_os is not None:
        device = _new_phone(conn, dataset.id, name, story, customer=customer, at=at)
    else:
        device = manifest.devices[story.customer][0]  # the persona's known phone
    telemetry = PhoneTelemetry(**story.telemetry.model_dump()) if story.telemetry else None
    request = PaymentRequest(
        payer_account_id=manifest.accounts[story.customer],
        amount_paise=story.amount_inr * _PAISE_PER_INR,
        channel=story.channel,
        device_id=device,
        payee_account_id=manifest.story_payees[name],
        telemetry=telemetry,
        story_local_time=story.local_time,
        story=name,
    )
    return StagedStory(customer, request)


def _write_truth(
    conn: Connection,
    story: Story,
    name: str,
    payment_id: UUID,
    at: datetime,
    *,
    more: Sequence[UUID] = (),
    started_at: datetime | None = None,
) -> None:
    """The story payment's ground truth: what it enacts, for the simulated customer and the
    evaluation (docs/14 §10). ``more``: the story's other payments, of the same instance."""
    if story.scenario is None:
        raise ValueError(f"story {name} names no scenario for its payment's truth")
    instance = uuid5(STORY_ID_NAMESPACE, f"{payment_id}:scenario")
    hypothesis = SCENARIO_HYPOTHESIS[story.scenario]
    conn.execute(
        scenario_instances.insert().values(
            id=instance,
            scenario_type=story.scenario.value,
            hypothesis_key=hypothesis,
            params={"story": name},
            started_at=started_at or at,
            created_at=at,
        )
    )
    conn.execute(
        payment_truth.insert(),
        [
            {
                "payment_id": paid,
                "scenario_instance_id": instance,
                "is_fraud": hypothesis != _GENUINE,
                "hypothesis_key": hypothesis,
                "coached": story.coached,
                "created_at": at,
            }
            for paid in (payment_id, *more)
        ],
    )


def _payment_body(request: PaymentRequest, job_id: UUID) -> dict[str, Any]:
    """The `POST /guardian/sessions` `payment` the phone pays with (docs/16). It names the job
    that staged it (`story_job_id`): the server checks the payment against this job's result and
    only then plays it as the story (#291); a client cannot ask for a story itself."""
    body: dict[str, Any] = {
        "payer_account_id": str(request.payer_account_id),
        "payee_account_id": str(request.payee_account_id),
        "amount_paise": request.amount_paise,
        "channel": request.channel,
        "device_id": str(request.device_id),
    }
    if request.telemetry is not None:
        body["telemetry"] = asdict(request.telemetry)
    if request.story_local_time is not None:
        body["story_local_time"] = request.story_local_time
    body["story_job_id"] = str(job_id)
    return body


class StoryCancelledError(Exception):
    """The story's job was cancelled (by a demo reset, #401): it writes nothing."""


def even_split(amount_paise: int, parts: int) -> list[int]:
    """``parts`` amounts that add up to ``amount_paise`` and differ by at most a paisa."""
    share, rest = divmod(amount_paise, parts)
    return [share + 1 if n < rest else share for n in range(parts)]


@dataclass(frozen=True, slots=True)
class Release:
    """S-3: the story's payments, executed before T, and the complaint filed at T."""

    customer_id: UUID
    payment_ids: tuple[UUID, ...]
    complaint_id: UUID
    transfers: int  # the ring's onward payments scheduled


def release(
    conn: Connection,
    config: PersonaConfig,
    generator: GeneratorConfig,
    *,
    name: str,
    job_id: UUID,
    clock: Clock,
    held: HeldPaise,
) -> Release:
    """Run S-3 (docs/14 §6, §10) as job ``job_id``, at the clock's now. Every id is keyed by
    the job, so a retry finds what its first attempt wrote and writes nothing again. A job a
    demo reset cancelled writes nothing (`StoryCancelledError`)."""
    story = config.stories[name]
    if story.minutes_before_t0 is None or story.complaint_channel is None:
        raise ValueError(f"story {name} is not a payment released before a complaint")
    if story.scenario is None:
        raise ValueError(f"story {name} names no scenario for its payments' truth")
    at = clock.now()
    paid_at = at - timedelta(minutes=story.minutes_before_t0)
    dataset, manifest = _manifest(conn, config)
    layers = manifest.rings[story.payee]
    payees = layers[0][: story.layer_1_payments]
    amounts = even_split(story.amount_inr * _PAISE_PER_INR, len(payees))
    payment_ids = tuple(
        uuid5(STORY_ID_NAMESPACE, f"{job_id}:payment:{n}") for n in range(len(payees))
    )
    complaint_id = uuid5(STORY_ID_NAMESPACE, f"{job_id}:complaint")
    ring = [a for layer in layers for a in layer]
    banks = dict(
        conn.execute(
            select(accounts.c.id, accounts.c.bank_code).where(accounts.c.id.in_(ring))
        ).all()
    )
    forwarder = Forwarder(
        generator, [layers], banks, seed=dataset.seed, start=at, stream=("story", name, "flow")
    )
    hops = plan_flows(forwarder, zip(payees, amounts, [paid_at] * len(payees), strict=True))
    customer = manifest.customers[story.customer]
    result = Release(customer, payment_ids, complaint_id, len(hops))
    # Before both checks: a second run waits for the first to commit, then sees its payments
    # and is refused; a retry still finds its own (#400 review). The demo reset takes it too,
    # so it waits for a run in flight and deletes what it wrote, or runs first and cancels
    # the job, which this run then sees (#401).
    conn.execute(select(func.pg_advisory_xact_lock(STORY_S3_LOCK_KEY)))
    status = conn.execute(select(jobs.c.status).where(jobs.c.id == job_id)).scalar_one_or_none()
    if status == JobStatus.CANCELLED.value:
        raise StoryCancelledError(f"story {name}: a demo reset cancelled job {job_id}")
    if conn.execute(select(exists().where(payments.c.id == payment_ids[0]))).scalar_one():
        return result  # a retry: its first attempt wrote everything, in one transaction
    p = payments.c
    ran = select(
        exists().where(
            p.payer_account_id == manifest.accounts[story.customer],
            p.payee_account_id.in_(payees),
            p.origin == DEMO_ORIGIN,
            # Only money that moved: a cancelled phone payment to the ring is no run.
            p.status == PaymentStatus.EXECUTED.value,
        )
    )
    if conn.execute(ran).scalar_one():
        # Once per seed: a second run would date its credits before the first run's onward
        # debits, whose stored balances leave them out, and so skew the trace (#395 review).
        raise ValueError(f"story {name} has already run since the seed: reset the demo first")
    # The tick's lock for the whole run, taken before any write, so the catch-up below runs
    # instead of finding a tick in flight and leaving the transfers for a later one (#401).
    conn.execute(select(func.pg_advisory_xact_lock(SIM_TICK_LOCK_KEY)))
    for payment_id, payee, amount in zip(payment_ids, payees, amounts, strict=True):
        request = PaymentRequest(
            payer_account_id=manifest.accounts[story.customer],
            amount_paise=amount,
            channel=story.channel,
            device_id=manifest.devices[story.customer][0],
            payee_account_id=payee,
        )
        initiate_payment(conn, request, paid_at, payment_id=payment_id)
        if (
            apply_guardian_decision(conn, payment_id, "RELEASE", paid_at)
            is not PaymentStatus.EXECUTED
        ):
            raise ValueError(f"story {name}: the persona cannot fund its payment")
    _write_truth(conn, story, name, payment_ids[0], at, more=payment_ids[1:], started_at=paid_at)
    scheduled: list[UUID] = []
    for n, hop in enumerate(hops):
        row_id = uuid5(STORY_ID_NAMESPACE, f"{job_id}:transfer:{n}")
        scheduled.append(row_id)
        payload = {
            "payer_account_id": str(hop.payer),
            "payee_account_id": str(hop.payee),
            "amount_paise": hop.amount_paise,
            "channel": hop.channel,
        }
        conn.execute(
            sim_schedule.insert().values(
                id=row_id, due_at=hop.at, kind=TRANSFER, payload=payload, created_at=at
            )
        )
        conn.execute(
            schedule_truth.insert().values(
                schedule_id=row_id,
                reason=MULE_FORWARDING_REASON,
                flow=hop.flow,
                session=hop.session,
                created_at=at,
            )
        )
    conn.execute(
        complaints.insert().values(
            id=complaint_id,
            reported_at=at,
            victim_customer_id=customer,
            channel=story.complaint_channel,
            category=generator.fraud.complaint_category[story.scenario.value],
            payment_ids=list(payment_ids),
            counterparty_account_ids=list(payees),
            created_at=at,
        )
    )
    _catch_up(conn, clock, held, scheduled, hops)
    return result


def _catch_up(
    conn: Connection, clock: Clock, held: HeldPaise, scheduled: Sequence[UUID], hops: Sequence[Hop]
) -> None:
    """The tick's step 1 now, so the story's transfers due before T have moved (docs/14 §8).
    Normally only its own rows: an older backlog (a stopped worker's) stays with SIM_TICK at its
    batch pace (#401). But if an older open row credits an account that a credit of the story's
    due now goes to (in practice a bank's shared cash-out account, with a seed override or a
    slow tick), the story's rows alone would put that account's stored balances out of time
    order, and that row alone could move less than it should, its payer's own incoming credit
    still queued. Then the catch-up moves the whole due backlog in order, as the tick does
    (#481 review). The shipped seeds never reach that case."""
    own = list(zip(scheduled, hops, strict=True))
    only = None if _older_credit_due(conn, own, clock.now()) else scheduled
    while len(advance_transfers(conn, clock, held=held, only=only)) == BATCH:
        pass


def _older_credit_due(conn: Connection, rows: Sequence[tuple[UUID, Hop]], now: datetime) -> bool:
    """Whether an open TRANSFER row that isn't the story's credits an account before a credit of
    the story's to it that is due at ``now``: before, in the tick's ``(due_at, id)`` order, the
    latest such credit to that account."""
    latest: dict[str, tuple[datetime, UUID]] = {}
    for row, hop in rows:
        if hop.at <= now:
            payee = str(hop.payee)
            latest[payee] = max((hop.at, row), latest.get(payee, (hop.at, row)))
    if not latest:
        return False
    s = sim_schedule.c
    older = exists().where(
        s.kind == TRANSFER,
        s.done_at.is_(None),
        s.id.not_in([row for row, _ in rows]),
        or_(
            *(
                and_(
                    s.payload["payee_account_id"].astext == payee,
                    tuple_(s.due_at, s.id) < tuple_(literal(at), literal(row)),
                )
                for payee, (at, row) in sorted(latest.items())
            )
        ),
    )
    return bool(conn.execute(select(older)).scalar_one())


@dataclass(frozen=True, slots=True)
class S4Traffic:
    """What S-4's sessions are drawn with: the background sessions' inputs (docs/14 §5)."""

    targets: Mapping[ScenarioType, TelemetryTargets]
    thresholds: ClassifierThresholds
    coached_share: float


@dataclass(frozen=True, slots=True)
class Reveal:
    """S-4: the step a run took and the payments it wrote, in submission order."""

    customer_ids: tuple[UUID, ...]
    payment_ids: tuple[UUID, ...]
    step: str


def _s4_plan(
    rng: Any, config: PersonaConfig, victims: Sequence[UUID], step: S4Step
) -> list[tuple[ScenarioType, UUID | None]]:
    """Each session's scenario and payer account (None: any non-persona customer)."""
    refund = ScenarioType.UPI_COLLECT_REFUND
    if step == "VICTIMS":
        return [(refund, v) for v in victims]
    if step == "FRESH":
        return [(refund, victims[int(rng.integers(len(victims)))])]
    cfg = config.s4_victims
    chosen = rng.choice(len(victims), size=cfg.shadow_refunds, replace=False)
    plan: list[tuple[ScenarioType, UUID | None]] = [(refund, victims[int(i)]) for i in chosen]
    plan += [(ScenarioType.GENUINE_ROUTINE, None)] * (cfg.shadow_sessions - cfg.shadow_refunds)
    order = rng.permutation(len(plan))
    return [plan[int(i)] for i in order]


def reveal(
    conn: Connection,
    config: PersonaConfig,
    generator: GeneratorConfig,
    traffic: S4Traffic,
    *,
    job_id: UUID,
    step: S4Step,
    at: datetime,
) -> Reveal:
    """Write S-4's ``step`` (docs/14 §10) as job ``job_id``, at ``at``. A retry returns what its
    first attempt wrote; a run a demo reset overtook writes nothing (`StoryCancelledError`); a
    second VICTIMS run since the seed is refused (ValueError)."""
    dataset, manifest = _manifest(conn, config)
    victims = [manifest.accounts[k] for k in config.s4_victims.victim_keys()]
    plan = _s4_plan(keyed_rng(dataset.seed, "story", S4, str(job_id)), config, victims, step)
    ids = [uuid5(STORY_ID_NAMESPACE, f"{job_id}:s4:{n}") for n in range(len(plan) * _S4_TRIES)]
    p, t = payments.c, scenario_instances.c
    made = conn.execute(
        select(p.id, p.payer_account_id, t.params)
        .join(payment_truth, payment_truth.c.payment_id == p.id)
        .join(scenario_instances, t.id == payment_truth.c.scenario_instance_id)
        .where(p.id.in_(ids))
    ).all()
    if made:  # a retry: its first attempt wrote them all, in one transaction
        order = {i: n for n, i in enumerate(ids)}
        found = sorted(made, key=lambda r: order[r.id])
        return Reveal(
            _customers(conn, [r.payer_account_id for r in found]),
            tuple(r.id for r in found),
            str(found[0].params["step"]),
        )
    if reset_since_queued(conn, job_id):
        raise StoryCancelledError(f"story {S4}: a demo reset ran after job {job_id} was queued")
    # The api refuses these up front, under the same lock (`delphi.sim.api`); this guards a race.
    conn.execute(select(func.pg_advisory_xact_lock(STORY_S4_LOCK_KEY)))
    if step == "VICTIMS" and s4_victims_paid(conn):
        raise ValueError(
            f"story {S4}: the victims have paid since the seed. Run Scout and put its draft"
            " in shadow for the next step, or reset the demo"
        )
    rng = keyed_rng(dataset.seed, "story", S4, str(job_id), "sessions")
    tries = iter(ids)
    written: list[tuple[UUID, UUID]] = []
    for scenario, payer in plan:
        for _ in range(_S4_TRIES):
            made_one = make_background_payment(
                conn,
                rng,
                payment_id=next(tries),
                at=at,
                config=generator,
                targets=traffic.targets,
                thresholds=traffic.thresholds,
                coached_share=traffic.coached_share,
                scenario=scenario,
                payer_account=payer,
                origin=DEMO_ORIGIN,
                params={"story": S4, "step": step},
            )
            if made_one is not None:
                written.append((made_one.payment_id, made_one.payer_account_id))
                break
    if not written:
        raise ValueError(f"story {S4}: no session of step {step} could be made")
    return Reveal(_customers(conn, [a for _, a in written]), tuple(i for i, _ in written), step)


def _customers(conn: Connection, account_ids: Sequence[UUID]) -> tuple[UUID, ...]:
    owners = dict(
        conn.execute(
            select(accounts.c.id, accounts.c.customer_id).where(accounts.c.id.in_(account_ids))
        ).all()
    )
    return tuple(owners[a] for a in account_ids)


@dataclass(frozen=True, slots=True)
class S4Traffic:
    """What S-4's sessions are drawn with: the background sessions' inputs (docs/14 §5)."""

    targets: Mapping[ScenarioType, TelemetryTargets]
    thresholds: ClassifierThresholds
    coached_share: float


@dataclass(frozen=True, slots=True)
class Reveal:
    """S-4: the step a run took and the payments it wrote, in submission order."""

    customer_ids: tuple[UUID, ...]
    payment_ids: tuple[UUID, ...]
    step: str


def _s4_plan(
    rng: Any, config: PersonaConfig, victims: Sequence[UUID], step: S4Step
) -> list[tuple[ScenarioType, UUID | None]]:
    """Each session's scenario and payer account (None: any non-persona customer)."""
    refund = ScenarioType.UPI_COLLECT_REFUND
    if step == "VICTIMS":
        return [(refund, v) for v in victims]
    if step == "FRESH":
        return [(refund, victims[int(rng.integers(len(victims)))])]
    cfg = config.s4_victims
    chosen = rng.choice(len(victims), size=cfg.shadow_refunds, replace=False)
    plan: list[tuple[ScenarioType, UUID | None]] = [(refund, victims[int(i)]) for i in chosen]
    plan += [(ScenarioType.GENUINE_ROUTINE, None)] * (cfg.shadow_sessions - cfg.shadow_refunds)
    order = rng.permutation(len(plan))
    return [plan[int(i)] for i in order]


def reveal(
    conn: Connection,
    config: PersonaConfig,
    generator: GeneratorConfig,
    traffic: S4Traffic,
    *,
    job_id: UUID,
    step: S4Step,
    at: datetime,
) -> Reveal:
    """Write S-4's ``step`` (docs/14 §10) as job ``job_id``, at ``at``. A retry returns what its
    first attempt wrote; a run a demo reset overtook writes nothing (`StoryCancelledError`); a
    second VICTIMS run since the seed is refused (ValueError)."""
    dataset, manifest = _manifest(conn, config)
    victims = [manifest.accounts[k] for k in config.s4_victims.victim_keys()]
    plan = _s4_plan(keyed_rng(dataset.seed, "story", S4, str(job_id)), config, victims, step)
    ids = [uuid5(STORY_ID_NAMESPACE, f"{job_id}:s4:{n}") for n in range(len(plan) * _S4_TRIES)]
    p, t = payments.c, scenario_instances.c
    made = conn.execute(
        select(p.id, p.payer_account_id, t.params)
        .join(payment_truth, payment_truth.c.payment_id == p.id)
        .join(scenario_instances, t.id == payment_truth.c.scenario_instance_id)
        .where(p.id.in_(ids))
    ).all()
    if made:  # a retry: its first attempt wrote them all, in one transaction
        order = {i: n for n, i in enumerate(ids)}
        found = sorted(made, key=lambda r: order[r.id])
        return Reveal(
            _customers(conn, [r.payer_account_id for r in found]),
            tuple(r.id for r in found),
            str(found[0].params["step"]),
        )
    if reset_since_queued(conn, job_id):
        raise StoryCancelledError(f"story {S4}: a demo reset ran after job {job_id} was queued")
    # The api refuses these up front, under the same lock (`delphi.sim.api`); this guards a race.
    conn.execute(select(func.pg_advisory_xact_lock(STORY_S4_LOCK_KEY)))
    if step == "VICTIMS" and s4_victims_paid(conn):
        raise ValueError(
            f"story {S4}: the victims have paid since the seed. Run Scout and put its draft"
            " in shadow for the next step, or reset the demo"
        )
    rng = keyed_rng(dataset.seed, "story", S4, str(job_id), "sessions")
    tries = iter(ids)
    written: list[tuple[UUID, UUID]] = []
    for scenario, payer in plan:
        for _ in range(_S4_TRIES):
            made_one = make_background_payment(
                conn,
                rng,
                payment_id=next(tries),
                at=at,
                config=generator,
                targets=traffic.targets,
                thresholds=traffic.thresholds,
                coached_share=traffic.coached_share,
                scenario=scenario,
                payer_account=payer,
                origin=DEMO_ORIGIN,
                params={"story": S4, "step": step},
            )
            if made_one is not None:
                written.append((made_one.payment_id, made_one.payer_account_id))
                break
    if not written:
        raise ValueError(f"story {S4}: no session of step {step} could be made")
    return Reveal(_customers(conn, [a for _, a in written]), tuple(i for i, _ in written), step)


def _customers(conn: Connection, account_ids: Sequence[UUID]) -> tuple[UUID, ...]:
    owners = dict(
        conn.execute(
            select(accounts.c.id, accounts.c.customer_id).where(accounts.c.id.in_(account_ids))
        ).all()
    )
    return tuple(owners[a] for a in account_ids)


@dataclass(frozen=True, slots=True)
class DemoStoryJob:
    sim_engine: Engine  # as delphi_sim: it reads the persona manifest and writes ground truth
    clock: Clock
    customer: ScriptRegistry
    submit: StorySubmit
    held: HeldPaise  # the placed liens per account (Chase's), honoured by S-3's transfers
    s4_step: S4StepFn | None = None  # S-4's next step; None: S-4 does not run here
    s4_traffic: S4Traffic | None = None
    config: PersonaConfig = field(default_factory=load_persona_config)
    generator: GeneratorConfig = field(default_factory=load_generator_config)
    sleep: Callable[[float], None] = time.sleep

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        params = StoryParams.of(ctx.job.params)
        if params.story == S4:
            return self._reveal(ctx, params)
        story = self.config.stories[params.story]
        if story.complaint_channel is not None:  # S-3: the same in both modes
            with self.sim_engine.begin() as conn:
                released = release(
                    conn,
                    self.config,
                    self.generator,
                    name=params.story,
                    job_id=ctx.job.id,
                    clock=self.clock,
                    held=self.held,
                )
            return {
                "story": params.story,
                "mode": params.mode,
                "customer_id": str(released.customer_id),
                "payment_ids": [str(p) for p in released.payment_ids],
                "complaint_id": str(released.complaint_id),
                "transfers_scheduled": released.transfers,
            }
        at = self.clock.now()
        payment_id = uuid5(STORY_ID_NAMESPACE, f"{ctx.job.id}:payment")
        with self.sim_engine.begin() as conn:
            staged = stage(conn, self.config, params.story, at)
            if params.mode == "autoplay":
                made = conn.execute(select(exists().where(payments.c.id == payment_id)))
                if not made.scalar_one():  # a retry finds the payment its first attempt made
                    initiate_payment(conn, staged.request, at, payment_id=payment_id)
                    _write_truth(conn, story, params.story, payment_id, at)
        result: dict[str, Any] = {
            "story": params.story,
            "mode": params.mode,
            "customer_id": str(staged.customer_id),
        }
        if params.mode == "interactive":
            return {**result, "payment": _payment_body(staged.request, ctx.job.id)}
        self.customer.script(payment_id, scripted_steps(story.answers))
        session_id = self.submit(payment_id)
        return {**result, "payment_id": str(payment_id), "session_id": str(session_id)}

    def _reveal(self, ctx: JobContext, params: StoryParams) -> Mapping[str, Any]:
        """S-4's next step: its payments, then each submitted, one every ``interval_s``."""
        if self.s4_step is None or self.s4_traffic is None:
            raise ValueError(f"story {S4} does not run in this worker")
        step = self.s4_step()
        with self.sim_engine.begin() as conn:
            run = reveal(
                conn,
                self.config,
                self.generator,
                self.s4_traffic,
                job_id=ctx.job.id,
                step=step,
                at=self.clock.now(),
            )
        sessions: list[str] = []
        for n, payment_id in enumerate(run.payment_ids):
            if n:
                self.sleep(self.config.s4_victims.interval_s)
            sessions.append(str(self.submit(payment_id)))
            if not ctx.report((n + 1) / len(run.payment_ids)):
                raise LeaseLostError(f"lost the lease on job {ctx.job.id} during story {S4}")
        return {
            "story": S4,
            "mode": params.mode,
            "step": run.step,
            "customer_ids": [str(c) for c in run.customer_ids],
            "payment_ids": [str(p) for p in run.payment_ids],
            "session_ids": sessions,
        }


def register_story_job(
    registry: JobRegistry,
    *,
    sim_engine: Engine,
    clock: Clock,
    customer: ScriptRegistry,
    submit: StorySubmit,
    held: HeldPaise,
    s4_step: S4StepFn | None = None,
    thresholds: ClassifierThresholds | None = None,
) -> None:
    """Add the `DEMO_STORY` handler. The worker's composition root wires ``submit`` to its
    Guardian runner, ``customer`` to the simulated customer that runner's channel asks,
    ``held`` to Chase's placed liens (as `SIM_TICK`'s), and, for S-4, ``s4_step`` to the KB's
    state and ``thresholds`` to the ACTIVE KB's classifier thresholds (as the background
    sessions' telemetry)."""
    traffic = None
    if s4_step is not None and thresholds is not None:
        responses = load_config()
        traffic = S4Traffic(
            responses.telemetry_targets, thresholds, responses.coached_victims.share
        )
    registry.register(
        JobType.DEMO_STORY,
        DemoStoryJob(
            sim_engine=sim_engine,
            clock=clock,
            customer=customer,
            submit=submit,
            held=held,
            s4_step=s4_step if traffic is not None else None,
            s4_traffic=traffic,
        ),
    )
