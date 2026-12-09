"""Chase in the evaluation harness (docs/22 §4, docs/10, #124): every executed fraud with a
complaint is chased twice, on the policy's own ledger, in memory:

- **DELPHI's Chase:** 2 sim-minutes after the report, the recommended candidates are approved
  (the top ``max_liens_per_round``), as an investigator would approve the default selection;
- **the manual baseline:** 30 sim-minutes after the report, one lien on the first-hop account,
  for the full reported amount.

Both place their liens the way the bank does (docs/10 §5): a home-bank account's lien is placed
at approval, any other waits for its CFCFRMS ticket, which is acknowledged after the simulator's
latency or expires. A lien never holds more than the account's headroom (its balance less its
other active liens, FR-CHS-05), so the manual baseline's "full reported amount" is capped there.

The trace, the scoring and the per-operation metrics are ``delphi.chase``'s own pure functions.
What the live Chase reads from the database, this module reads from a ``Ledger`` the harness
builds from the policy's run. The ledger is fixed: a lien does not stop the later transfers it
would hold back in the live bank, so an account's headroom at a later lien or acknowledgement
can be lower than live. That counts against both regimes alike.

``mules`` (wrongful liens) is ground truth, so this module stays inside ``delphi.evaluation``.
"""

from __future__ import annotations

import heapq
import math
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

from delphi.chase.candidates import DWELL_MAX_ENTRIES
from delphi.chase.ledger import CASH_OUT_CHANNEL, to_us
from delphi.chase.metrics import LienFacts, operation_metrics
from delphi.chase.operations import lien_amount
from delphi.chase.scoring import (
    PAISE_PER_INR,
    Candidate,
    Move,
    dwell_minutes,
    dwell_window_start,
    score,
    times_to_out,
)
from delphi.chase.tracer import LedgerMove, SourcePayment, TraceResult, trace
from delphi.evaluation.config import ChaseConfig
from delphi.kb.model import KnowledgeBase

PLACED = "PLACED"
_SECONDS_PER_MINUTE = 60.0
TIME_SCALE = 1.0  # the evaluation runs in sim time: nothing is demo-scaled


@dataclass(frozen=True, slots=True)
class Transfer:
    """Money a policy's run moves, in the order the bank books it."""

    at: datetime
    payment_id: str
    payer: str
    payee: str
    amount_paise: int
    channel: str


class Ledger:
    """A policy's ledger as Chase reads it: each account's moves in time order, and each
    payment's credit. ``opening`` is every account's balance before its first move."""

    def __init__(self, opening: Mapping[str, int], moves: Iterable[LedgerMove]) -> None:
        self._opening = opening
        self._by_account: dict[str, list[LedgerMove]] = {}
        self._credits: dict[str, LedgerMove] = {}
        for m in sorted(moves, key=lambda m: (m.at_us, m.entry_id)):
            self._by_account.setdefault(m.account_id, []).append(m)
            if m.delta_paise > 0:
                self._credits[m.payment_id] = m
        self._times = {a: [m.at_us for m in ms] for a, ms in self._by_account.items()}

    def credit(self, payment_id: str) -> LedgerMove | None:
        return self._credits.get(payment_id)

    def moves(self, account: str, since_us: int, until_us: int) -> list[LedgerMove]:
        """The account's moves with ``since_us`` ≤ at < ``until_us``: the live loader reads
        entries strictly before the visible end (``delphi.chase.ledger``, docs/10 §2)."""
        times = self._times.get(account, [])
        return self._by_account.get(account, [])[
            bisect_left(times, since_us) : bisect_left(times, until_us)
        ]

    def balance_at(self, account: str, at_us: int) -> int:
        """The balance after every move at or before ``at_us``."""
        moves = self._by_account.get(account, [])
        n = bisect_right(self._times.get(account, []), at_us)
        if n:
            return moves[n - 1].balance_after_paise
        if moves:
            return moves[0].balance_after_paise - moves[0].delta_paise
        return self._opening.get(account, 0)


