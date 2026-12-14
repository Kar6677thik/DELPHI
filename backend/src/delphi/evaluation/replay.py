"""Replaying the evaluation stream under one policy (docs/22 §1–2, #123 plan §1–6).

Each policy gets its own copy of the bank: balances from the end of the history, the payer–payee
pairs already paid, and what the bank knows about payees, devices and registry listings. Its
decisions change that copy (a released payment executes when the payer can fund it), so B1, B2
and DELPHI each meet the stream as their own decisions left the bank.

The replay is a discrete-event loop over the stream's payments and the window's scheduled
transfers (salaries, mule forwarding), in time order. Nothing sleeps. The ``VirtualClock`` only
keeps the replay's own time: a policy reads the time from ``view.initiated_at``, not the clock.

A policy sees a ``PolicyView``, built from bank-visible records only (no field comes from
``sim_truth``). The truth needed to score the run (the scenario, the OTP stream) is joined in
only when the ``PaymentOutcome`` is written.

A hold stays HELD in the replay: the investigation queue settles it afterwards (docs/22 §3).
The queue's releases can be handed back (``releases``): a released hold then executes, when its
payer can fund it, at the time its case released it, as the policy's ledger books it
(``delphi.evaluation.chase.policy_ledger``). The pipeline replays a policy that reads the
bank's money again with its releases until they no longer change (#124).
"""

from __future__ import annotations

import bisect
import heapq
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Protocol
from uuid import UUID

from delphi.engine.types import CompiledProfile
from delphi.evaluation.outcomes import (
    Decision,
    FinalStatus,
    PaymentOutcome,
    ProbeMode,
    ProbeRecord,
)
from delphi.evaluation.stream import (
    OTP_PASSED,
    OTP_STEP_UP,
    PaymentTruth,
    StreamItem,
    customer_rng,
    eval_stream,
    otp_would_pass,
    stream_truth,
)
from delphi.guardian.api import PriorInputs, session_prior
from delphi.platform.clock import VirtualClock
from delphi.sim.dataset import Dataset
from delphi.sim.generator_config import GeneratorConfig
from delphi.sim.labels import PaymentDecision
from delphi.sim.legacy_policy import Baseline, decide_b1, decide_b2, payee_is_new
from delphi.sim.population import Customer
from delphi.sim.response_models import ResponseModels
from delphi.sim.telemetry import SessionTelemetry

EXECUTED = "EXECUTED"
GENUINE = "GENUINE"
_TRANSFER, _PAYMENT = 0, 1  # same instant: money arriving first, as the bank books it


@dataclass(frozen=True, slots=True)
class PolicyView:
    """What a policy may know about a payment at initiation (bank-visible only)."""

    payment_id: UUID
    customer_id: UUID
    payer_account_id: UUID
    payee_account_id: UUID
    amount_paise: int
    channel: str
    initiated_at: datetime
    device_id: UUID | None
    vulnerable: bool
    telemetry: SessionTelemetry | None
    payee_listed: bool  # a registry listing published by now
    payee_added_at: datetime | None  # when the customer saved the payee (None: never)
    payee_ever_paid: bool  # an executed payment to this payee before now
    device_first_seen_at: datetime | None
    payer_balance_paise: int
    # For the passive probes (docs/08 §5), all bank-visible:
    language: str = "en"
    consent_call_status: bool = False
    payee_is_merchant: bool = False
    payee_phone_risk: str | None = None  # the FRI category of the payee account's phone
    payee_earlier_payments: int = 0  # released or executed payments into the payee before now
    payee_earlier_customers: int = 0
    payee_first_payment_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    decision: Decision
    decided_at: datetime
    probes: tuple[ProbeRecord, ...] = ()
    argmax_hypothesis: str | None = None
    # The session's final posterior, for a hold: the belief its case opens with (docs/22 §3).
    belief: Mapping[str, float] | None = None


Ask = Callable[[str], str]
"""Ask the customer a probe; returns the outcome they give (their own stream, #123 plan §3)."""


