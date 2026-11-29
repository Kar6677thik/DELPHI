"""The evaluation's evidence oracle (docs/22 §3, #124): what each evidence item shows for a
held payment, the same under every policy (common random numbers).

The live Navigator reads its evidence from the bank with SQL (``navigator.evidence_adapters``).
The harness holds the bank in memory, so ``EvidenceBank`` counts the same facts from the
dataset's records, as of the payment's initiation, and classifies them with the same docs/09 §4
rules (``delphi.probes.api``). ``CUSTOMER_OUTREACH_CALL`` has no rule: its answer is drawn from
the response models on the payment's own stream.

**Which bank.** Each policy has its own copy of the bank, and what a policy stops changes what
its bank later shows (a mule's inbound payments, say). Evidence must not differ by policy, so it
is read from one **reference bank**: the history, then the window as it runs when nothing is
stopped (``reference_transfers``: every stream payment executes when it is initiated, and every
scheduled transfer when it falls due, if its payer can fund it). A held payment's own credit is
left out of its evidence, since in the live bank a held payment has not moved.

Only the accounts and customers of the payments asked for are indexed (``build_oracle`` takes
their ids), so the index is small next to the dataset.
"""

from __future__ import annotations

import heapq
import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any
from uuid import UUID

from delphi.evaluation.queue import OUTREACH, EvidenceOracle
from delphi.evaluation.replay import BankState, pending_events
from delphi.evaluation.stream import customer_rng, eval_stream, stream_truth
from delphi.kb.model import ClassifierThresholds, KnowledgeBase
from delphi.probes.api import (
    DEVICE_SHARING_WINDOW,
    DWELL_OUT_SHARE,
    DWELL_WINDOW,
    EVIDENCE_CLASSIFIERS,
    FAN_IN_WINDOW,
    GEO_VELOCITY_WINDOW,
    AccountProfileObs,
    ComplaintsObs,
    CrmObs,
    DeviceSharingObs,
    DwellObs,
    FanInObs,
    GeoVelocityObs,
    PayeeRelationshipObs,
)
from delphi.sim.dataset import Dataset
from delphi.sim.response_models import ResponseModels

EARTH_RADIUS_KM = 6371.0088
EXECUTED = "EXECUTED"
_SECONDS_PER_HOUR = 3600
_SECONDS_PER_MINUTE = 60
_SECONDS_PER_DAY = 86_400


@dataclass(frozen=True, slots=True)
class Transfer:
    """Money that moved in the reference window, with both balances after it."""

    at: datetime
    payer: UUID
    payee: UUID
    amount_paise: int
    payer_balance_after: int
    payee_balance_after: int
    payment_id: UUID | None  # the stream payment, or None for a scheduled transfer


def reference_transfers(dataset: Dataset) -> list[Transfer]:
    """The window when nothing is stopped: the transfers that execute, in time order. A payment
    or scheduled transfer its payer cannot fund moves nothing, as in the bank (docs/05 §3)."""
    bank = BankState.at_history_end(dataset)
    events = pending_events(dataset, eval_stream(dataset))
    out: list[Transfer] = []
    while events:
        event = heapq.heappop(events)
        if event.transfer is not None:
            payer, payee, amount = event.transfer
            payment_id = None
        else:
            assert event.item is not None
            p = event.item.payment
            payer, payee, amount, payment_id = (
                p.payer_account_id,
                p.payee_account_id,
                p.amount_paise,
                p.id,
            )
        if bank.transfer(payer, payee, amount):
            out.append(
                Transfer(
                    event.at,
                    payer,
                    payee,
                    amount,
                    bank.balances[payer],
                    bank.balances[payee],
                    payment_id,
                )
            )
    return out


@dataclass(frozen=True, slots=True)
class _Entry:
    """A ledger entry of the reference bank."""

    at: datetime
    delta_paise: int
    balance_after_paise: int
    payment_id: UUID | None


@dataclass(frozen=True, slots=True)
class _Credit:
    at: datetime  # when it executed
    payer: UUID
    amount_paise: int