def book(
    balances: Mapping[str, int], transfers: Iterable[Transfer], *, first_entry: int = 0
) -> tuple[list[LedgerMove], dict[str, datetime]]:
    """The moves of ``transfers`` (in booking order) from ``balances``, and when each payment
    executed. A transfer its payer cannot fund moves nothing, as in the bank (docs/05 §3)."""
    held = dict(balances)
    moves: list[LedgerMove] = []
    executed: dict[str, datetime] = {}
    entry = first_entry
    for t in transfers:
        if held.get(t.payer, 0) < t.amount_paise:
            continue
        held[t.payer] = held.get(t.payer, 0) - t.amount_paise
        held[t.payee] = held.get(t.payee, 0) + t.amount_paise
        at = to_us(t.at)
        moves.append(
            LedgerMove(entry, at, t.payment_id, t.payer, -t.amount_paise, held[t.payer], t.channel)
        )
        moves.append(
            LedgerMove(
                entry + 1, at, t.payment_id, t.payee, t.amount_paise, held[t.payee], t.channel
            )
        )
        entry += 2
        executed[t.payment_id] = t.at
    return moves, executed


@dataclass(frozen=True, slots=True)
class Complaint:
    """An executed fraud its victim reported: the chase's source payment (docs/10 §1)."""

    payment_id: str
    customer_id: UUID
    payee: str
    amount_paise: int
    reported_at: datetime


@dataclass(frozen=True, slots=True)
class ChaseWorld:
    """What the run needs besides the ledger: which accounts are at the home bank, the
    CFCFRMS latency of a ticket (None: never acknowledged), and the mule score candidates are
    ranked with. ``mules`` is ground truth, read only to count wrongful liens."""

    internal: frozenset[str]
    ack_delay: Callable[[str], timedelta | None]
    p_mule: float
    mules: frozenset[str]


@dataclass(frozen=True, slots=True)
class RegimeOutcome:
    """One chase of one complaint: what it recovered in the golden hour, how long its first
    lien took (+∞ if none was placed), and the liens it placed on non-mule accounts."""

    recovered_paise: int
    tracing_delay_minutes: float
    wrongful_liens: int
    liens_placed: int


@dataclass(frozen=True, slots=True)
class ChaseRecord:
    payment_id: str
    customer_id: UUID
    reported_loss_paise: int
    chase: RegimeOutcome  # DELPHI's Chase
    manual: RegimeOutcome  # the manual baseline


@dataclass(frozen=True, slots=True)
class _Approval:
    account: str
    amount_paise: int
    taint_paise: int


Select = Callable[[Complaint, int, Callable[[str], int]], list[_Approval]]
"""A regime's choice at approval: the complaint, the time (µs) and each account's headroom."""


def trace_complaint(
    ledger: Ledger, complaint: Complaint, until_us: int, min_trace_paise: int
) -> TraceResult:
    """docs/10 §3 on the moves visible before ``until_us``, read outwards from the frontier:
    each account holding taint is read from the source's time, with the credits of its
    payments, until no new account holds taint (the result of scanning every entry, docs/10
    §3). As the live loader, a source not executed before ``until_us`` is not traced: nothing
    is visible yet, so nothing is tainted."""
    sourced = ledger.credit(complaint.payment_id)
    if sourced is None or sourced.at_us >= until_us:
        return TraceResult(initial_paise=0)
    source = SourcePayment(complaint.payment_id, complaint.payee, complaint.amount_paise)
    since = sourced.at_us
    moves: dict[int, LedgerMove] = {}
    read: set[str] = set()
    frontier = {complaint.payee}
    while True:
        for account in frontier:
            for m in ledger.moves(account, since, until_us):
                moves[m.entry_id] = m
                credit = ledger.credit(m.payment_id) if m.delta_paise < 0 else None
                if credit is not None and credit.at_us < until_us:
                    moves[credit.entry_id] = credit
        read |= frontier
        result = trace(
            [source],
            moves.values(),
            min_trace_paise=min_trace_paise,
            cash_out_channel=CASH_OUT_CHANNEL,
        )
        frontier = set(result.taint_now) - read
        if not frontier:
            return result


