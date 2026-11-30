"""Proportional (haircut) taint tracing (docs/10 §3, FR-CHS-01).

Each account carries a balance ``B`` and a taint ``T`` (0 ≤ T ≤ B). The source payments taint
their payees with their amounts; then every ledger movement since the earliest source is
applied in time order:

- a credit of ``x`` carrying taint ``τ``: ``B += x``, ``T += τ``;
- a debit of ``x``: ``τ_out = round(x · T / B)``, with ``B`` before the debit, banker's rounding
  to the paisa, 0 when ``B`` is 0. ``T −= τ_out``, and the payment carries ``τ_out`` to its payee;
- a debit on the cash-out channel: the taint leaves the banking system (cash-out leakage);
- a debit whose credit is not visible yet (the visibility lag, docs/10 §2): the taint is in
  flight, still recoverable, and counted apart from leakage;
- an account whose taint drops below ``min_trace_paise`` is no longer followed: what it held is
  recorded as pruned.

Taint is moved in whole paise, so it is conserved exactly:
``Σ T_now + leakage + in_flight + pruned = initial`` (a property test checks it).

No account holds more taint than money (FR-CHS-05): a credit adds ``x ≥ τ`` to ``B`` and
``τ`` to ``T``, and a debit keeps ``T − round(x·T/B) ≤ B − x`` whenever ``T ≤ B`` (both sides
are whole paise and the exact value is ``T·(B − x)/B``). A source whose credit is not visible
taints its payee at the source's debit, so the payee's later debits are cut from that taint too
(#174).

Balances come from the ledger itself (``balance_after_paise − delta_paise`` is the balance before
each entry), so an account first reached mid-way is traced with its real balance. A payment's
debit is always applied before its credit, whatever their entry ids. The tracer is pure: the
caller loads the ledger the bank can see (``delphi.chase.ledger``).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import groupby


@dataclass(frozen=True, slots=True)
class LedgerMove:
    """One ledger entry: ``delta_paise`` > 0 credits ``account_id``, < 0 debits it."""

    entry_id: int
    at_us: int
    payment_id: str
    account_id: str
    delta_paise: int
    balance_after_paise: int
    channel: str


@dataclass(frozen=True, slots=True)
class SourcePayment:
    """A reported payment: victim → first-hop account."""

    payment_id: str
    payee_account_id: str
    amount_paise: int


@dataclass(frozen=True, slots=True)
class TaintFlow:
    """Taint carried by one payment, for the chase graph."""

    payment_id: str
    from_account_id: str
    to_account_id: str | None  # None: cashed out, or in flight
    at_us: int
    taint_paise: int
    in_flight: bool = False  # the payee's credit is not visible yet


@dataclass(slots=True)
class TraceResult:
    initial_paise: int
    taint_now: dict[str, int] = field(default_factory=dict)  # accounts still holding taint
    flows: list[TaintFlow] = field(default_factory=list)
    leakage_paise: int = 0  # cashed out
    in_flight_paise: int = 0  # debited, but the credit is not visible yet
    pruned_paise: int = 0  # below the trace threshold, no longer followed
    depth: dict[str, int] = field(default_factory=dict)  # first-hop accounts are 1

    @property
    def traced_paise(self) -> int:
        return sum(self.taint_now.values())


def _haircut(amount: int, taint: int, balance: int) -> int:
    if balance <= 0 or taint <= 0:
        return 0
    return min(round(amount * taint / balance), taint)  # round(): banker's rounding


def _send(
    result: TraceResult,
    carried: dict[str, int],
    debit: LedgerMove,
    credit: LedgerMove | None,
    out: int,
    *,
    cash_out_channel: str,
) -> None:
    """Record ``out`` paise of taint leaving ``debit``'s account: cashed out, in flight (no
    visible credit yet) or carried to the payee's credit."""
    to = credit.account_id if credit is not None else None
    cashed = debit.channel == cash_out_channel
    in_flight = not cashed and to is None
    result.flows.append(
        TaintFlow(
            debit.payment_id, debit.account_id, None if cashed else to, debit.at_us, out, in_flight
        )
    )
    if cashed:
        result.leakage_paise += out
    elif in_flight:
        result.in_flight_paise += out
    else:
        assert to is not None
        carried[debit.payment_id] = carried.get(debit.payment_id, 0) + out
        depth = result.depth.get(debit.account_id, 1) + 1
        result.depth[to] = min(result.depth.get(to, depth), depth)