@dataclass(frozen=True, slots=True)
class _Login:
    at: datetime
    order: str  # the row id: the tie-break of two logins at one instant
    customer_id: UUID
    fingerprint: str
    city: str
    lat: float
    lon: float


@dataclass(frozen=True, slots=True)
class Subject:
    """The held payment the evidence is about."""

    payment_id: UUID
    payer_account_id: UUID
    payee_account_id: UUID
    payer_customer_id: UUID | None
    as_of: datetime


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def _between(times: Sequence[datetime], low: datetime, high: datetime) -> range:
    """The indexes of the sorted ``times`` in [low, high]."""
    return range(bisect_left(times, low), bisect_right(times, high))


@dataclass(slots=True)
class EvidenceBank:
    """The reference bank's records the evidence rules read, indexed for the subjects asked."""

    opened: Mapping[UUID, tuple[datetime, str]]  # account → (opened_at, kyc_level)
    owner: Mapping[UUID, UUID]  # account → its customer (none for a merchant or external one)
    accounts_of: Mapping[UUID, Sequence[tuple[UUID, datetime]]]  # customer → (account, opened)
    complaints: Mapping[UUID, int]  # account → complaints naming it
    crm: Mapping[UUID, Sequence[tuple[datetime, str]]]  # customer → (at, type), by time
    logins: Mapping[UUID, Sequence[_Login]]  # customer → their logins, by time
    by_fingerprint: Mapping[str, Sequence[_Login]]  # fingerprint → logins from it, by time
    credits: Mapping[UUID, Sequence[_Credit]]  # payee → executed credits, by time
    first_credit: Mapping[UUID, Mapping[UUID, datetime]]  # payee → payer → first credit
    pairs: Mapping[tuple[UUID, UUID], Sequence[tuple[datetime, int]]]  # (payer, payee) → paid
    ledger: Mapping[UUID, Sequence[_Entry]]  # account → entries, by time
    _times: dict[tuple[str, Any], list[datetime]] = field(default_factory=dict)

    def _at(self, kind: str, key: Any, rows: Sequence[Any]) -> list[datetime]:
        """The rows' times, cached: the windows below are found by bisection."""
        times = self._times.get((kind, key))
        if times is None:
            times = self._times[(kind, key)] = [
                r[0] if isinstance(r, tuple) else r.at for r in rows
            ]
        return times

    # ------------------------------------------------------------------ docs/09 §4, in order

    def device_sharing(self, s: Subject) -> DeviceSharingObs:
        owner = self.owner.get(s.payee_account_id)
        if owner is None:  # an external account: the bank sees no logins for it
            return DeviceSharingObs(0)
        since = s.as_of - DEVICE_SHARING_WINDOW
        mine = self.logins.get(owner, ())
        window = _between(self._at("login", owner, mine), since, s.as_of)
        others: set[UUID] = set()
        for fingerprint in {mine[i].fingerprint for i in window}:
            shared = self.by_fingerprint.get(fingerprint, ())
            for i in _between(self._at("fingerprint", fingerprint, shared), since, s.as_of):
                customer = shared[i].customer_id
                if customer == owner:
                    continue
                others.update(
                    account
                    for account, opened_at in self.accounts_of.get(customer, ())
                    if account != s.payee_account_id and opened_at <= s.as_of
                )
        return DeviceSharingObs(len(others))

    def inbound_fan_in(self, s: Subject) -> FanInObs:
        since = s.as_of - FAN_IN_WINDOW
        rows = self.credits.get(s.payee_account_id, ())
        times = self._at("credit", s.payee_account_id, rows)
        first = self.first_credit.get(s.payee_account_id, {})
        # Executed in [since, as_of), by a payer that never credited the account before since.
        recent = range(bisect_left(times, since), bisect_left(times, s.as_of))
        return FanInObs(len({rows[i].payer for i in recent if first[rows[i].payer] >= since}))

    def pass_through_dwell(self, s: Subject) -> DwellObs:
        rows = self.ledger.get(s.payee_account_id, ())
        times = self._at("ledger", s.payee_account_id, rows)
        entries = [
            rows[i]
            for i in _between(times, s.as_of - DWELL_WINDOW, s.as_of)
            if rows[i].payment_id != s.payment_id  # a held payment has not moved
        ]
        if not entries:
            return DwellObs(())
        first = entries[0]
        queue: list[list[Any]] = []  # [remaining, amount, credited_at, index or None]
        opening = first.balance_after_paise - first.delta_paise
        if opening > 0:
            queue.append([opening, opening, None, None])
        minutes: list[float | None] = []
        for e in entries:
            if e.delta_paise > 0:
                queue.append([e.delta_paise, e.delta_paise, e.at, len(minutes)])
                minutes.append(None)
                continue
            out = -e.delta_paise
            while out > 0 and queue:
                head = queue[0]
                take = min(out, head[0])
                head[0] -= take
                out -= take
                index = head[3]
                gone = head[1] - head[0] >= DWELL_OUT_SHARE * head[1]
                if index is not None and minutes[index] is None and gone:
                    minutes[index] = (e.at - head[2]).total_seconds() / _SECONDS_PER_MINUTE
                if head[0] == 0:
                    queue.pop(0)
        measured = tuple(m for m in minutes if m is not None)
        return DwellObs(measured, still_dwelling=len(minutes) - len(measured))

    def account_profile(self, s: Subject) -> AccountProfileObs:
        known = self.opened.get(s.payee_account_id)
        if known is None:
            return AccountProfileObs(math.inf, "UNKNOWN")
        opened_at, kyc_level = known
        return AccountProfileObs(
            (s.as_of - opened_at).total_seconds() / _SECONDS_PER_DAY, kyc_level
        )

    def linked_complaints(self, s: Subject) -> ComplaintsObs:
        return ComplaintsObs(self.complaints.get(s.payee_account_id, 0))

    def crm_contact_history(self, s: Subject, t: ClassifierThresholds) -> CrmObs:
        if s.payer_customer_id is None:
            return CrmObs(())
        rows = self.crm.get(s.payer_customer_id, ())
        times = self._at("crm", s.payer_customer_id, rows)
        since = s.as_of - timedelta(days=t.crm_lookback_days)
        return CrmObs(tuple(rows[i][1] for i in _between(times, since, s.as_of)))

    def login_geo_velocity(self, s: Subject) -> GeoVelocityObs:
        if s.payer_customer_id is None:
            return GeoVelocityObs(None, False)
        mine = self.logins.get(s.payer_customer_id, ())
        times = self._at("login", s.payer_customer_id, mine)
        upto = bisect_right(times, s.as_of)
        if upto == 0:
            return GeoVelocityObs(None, False)
        last = mine[upto - 1]
        # A first login is not a new city (docs/13 §3).
        new_city = upto > 1 and all(m.city != last.city for m in mine[: upto - 1])
        recent = [mine[i] for i in _between(times, s.as_of - GEO_VELOCITY_WINDOW, s.as_of)]
        speed: float | None = None
        for a, b in pairwise(recent):
            hours = max((b.at - a.at).total_seconds(), 1.0) / _SECONDS_PER_HOUR  # at least 1 s
            implied = _km(a.lat, a.lon, b.lat, b.lon) / hours
            speed = implied if speed is None else max(speed, implied)
        return GeoVelocityObs(speed, new_city)

    def payee_relationship(self, s: Subject) -> PayeeRelationshipObs:
        paid = self.pairs.get((s.payer_account_id, s.payee_account_id), ())
        # Executed before as_of; the held payment itself has not executed.
        return PayeeRelationshipObs(tuple(amount for at, amount in paid if at < s.as_of))

    def observation(self, key: str, s: Subject, t: ClassifierThresholds) -> Any:
        if key == "BENEFICIARY_DEVICE_SHARING":
            return self.device_sharing(s)
        if key == "INBOUND_FAN_IN":
            return self.inbound_fan_in(s)
        if key == "PASS_THROUGH_DWELL":
            return self.pass_through_dwell(s)
        if key == "ACCOUNT_PROFILE":
            return self.account_profile(s)
        if key == "LINKED_COMPLAINTS":
            return self.linked_complaints(s)
        if key == "CRM_CONTACT_HISTORY":
            return self.crm_contact_history(s, t)
        if key == "LOGIN_GEO_VELOCITY":
            return self.login_geo_velocity(s)
        if key == "PAYEE_RELATIONSHIP":
            return self.payee_relationship(s)
        raise KeyError(f"no evidence rule for {key}")