Releases = Mapping[UUID, datetime]
"""The held payments a policy's investigation queue released, and when (docs/22 §3)."""


class Policy(Protocol):
    @property
    def name(self) -> str: ...  # read-only, so a frozen dataclass is a Policy too

    @property
    def reads_money(self) -> bool:
        """Whether a decision reads the bank's money: the payer's balance, or the pairs already
        paid. Only then can the queue's releases, which move money, change what it decides."""
        ...

    def decide(self, view: PolicyView, ask: Ask) -> PolicyDecision: ...


@dataclass(slots=True)
class Inflow:
    """The released or executed payments into one payee, as (initiated_at, payer customer),
    kept sorted by time with the count of distinct customers among each prefix. A view then
    answers "how many before t, from how many customers, and the first one" by bisection
    instead of walking every payment (#302)."""

    times: list[datetime] = field(default_factory=list)
    customers: list[UUID] = field(default_factory=list)
    distinct: list[int] = field(default_factory=lambda: [0])  # distinct[i]: among the first i
    seen: set[UUID] = field(default_factory=set)

    @staticmethod
    def of(entries: Iterable[tuple[datetime, UUID]]) -> Inflow:
        inflow = Inflow()
        for at, customer in sorted(entries, key=lambda e: e[0]):  # stable: ties keep their order
            inflow._append(at, customer)
        return inflow

    def copy(self) -> Inflow:
        return Inflow(list(self.times), list(self.customers), list(self.distinct), set(self.seen))

    def add(self, at: datetime, customer: UUID) -> None:
        if not self.times or at >= self.times[-1]:
            self._append(at, customer)  # the replay records in time order: the usual case
            return
        i = bisect.bisect_right(self.times, at)
        entries = [*self.entries()]
        entries.insert(i, (at, customer))
        rebuilt = Inflow.of(entries)
        self.times, self.customers = rebuilt.times, rebuilt.customers
        self.distinct, self.seen = rebuilt.distinct, rebuilt.seen

    def _append(self, at: datetime, customer: UUID) -> None:
        self.times.append(at)
        self.customers.append(customer)
        self.seen.add(customer)
        self.distinct.append(len(self.seen))

    def entries(self) -> Iterable[tuple[datetime, UUID]]:
        return zip(self.times, self.customers, strict=True)

    def before(self, at: datetime) -> tuple[int, int, datetime | None]:
        """The payments strictly before ``at``: how many, from how many customers, the first."""
        n = bisect.bisect_left(self.times, at)
        return n, self.distinct[n], self.times[0] if n else None


_NO_INFLOW = Inflow()