class Tracer:
    """The trace as a running state: ``feed`` applies ledger moves in time order, so a caller
    can see which accounts still hold taint part-way (``holding``) and stop reading the ledger
    of the ones that don't (``delphi.chase.ledger``, #266). Every move of one payment must come
    in the same ``feed``, and each ``feed`` must come after the last one in time."""

    def __init__(
        self, sources: Iterable[SourcePayment], *, min_trace_paise: int, cash_out_channel: str
    ) -> None:
        self._min_trace_paise = min_trace_paise
        self._cash_out_channel = cash_out_channel
        self._carried: dict[str, int] = {}  # payment → taint it carries to its payee's credit
        self._source_payees: dict[str, str] = {}
        self.result = TraceResult(initial_paise=0)
        for source in sources:
            self._carried[source.payment_id] = (
                self._carried.get(source.payment_id, 0) + source.amount_paise
            )
            self._source_payees[source.payment_id] = source.payee_account_id
            self.result.initial_paise += source.amount_paise
            self.result.depth.setdefault(source.payee_account_id, 1)

    @property
    def source_payment_ids(self) -> list[str]:
        return list(self._source_payees)

    @property
    def holding(self) -> set[str]:
        """The accounts that hold taint at or above the trace floor."""
        return set(self.result.taint_now)

    def _settle(self, account: str) -> None:
        taint = self.result.taint_now
        held = taint.get(account, 0)
        if 0 < held < self._min_trace_paise:
            self.result.pruned_paise += held
            del taint[account]
        elif held == 0:
            taint.pop(account, None)

    def _arrive(self, payment_id: str, account: str) -> None:
        taint = self.result.taint_now
        taint[account] = taint.get(account, 0) + self._carried.pop(payment_id)
        self._settle(account)

    def arrive_unseen(self, payment_ids: Iterable[str]) -> None:
        """Sources with no visible entry at all were credited before anything here (#174)."""
        unseen = set(payment_ids)
        for payment_id, payee in self._source_payees.items():
            if payment_id in unseen and payment_id in self._carried:
                self._arrive(payment_id, payee)

    def feed(self, moves: Iterable[LedgerMove]) -> None:
        taint, carried = self.result.taint_now, self._carried
        ordered = sorted(moves, key=lambda m: (m.at_us, m.entry_id))
        first_at: dict[str, tuple[int, int]] = {}
        for m in ordered:
            first_at.setdefault(m.payment_id, (m.at_us, m.entry_id))
        by_payment = sorted(ordered, key=lambda m: (*first_at[m.payment_id], m.delta_paise > 0))
        for payment_id, group in groupby(by_payment, key=lambda m: m.payment_id):
            entries = list(group)
            debit = next((m for m in entries if m.delta_paise < 0), None)
            credit = next((m for m in entries if m.delta_paise > 0), None)
            if debit is not None and taint.get(debit.account_id, 0) > 0:
                amount = -debit.delta_paise
                balance = debit.balance_after_paise + amount
                out = _haircut(amount, taint[debit.account_id], balance)
                if out:
                    taint[debit.account_id] -= out
                    _send(
                        self.result,
                        carried,
                        debit,
                        credit,
                        out,
                        cash_out_channel=self._cash_out_channel,
                    )
                self._settle(debit.account_id)
            if payment_id not in carried:
                continue
            if credit is not None:
                self._arrive(payment_id, credit.account_id)
            elif payment_id in self._source_payees:
                # A source whose credit is not visible still taints its payee, at the source's
                # own time (its debit), so the payee's later debits carry their share on (#174).
                self._arrive(payment_id, self._source_payees[payment_id])


def trace(
    sources: Iterable[SourcePayment],
    moves: Iterable[LedgerMove],
    *,
    min_trace_paise: int,
    cash_out_channel: str,
) -> TraceResult:
    """Follow the taint of ``sources`` through ``moves`` (any order; sorted here)."""
    tracer = Tracer(sources, min_trace_paise=min_trace_paise, cash_out_channel=cash_out_channel)
    moves = list(moves)
    seen = {m.payment_id for m in moves}
    tracer.arrive_unseen(p for p in tracer.source_payment_ids if p not in seen)
    tracer.feed(moves)
    return tracer.result


def conservation_gap(result: TraceResult) -> int:
    """``initial − (Σ T_now + leakage + in_flight + pruned)``: 0 when taint is conserved."""
    return result.initial_paise - (
        result.traced_paise + result.leakage_paise + result.in_flight_paise + result.pruned_paise
    )