def _index_logins(
    dataset: Dataset, payers: Collection[UUID], payee_owners: Collection[UUID]
) -> tuple[dict[UUID, list[_Login]], dict[str, list[_Login]], set[UUID]]:
    """The subjects' logins by customer, the logins from the devices a payee's owner used, and
    the customers who logged in from those devices."""
    pop, history = dataset.population, dataset.history
    devices = (*pop.devices, *dataset.network.devices, *history.devices)
    fingerprint = {d.id: d.fingerprint for d in devices}
    window = history.window
    every_login = (*history.logins, *(window.logins if window is not None else ()))

    def row(e: Any) -> _Login:
        return _Login(
            e.at, str(e.id), e.customer_id, fingerprint[e.device_id], e.city, e.lat, e.lon
        )

    # Two passes, keeping only what the subjects need: their own logins, then every login from
    # a device a payee's owner used (the other customers on it share the device).
    logins: dict[UUID, list[_Login]] = defaultdict(list)
    shared_prints: set[str] = set()
    for e in every_login:
        if e.customer_id in payers or e.customer_id in payee_owners:
            logins[e.customer_id].append(row(e))
        if e.customer_id in payee_owners:
            shared_prints.add(fingerprint[e.device_id])
    by_fingerprint: dict[str, list[_Login]] = defaultdict(list)
    sharers: set[UUID] = set()
    for e in every_login:
        if fingerprint[e.device_id] in shared_prints:
            by_fingerprint[fingerprint[e.device_id]].append(row(e))
            sharers.add(e.customer_id)
    for found in (*logins.values(), *by_fingerprint.values()):
        found.sort(key=lambda r: (r.at, r.order))
    return logins, by_fingerprint, sharers