@dataclass
class BankState:
    """One policy's copy of the bank (#123 plan §1 step 4)."""

    balances: dict[UUID, int]
    paid: set[tuple[UUID, UUID]]
    customer_of: Mapping[UUID, UUID]
    vulnerable: Mapping[UUID, bool]
    saved: Mapping[tuple[UUID, UUID], tuple[datetime, ...]]
    first_seen: Mapping[UUID, datetime]
    listed: Mapping[UUID, datetime]
    customers: Mapping[UUID, Customer] = field(default_factory=dict)
    merchants: frozenset[UUID] = frozenset()
    phone_risk: Mapping[UUID, str] = field(default_factory=dict)  # account → FRI category
    # payee account → its released or executed payments, as (initiated_at, payer customer)
    paid_into: dict[UUID, Inflow] = field(default_factory=dict)
    # What a fork shares with the bank it came from and never changes: the pairs paid, and the
    # payments into each payee, as of the history's end. ``paid`` and ``paid_into`` hold only
    # what this copy added since (#302: a forked replay worker then copies none of the history).
    paid_before: frozenset[tuple[UUID, UUID]] = frozenset()
    paid_into_before: Mapping[UUID, Inflow] = field(default_factory=dict)

    @staticmethod
    def at_history_end(dataset: Dataset) -> BankState:
        pop, history = dataset.population, dataset.history
        customer_of = {a.id: a.customer_id for a in pop.accounts if a.customer_id is not None}
        saved: dict[tuple[UUID, UUID], list[datetime]] = {}
        for p in (*pop.payees, *history.payees):
            saved.setdefault((p.customer_id, p.account_id), []).append(p.added_at)
        return BankState(
            balances=dict(history.balances),
            paid={
                (p.payer_account_id, p.payee_account_id)
                for p in history.payments
                if p.status == EXECUTED
            },
            customer_of=customer_of,
            vulnerable={c.id: c.is_vulnerable for c in pop.customers},
            saved={k: tuple(sorted(v)) for k, v in saved.items()},
            first_seen={d.id: d.first_seen_at for d in (*pop.devices, *history.devices)},
            listed={r.account_id: r.listed_at for r in history.registry_listings},
            customers={c.id: c for c in pop.customers},
            merchants=frozenset(a.id for a in pop.accounts if a.is_merchant),
            phone_risk=_phone_risk(dataset),
            paid_into=_paid_into(dataset, customer_of),
        )

    def fork(self) -> BankState:
        """A copy for one policy's replay. What it only reads is shared, not copied: the
        history's paid pairs and payments into each payee become read-only bases, and the copy
        keeps its own additions. Only the balances are copied (one entry per account)."""
        # A copy with nothing of its own yet (a ReplayBase's bank) passes its bases on as they
        # are: building new ones would walk, and so copy, every pair and payment again.
        paid_before = self.paid_before | self.paid if self.paid else self.paid_before
        # A payee this copy recorded into holds the base's payments too (copied on its first
        # record); copied again here, so this copy's later records never reach the fork.
        paid_into_before = (
            {**self.paid_into_before, **{k: v.copy() for k, v in self.paid_into.items()}}
            if self.paid_into
            else self.paid_into_before
        )
        return replace(
            self,
            balances=dict(self.balances),
            paid=set(),
            paid_into={},
            paid_before=paid_before,
            paid_into_before=paid_into_before,
        )

    def _ever_paid(self, pair: tuple[UUID, UUID]) -> bool:
        return pair in self.paid or pair in self.paid_before

    def _paid_into_payee(self, payee: UUID) -> Inflow:
        own = self.paid_into.get(payee)
        return own if own is not None else self.paid_into_before.get(payee, _NO_INFLOW)

    def view(self, item: StreamItem) -> PolicyView:
        p = item.payment
        at = p.initiated_at
        customer = self.customer_of[p.payer_account_id]
        added = [t for t in self.saved.get((customer, p.payee_account_id), ()) if t <= at]
        listed_at = self.listed.get(p.payee_account_id)
        earlier, earlier_customers, first_paid = self._paid_into_payee(p.payee_account_id).before(
            at
        )
        first_seen = self.first_seen.get(p.device_id) if p.device_id is not None else None
        return PolicyView(
            payment_id=p.id,
            customer_id=customer,
            payer_account_id=p.payer_account_id,
            payee_account_id=p.payee_account_id,
            amount_paise=p.amount_paise,
            channel=p.channel,
            initiated_at=at,
            device_id=p.device_id,
            vulnerable=self.vulnerable[customer],
            telemetry=item.telemetry,
            payee_listed=listed_at is not None and listed_at <= at,
            payee_added_at=added[0] if added else None,
            payee_ever_paid=self._ever_paid((p.payer_account_id, p.payee_account_id)),
            device_first_seen_at=first_seen
            if first_seen is not None and first_seen <= at
            else None,
            payer_balance_paise=self.balances.get(p.payer_account_id, 0),
            language=self.customers[customer].language,
            consent_call_status=self.customers[customer].consent_call_status,
            payee_is_merchant=p.payee_account_id in self.merchants,
            payee_phone_risk=self.phone_risk.get(p.payee_account_id),
            payee_earlier_payments=earlier,
            payee_earlier_customers=earlier_customers,
            payee_first_payment_at=first_paid,
        )

    def transfer(self, payer: UUID, payee: UUID, amount: int) -> bool:
        """Execute when the payer can fund it, as the bank does (docs/05 §3)."""
        if self.balances.get(payer, 0) < amount:
            return False
        self.balances[payer] = self.balances.get(payer, 0) - amount
        self.balances[payee] = self.balances.get(payee, 0) + amount
        self.paid.add((payer, payee))
        return True

    def record_payment(self, view: PolicyView) -> None:
        """A released stream payment counts for the payee's later BENEFICIARY_INTEL."""
        payee = view.payee_account_id
        own = self.paid_into.get(payee)
        if own is None:
            base = self.paid_into_before.get(payee)
            own = self.paid_into[payee] = base.copy() if base is not None else Inflow()
        own.add(view.initiated_at, view.customer_id)