def _dwell(ledger: Ledger, account: str, until_us: int, p_mule: float, kb: KnowledgeBase) -> float:
    """τ_acc as the live candidates read it: the last 30 days up to the visible end, at most the
    latest ``DWELL_MAX_ENTRIES`` entries, opening with the balance before them."""
    since = dwell_window_start(until_us)
    window = ledger.moves(account, since, until_us)[-DWELL_MAX_ENTRIES:]
    opening = (
        window[0].balance_after_paise - window[0].delta_paise
        if window
        else ledger.balance_at(account, until_us)
    )
    times = times_to_out(
        opening, [Move(m.at_us, m.delta_paise) for m in window], since_us=since, now_us=until_us
    )
    return dwell_minutes(times, p_mule, kb.config.chase, TIME_SCALE)


def chase_selection(ledger: Ledger, world: ChaseWorld, kb: KnowledgeBase) -> Select:
    """DELPHI's Chase: trace as of the visible ledger, score (docs/10 §4), and approve the
    recommended candidates, best first, up to ``max_liens_per_round``. Each lien is
    ``min(T_now, headroom)``, recomputed at approval (docs/10 §5)."""
    chase = kb.config.chase
    floor = round(chase.min_trace_inr * PAISE_PER_INR)
    lag = round(chase.visibility_lag_min.eval * _SECONDS_PER_MINUTE * 1_000_000)

    def select(
        complaint: Complaint, now_us: int, headroom: Callable[[str], int]
    ) -> list[_Approval]:
        until = now_us - lag
        traced = trace_complaint(ledger, complaint, until, floor)
        held = {a: t for a, t in traced.taint_now.items() if t >= floor}
        candidates = [
            Candidate(
                account_id=a,
                taint_paise=t,
                balance_paise=headroom(a),
                p_mule=world.p_mule,
                internal=a in world.internal,
                dwell_minutes=_dwell(ledger, a, until, world.p_mule, kb),
            )
            for a, t in sorted(held.items())
        ]
        chosen = [s for s in score(candidates, chase, TIME_SCALE) if s.recommended]
        return [
            _Approval(a, lien_amount(held[a], headroom(a)), held[a])
            for a in (s.account_id for s in chosen[: chase.max_liens_per_round])
        ]

    return select


def manual_selection(
    complaint: Complaint, now_us: int, headroom: Callable[[str], int]
) -> list[_Approval]:
    """The manual baseline (docs/22 §4): the first-hop account, for the full reported amount."""
    amount = lien_amount(complaint.amount_paise, headroom(complaint.payee))
    return [_Approval(complaint.payee, amount, complaint.amount_paise)]


@dataclass(order=True)
class _Event:
    at_us: int
    seq: int
    run: Callable[[int], None] = field(compare=False)