def _index_money(
    dataset: Dataset, payees: Collection[UUID], held_pairs: Collection[tuple[UUID, UUID]]
) -> tuple[
    dict[UUID, list[_Credit]],
    dict[UUID, dict[UUID, datetime]],
    dict[tuple[UUID, UUID], list[tuple[datetime, int]]],
    dict[UUID, list[_Entry]],
]:
    """The payees' credits (and each payer's first), what each held pair paid before, and the
    payees' ledgers: the history's, then the reference window's."""
    history = dataset.history
    credits: dict[UUID, list[_Credit]] = defaultdict(list)
    pairs: dict[tuple[UUID, UUID], list[tuple[datetime, int]]] = defaultdict(list)
    ledger: dict[UUID, list[_Entry]] = defaultdict(list)

    def paid(at: datetime, payer: UUID, payee: UUID, amount: int) -> None:
        if payee in payees:
            credits[payee].append(_Credit(at, payer, amount))
        if (payer, payee) in held_pairs:
            pairs[(payer, payee)].append((at, amount))

    for p in history.payments:
        if p.status == EXECUTED and p.executed_at is not None:
            paid(p.executed_at, p.payer_account_id, p.payee_account_id, p.amount_paise)
    for entry in history.ledger:
        if entry.account_id in payees:
            ledger[entry.account_id].append(
                _Entry(entry.at, entry.delta_paise, entry.balance_after_paise, entry.payment_id)
            )
    for t in reference_transfers(dataset):
        paid(t.at, t.payer, t.payee, t.amount_paise)
        if t.payer in payees:
            ledger[t.payer].append(
                _Entry(t.at, -t.amount_paise, t.payer_balance_after, t.payment_id)
            )
        if t.payee in payees:
            ledger[t.payee].append(
                _Entry(t.at, t.amount_paise, t.payee_balance_after, t.payment_id)
            )
    for credited in credits.values():
        credited.sort(key=lambda c: c.at)
    for moved in ledger.values():
        moved.sort(key=lambda e: e.at)  # stable: entries at one instant keep their order
    for amounts in pairs.values():
        amounts.sort()
    first_credit: dict[UUID, dict[UUID, datetime]] = {}
    for payee, credited in credits.items():
        seen = first_credit[payee] = {}
        for c in credited:
            seen.setdefault(c.payer, c.at)

    return credits, first_credit, pairs, ledger