COUNTED = frozenset({"RELEASED", "EXECUTED"})  # as the BENEFICIARY_INTEL adapter counts


def _paid_into(dataset: Dataset, customer_of: Mapping[UUID, UUID]) -> dict[UUID, Inflow]:
    out: dict[UUID, list[tuple[datetime, UUID]]] = {}
    for p in dataset.history.payments:
        customer = customer_of.get(p.payer_account_id)
        if p.status in COUNTED and customer is not None:
            out.setdefault(p.payee_account_id, []).append((p.initiated_at, customer))
    return {payee: Inflow.of(entries) for payee, entries in out.items()}


def _phone_risk(dataset: Dataset) -> dict[UUID, str]:
    risk = {r.phone_number: r.category for r in dataset.phone_risk}
    return {
        a.id: risk[a.phone_number]
        for a in dataset.population.accounts
        if a.phone_number is not None and a.phone_number in risk
    }


@dataclass(frozen=True, slots=True)
class B1:
    """docs/22 §2, the legacy rules, on the view; as the history's B1 and the monitor's."""

    config: GeneratorConfig
    new_device_days: int
    name: str = "B1"
    reads_money = True  # ``payee_ever_paid``: a pair is paid once a payment between them moves

    def decide(self, view: PolicyView, ask: Ask) -> PolicyDecision:
        legacy = self.config.legacy_policy
        first_seen = view.device_first_seen_at
        device_is_new = (
            view.device_id is not None
            and first_seen is not None
            and view.initiated_at - first_seen < timedelta(days=self.new_device_days)
        )
        verdict = decide_b1(
            legacy,
            amount_paise=view.amount_paise,
            channel=view.channel,
            payee_listed=view.payee_listed,
            payee_is_new=payee_is_new(
                legacy,
                added_at=view.payee_added_at,
                at=view.initiated_at,
                ever_paid=view.payee_ever_paid,
            ),
            device_is_new=device_is_new,
        )
        return PolicyDecision(B1_DECISIONS[verdict], view.initiated_at)


@dataclass(frozen=True, slots=True)
class B2:
    """docs/22 §2, score plus fixed friction: r = 1 − p0(GENUINE) from the same sensing prior
    the Guardian builds (``session_prior``). r < 0.20 releases; 0.20 ≤ r < 0.60 asks for an OTP
    and releases if it passes, else holds; r ≥ 0.60 holds. Thresholds: ``score_policy``."""

    config: GeneratorConfig
    profile: CompiledProfile
    sensing: Mapping[UUID, PriorInputs]
    name: str = "B2"
    reads_money = False  # the sensing prior and the OTP only

    def decide(self, view: PolicyView, ask: Ask) -> PolicyDecision:
        prior = session_prior(self.profile, self.sensing[view.payment_id])
        p_genuine = float(prior.prior[self.profile.hypotheses.index(GENUINE)])
        verdict = decide_b2(self.config.score_policy, p_genuine=p_genuine)
        if verdict is Baseline.RELEASE:
            return PolicyDecision(Decision.RELEASE, view.initiated_at)
        if verdict is Baseline.HOLD_FOR_REVIEW:
            return PolicyDecision(Decision.HOLD_FOR_REVIEW, view.initiated_at)
        outcome = ask(OTP_STEP_UP)
        otp = ProbeRecord(
            OTP_STEP_UP,
            ProbeMode.ACTIVE,
            friction_paise=round(self.profile.sources[OTP_STEP_UP].cost_paise),
            info_yield_bits=None,
        )
        decision = Decision.RELEASE if outcome == OTP_PASSED else Decision.HOLD_FOR_REVIEW
        return PolicyDecision(decision, view.initiated_at, (otp,))