def run_regime(
    complaints: Sequence[Complaint],
    ledger: Ledger,
    world: ChaseWorld,
    select: Select,
    *,
    after: timedelta,
    expiry: timedelta,
) -> list[list[tuple[str, LienFacts]]]:
    """Chase every complaint ``after`` its report, in time order across complaints, as one bank
    would: a lien from one chase holds headroom against the next. Returns each complaint's
    placed liens, as (account, facts)."""
    active: dict[str, int] = {}  # account → its PLACED and TICKET_SENT liens
    placed: list[list[tuple[str, LienFacts]]] = [[] for _ in complaints]
    events: list[_Event] = []
    seq = 0

    def at(at_us: int, run: Callable[[int], None]) -> None:
        nonlocal seq
        heapq.heappush(events, _Event(at_us, seq, run))
        seq += 1

    def headroom(account: str, now_us: int) -> int:
        return ledger.balance_at(account, now_us) - active.get(account, 0)

    def place(i: int, a: _Approval, amount: int, now_us: int) -> None:
        if amount <= 0:
            return  # FAILED_FUNDS_MOVED
        active[a.account] = active.get(a.account, 0) + amount
        when = _EPOCH + timedelta(microseconds=now_us)
        placed[i].append((a.account, LienFacts(amount, PLACED, when, a.taint_paise)))

    def ack(i: int, a: _Approval) -> Callable[[int], None]:
        def run(now_us: int) -> None:
            active[a.account] -= a.amount_paise
            place(i, a, min(a.amount_paise, headroom(a.account, now_us)), now_us)

        return run

    def expire(a: _Approval) -> Callable[[int], None]:
        def run(_: int) -> None:
            active[a.account] -= a.amount_paise  # FAILED_NO_RESPONSE

        return run

    def approve(i: int) -> Callable[[int], None]:
        def run(now_us: int) -> None:
            complaint = complaints[i]
            # The trace's candidates are distinct accounts, so each approval's headroom is read
            # before any of its liens is set.
            for a in select(complaint, now_us, lambda account: headroom(account, now_us)):
                if a.account in world.internal:
                    place(i, a, a.amount_paise, now_us)
                elif a.amount_paise > 0:
                    active[a.account] = active.get(a.account, 0) + a.amount_paise  # TICKET_SENT
                    delay = world.ack_delay(f"{complaint.payment_id}/{a.account}")
                    if delay is None or delay > expiry:
                        at(now_us + _us(expiry), expire(a))
                    else:
                        at(now_us + _us(delay), ack(i, a))

        return run

    for i, c in enumerate(complaints):
        at(to_us(c.reported_at + after), approve(i))
    while events:
        event = heapq.heappop(events)
        event.run(event.at_us)
    return placed


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _us(span: timedelta) -> int:
    return round(span.total_seconds() * 1_000_000)


def _outcome(
    complaint: Complaint,
    liens: Sequence[tuple[str, LienFacts]],
    world: ChaseWorld,
    golden_hour: timedelta,
) -> RegimeOutcome:
    metrics = operation_metrics(
        reported_at=complaint.reported_at,
        golden_hour_ends_at=complaint.reported_at + golden_hour,
        reported_loss_paise=complaint.amount_paise,
        liens=[facts for _, facts in liens],
    )
    delay = metrics["tracing_delay_s"]
    return RegimeOutcome(
        recovered_paise=int(metrics["recovered_in_golden_hour_paise"]),
        tracing_delay_minutes=math.inf if delay is None else delay / _SECONDS_PER_MINUTE,
        wrongful_liens=sum(account not in world.mules for account, _ in liens),
        liens_placed=len(liens),
    )


def run_chases(
    complaints: Sequence[Complaint],
    ledger: Ledger,
    world: ChaseWorld,
    kb: KnowledgeBase,
    config: ChaseConfig,
) -> tuple[ChaseRecord, ...]:
    """Both regimes of docs/22 §4 on every complaint, one record per complaint."""
    ordered = sorted(complaints, key=lambda c: (c.reported_at, c.payment_id))
    expiry = timedelta(minutes=kb.config.chase.ticket_expiry_min * TIME_SCALE)
    golden_hour = timedelta(minutes=kb.regulatory.chase.golden_hour_minutes * TIME_SCALE)
    chased = run_regime(
        ordered,
        ledger,
        world,
        chase_selection(ledger, world, kb),
        after=timedelta(minutes=config.approve_after_minutes),
        expiry=expiry,
    )
    manual = run_regime(
        ordered,
        ledger,
        world,
        manual_selection,
        after=timedelta(minutes=config.manual_after_minutes),
        expiry=expiry,
    )
    return tuple(
        ChaseRecord(
            c.payment_id,
            c.customer_id,
            c.amount_paise,
            _outcome(c, chased[i], world, golden_hour),
            _outcome(c, manual[i], world, golden_hour),
        )
        for i, c in enumerate(ordered)
    )