def index_bank(dataset: Dataset, subjects: Collection[Subject]) -> EvidenceBank:
    """Index the reference bank for ``subjects``: only their payees, payers and customers."""
    pop, history = dataset.population, dataset.history
    payees = {s.payee_account_id for s in subjects}
    payers = {s.payer_customer_id for s in subjects if s.payer_customer_id is not None}
    held_pairs = {(s.payer_account_id, s.payee_account_id) for s in subjects}
    accounts = (
        *pop.accounts,
        *dataset.network.accounts,  # the mule rings' accounts
        *history.payroll_accounts,
        *history.cash_out_accounts,
    )
    owner = {a.id: a.customer_id for a in accounts if a.customer_id is not None}
    payee_owners = {owner[a] for a in payees if a in owner}

    logins, by_fingerprint, sharers = _index_logins(dataset, payers, payee_owners)
    accounts_of: dict[UUID, list[tuple[UUID, datetime]]] = defaultdict(list)
    for a in accounts:
        if a.customer_id in sharers:
            accounts_of[a.customer_id].append((a.id, a.opened_at))

    credits, first_credit, pairs, ledger = _index_money(dataset, payees, held_pairs)
    complaints: dict[UUID, int] = defaultdict(int)
    for complaint in history.complaints:
        for account in set(complaint.counterparty_account_ids):
            if account in payees:
                complaints[account] += 1
    crm: dict[UUID, list[tuple[datetime, str]]] = defaultdict(list)
    for event in sorted(history.crm_events, key=lambda e: e.at):
        if event.customer_id in payers:
            crm[event.customer_id].append((event.at, event.type))
    return EvidenceBank(
        opened={a.id: (a.opened_at, a.kyc_level) for a in accounts if a.id in payees},
        owner={a: c for a, c in owner.items() if a in payees},
        accounts_of=accounts_of,
        complaints=complaints,
        crm=crm,
        logins=logins,
        by_fingerprint=by_fingerprint,
        credits=credits,
        first_credit=first_credit,
        pairs=pairs,
        ledger=ledger,
    )


def build_oracle(
    dataset: Dataset,
    kb: KnowledgeBase,
    models: ResponseModels,
    *,
    seed: int,
    payments: Collection[UUID],
) -> EvidenceOracle:
    """The queue's ``EvidenceOracle`` for the stream payments ``payments`` (the holds of every
    policy). An outcome is computed once and kept, so each policy's queue reads the same one."""
    wanted = set(payments)
    owner = {a.id: a.customer_id for a in dataset.population.accounts}
    subjects = {
        i.payment.id: Subject(
            i.payment.id,
            i.payment.payer_account_id,
            i.payment.payee_account_id,
            owner.get(i.payment.payer_account_id),
            i.payment.initiated_at,
        )
        for i in eval_stream(dataset)
        if i.payment.id in wanted
    }
    bank = index_bank(dataset, subjects.values())
    truth = stream_truth(dataset)
    thresholds = kb.config.classifiers
    known: dict[tuple[UUID, str], str] = {}

    def oracle(payment_id: UUID, key: str) -> str:
        outcome = known.get((payment_id, key))
        if outcome is None:
            if key == OUTREACH:
                t = truth[payment_id]
                outcome = models.sample_answer(
                    customer_rng(seed, payment_id, key),
                    t.scenario,
                    key,
                    coached=t.coached,
                    sim_day=t.sim_day,
                )
            else:
                observation = bank.observation(key, subjects[payment_id], thresholds)
                outcome = EVIDENCE_CLASSIFIERS[key].classify(observation, thresholds)
            known[(payment_id, key)] = outcome
        return outcome

    return oracle