B1_DECISIONS = {
    PaymentDecision.RELEASED: Decision.RELEASE,
    PaymentDecision.HELD: Decision.HOLD_FOR_REVIEW,
    PaymentDecision.DECLINED: Decision.DECLINE,
}

_HOLDS = frozenset({Decision.HOLD_FOR_REVIEW, Decision.PROTECTIVE_HOLD})


@dataclass(order=True)
class _Event:
    at: datetime
    kind: int
    seq: int
    item: StreamItem | None = field(compare=False, default=None)
    transfer: tuple[UUID, UUID, int] | None = field(compare=False, default=None)
    released: UUID | None = field(compare=False, default=None)  # a held payment, released


def _release_events(events: Iterable[_Event], releases: Releases) -> list[_Event]:
    """Each released hold as a transfer at its release, ordered among the stream's payments by
    its own place in the stream, as the policy's ledger orders them."""
    out = []
    for e in events:
        if e.item is None or e.item.payment.id not in releases:
            continue
        p = e.item.payment
        at = releases[p.id]
        if at < p.initiated_at:
            raise ValueError(f"payment {p.id} is released before it was initiated")
        transfer = (p.payer_account_id, p.payee_account_id, p.amount_paise)
        out.append(_Event(at, _PAYMENT, e.seq, transfer=transfer, released=p.id))
    if len(out) != len(releases):
        raise ValueError("a release names a payment that is not in the stream")
    out.sort()
    return out


def pending_events(dataset: Dataset, stream: Iterable[StreamItem]) -> list[_Event]:
    """The window's events as a heap: the stream's payments and the scheduled transfers."""
    events = [_Event(i.payment.initiated_at, _PAYMENT, n, item=i) for n, i in enumerate(stream)]
    for n, s in enumerate(dataset.history.schedule):
        payload = s.payload
        transfer = (
            UUID(str(payload["payer_account_id"])),
            UUID(str(payload["payee_account_id"])),
            int(payload["amount_paise"]),
        )
        events.append(_Event(s.due_at, _TRANSFER, n, transfer=transfer))
    heapq.heapify(events)
    return events


@dataclass(frozen=True, slots=True)
class OtpDraws:
    """Each stream payment's ``otp_would_pass`` for one seed and one set of response models:
    the same for every policy, so drawn once, before the workers fork, not in every replay
    (#302)."""

    seed: int
    models: ResponseModels
    passes: Mapping[UUID, bool]

    def of_run(self, seed: int, models: ResponseModels) -> Mapping[UUID, bool] | None:
        """The draws, if they were drawn for this seed and these models."""
        return self.passes if seed == self.seed and models is self.models else None


@dataclass(frozen=True, slots=True)
class ReplayBase:
    """What every policy's replay starts from, built once (#302). Built in the parent before
    the replay workers fork, it is shared by them: a worker that built its own walked the whole
    history, and each step touched an object's reference count, so every worker copied the
    pages the history sat on."""

    history_end: datetime
    truth: Mapping[UUID, PaymentTruth]
    bank: BankState
    events: tuple[_Event, ...]  # in the order the replay takes them
    otp: OtpDraws | None = None

    @staticmethod
    def of(
        dataset: Dataset, *, seed: int | None = None, models: ResponseModels | None = None
    ) -> ReplayBase:
        """Given the run's ``seed`` and ``models``, the OTP draws are made here too."""
        stream = eval_stream(dataset)
        # The replay only takes events, never adds one, so their sorted order is the heap's.
        events = tuple(sorted(pending_events(dataset, stream)))
        truth = stream_truth(dataset)
        otp = None
        if seed is not None and models is not None:
            passes = {
                i.payment.id: otp_would_pass(seed, models, i.payment.id, truth[i.payment.id])
                for i in stream
            }
            otp = OtpDraws(seed, models, passes)
        return ReplayBase(
            dataset.population.history_end,
            truth,
            BankState.at_history_end(dataset).fork(),
            events,
            otp,
        )


def replay(
    dataset: Dataset | ReplayBase,
    policy: Policy,
    *,
    seed: int,
    models: ResponseModels,
    releases: Releases | None = None,
) -> tuple[PaymentOutcome, ...]:
    """Run ``policy`` over the evaluation stream; one ``PaymentOutcome`` per stream payment.
    A hold stays HELD here: the investigation queue (#124) settles it. ``releases``, the queue's
    released holds from an earlier pass, execute when their case released them, if this run
    held them too (docs/22 §3). Given a ``ReplayBase``, several policies replay from one, each
    on its own fork of its bank."""
    base = dataset if isinstance(dataset, ReplayBase) else ReplayBase.of(dataset)
    truth = base.truth
    otp = base.otp.of_run(seed, models) if base.otp is not None else None
    bank = base.bank.fork()
    clock = VirtualClock(base.history_end)
    outcomes: list[PaymentOutcome] = []
    events: Iterable[_Event] = base.events
    if releases:
        events = heapq.merge(base.events, _release_events(base.events, releases))
    held: set[UUID] = set()
    for event in events:
        if event.at > clock.now():
            clock.advance_to(event.at)
        if event.released is not None:
            if event.released in held:  # else this run released or declined it itself
                assert event.transfer is not None
                bank.transfer(*event.transfer)
            continue
        if event.transfer is not None:
            bank.transfer(*event.transfer)
            continue
        assert event.item is not None
        view = bank.view(event.item)
        t = truth[view.payment_id]

        def ask(probe: str, payment_id: UUID = view.payment_id, t: PaymentTruth = t) -> str:
            rng = customer_rng(seed, payment_id, probe)
            # t.sim_day: a coaching adaptation (docs/14 §5.3) applies on the session's day.
            return models.sample_answer(
                rng, t.scenario, probe, coached=t.coached, sim_day=t.sim_day
            )

        decided = policy.decide(view, ask)
        outcome = _outcome(bank, view, decided, truth, seed=seed, models=models, otp=otp)
        if outcome.final_status is FinalStatus.HELD:
            held.add(outcome.payment_id)
        outcomes.append(outcome)
    return tuple(outcomes)


def _outcome(
    bank: BankState,
    view: PolicyView,
    decided: PolicyDecision,
    truth: Mapping[UUID, PaymentTruth],
    *,
    seed: int,
    models: ResponseModels,
    otp: Mapping[UUID, bool] | None = None,
) -> PaymentOutcome:
    t = truth[view.payment_id]
    decision = decided.decision
    if decision is Decision.RELEASE:
        # A release the payer cannot fund moves no money; it is still the policy letting the
        # payment through, so it is not "stopped" (docs/22 §4).
        bank.transfer(view.payer_account_id, view.payee_account_id, view.amount_paise)
        bank.record_payment(view)
        status = FinalStatus.EXECUTED
    elif decision in _HOLDS:
        status = FinalStatus.HELD
    else:
        status = FinalStatus.DECLINED
    return PaymentOutcome(
        payment_id=view.payment_id,
        customer_id=view.customer_id,
        vulnerable=view.vulnerable,
        amount_paise=view.amount_paise,
        scenario=t.scenario,
        otp_would_pass=(
            otp_would_pass(seed, models, view.payment_id, t)
            if otp is None
            else otp[view.payment_id]
        ),
        decision=decision,
        decided_at=decided.decided_at,
        final_status=status,
        held_at=decided.decided_at if status is FinalStatus.HELD else None,
        probes=decided.probes,
        argmax_hypothesis=decided.argmax_hypothesis,
        belief=decided.belief if status is FinalStatus.HELD else None,
    )
