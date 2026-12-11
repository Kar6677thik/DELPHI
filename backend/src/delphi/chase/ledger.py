"""What Chase can see of the payment network (docs/10 §2): the ledger of every bank up to
``now − visibility_lag``, read through the `bank` tables `delphi.sim.api` re-exports. Never
`sim_truth` (FR-CHS-01).

The ledger is read **outwards from the frontier**, not scanned: only accounts the taint can
have reached matter. Each source's payee is reached when the source executes. A reached
account's entries are read from the time it was reached (index ``(account_id, at)``), then the
credits of the payments it made (index ``payment_id``); each payee is reached at that credit's
time. A cash-out payment's payee is not followed: its money left the banking system.

The read is **bounded by the trace itself** (#266). It moves forward in steps of about
``STEP_ENTRIES`` entries of the accounts being followed, and after each step the tracer is fed
what was read. An account whose taint fell below the trace floor (``min_trace_inr``) is pruned
by the tracer, so the loader stops reading it until new taint reaches it: a high-volume account
the taint passes through is read while it holds taint, not for its whole history. The trace is
the same as over the whole ledger: the entries left out belong to accounts holding no taint,
which carry none on.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, Row, cast, func, select, true
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from delphi.chase.tracer import LedgerMove, SourcePayment, Tracer
from delphi.sim import api as bank

# The channel on which a mule withdraws cash: its taint leaves the banking system (docs/10 §3).
CASH_OUT_CHANNEL = "CASH_OUT"
EXECUTED = "EXECUTED"
# About how many entries of the followed accounts one step reads before the tracer prunes the
# accounts that no longer hold taint. It changes how much is read, never the trace.
STEP_ENTRIES = 2_000


def visible_until(now: datetime, lag_minutes: float) -> datetime:
    """docs/10 §2: Chase sees the network up to ``now − visibility_lag``."""
    return now - timedelta(minutes=lag_minutes)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def to_us(at: datetime) -> int:
    """Microseconds since the Unix epoch. An aware datetime in any zone gives its instant (the
    simulator dates scheduled transfers in IST); a naive one is read as UTC (ADR-0014)."""
    return ((at if at.tzinfo is not None else at.replace(tzinfo=UTC)) - _EPOCH) // timedelta(
        microseconds=1
    )


def _entries() -> Any:
    e, p = bank.ledger_entries, bank.payments
    return select(
        e.c.id,
        e.c.at,
        e.c.payment_id,
        e.c.account_id,
        e.c.delta_paise,
        e.c.balance_after_paise,
        p.c.channel,
    ).join(p, p.c.id == e.c.payment_id)


def _move(r: Row[Any]) -> LedgerMove:
    return LedgerMove(
        entry_id=r.id,
        at_us=to_us(r.at),
        payment_id=str(r.payment_id),
        account_id=str(r.account_id),
        delta_paise=r.delta_paise,
        balance_after_paise=r.balance_after_paise,
        channel=r.channel,
    )


def _earliest(reached: dict[UUID, datetime], found: Iterable[tuple[UUID, datetime]]) -> None:
    for account, at in found:
        if account not in reached or at < reached[account]:
            reached[account] = at


def _step_end(
    conn: Connection, accounts: set[UUID], start: datetime, until: datetime, step: int
) -> datetime:
    """Where the step from ``start`` ends: after about ``step`` entries of ``accounts``. At most
    ``step`` entries are taken per account (index ``(account_id, at)``), so a busy account never
    makes this scan its whole history. Entries sharing one timestamp are never split, so a
    timestamp with more than ``step`` entries is read in one step."""
    e = bank.ledger_entries
    accounts_ = (
        func.unnest(cast(list(accounts), ARRAY(PG_UUID(as_uuid=True))))
        .table_valued("id", name="followed")
        .render_derived()
    )
    first = (
        select(e.c.at)
        .where(e.c.account_id == accounts_.c.id, e.c.at >= start, e.c.at < until)
        .order_by(e.c.at)
        .limit(step)
        .lateral("first")
    )
    at: datetime | None = conn.execute(
        select(first.c.at)
        .select_from(accounts_.join(first, true()))
        .order_by(first.c.at)
        .offset(step - 1)
        .limit(1)
    ).scalar_one_or_none()
    if at is None:
        return until
    return min(max(at, start + timedelta(microseconds=1)), until)


def _keep(moves: dict[int, LedgerMove], unfed: dict[int, LedgerMove], r: Row[Any]) -> None:
    if r.id not in moves:
        moves[r.id] = unfed[r.id] = _move(r)


def _read_step(
    conn: Connection,
    frontier: dict[UUID, datetime],
    pending: set[tuple[UUID, datetime]],
    moves: dict[int, LedgerMove],
    unfed: dict[int, LedgerMove],
    *,
    end: datetime,
    until: datetime,
    step: int,
) -> datetime:
    """Read the frontier's entries before ``end``, round by round, with every account the taint
    can reach from them before ``end``. A newly reached account can bring ``end`` forward, so
    that it too is read for about ``step`` entries; the step's ``end`` is returned. A payee
    credited at or after that ``end`` goes in ``pending``, to be read from then in a later
    step."""
    e = bank.ledger_entries
    read_from: dict[UUID, datetime] = {}
    arrivals = list(frontier.items())  # an end brought forward leaves some for later
    while frontier:
        _earliest(read_from, frontier.items())
        found = conn.execute(
            _entries().where(
                e.c.account_id.in_(list(frontier)),
                e.c.at >= min(frontier.values()),
                e.c.at < end,
            )
        ).all()
        paid: set[UUID] = set()
        for r in found:
            if r.at < frontier[r.account_id]:
                continue  # before the taint could have arrived there
            _keep(moves, unfed, r)
            if r.delta_paise < 0 and r.channel != CASH_OUT_CHANNEL:
                paid.add(r.payment_id)
        credits = (
            conn.execute(
                _entries().where(
                    e.c.payment_id.in_(list(paid)), e.c.delta_paise > 0, e.c.at < until
                )
            ).all()
            if paid
            else []
        )
        for r in credits:
            _keep(moves, unfed, r)
        arrivals.extend((r.account_id, r.at) for r in credits)
        frontier = {}
        for r in credits:
            account = r.account_id
            if r.at < end and (account not in read_from or r.at < read_from[account]):
                frontier[account] = min(frontier.get(account, r.at), r.at)
        if frontier:
            end = min(end, _step_end(conn, set(frontier), min(frontier.values()), until, step))
            frontier = {a: at for a, at in frontier.items() if at < end}
    pending.update((a, at) for a, at in arrivals if at >= end)
    return end


def load_trace_inputs(
    conn: Connection,
    source_payment_ids: Sequence[UUID],
    *,
    until: datetime,
    min_trace_paise: int,
    step: int = STEP_ENTRIES,
) -> tuple[list[SourcePayment], list[LedgerMove]]:
    """The executed source payments, and the visible ledger entries of the accounts while the
    taint in them is above the trace floor. Sources that were not executed (held, declined)
    carry no money and are left out."""
    p, e = bank.payments, bank.ledger_entries
    rows = conn.execute(
        select(p.c.id, p.c.payee_account_id, p.c.amount_paise, p.c.executed_at).where(
            p.c.id.in_(source_payment_ids), p.c.status == EXECUTED, p.c.executed_at < until
        )
    ).all()
    sources = [SourcePayment(str(r.id), str(r.payee_account_id), r.amount_paise) for r in rows]
    if not rows:
        return [], []
    tracer = Tracer(sources, min_trace_paise=min_trace_paise, cash_out_channel=CASH_OUT_CHANNEL)
    credited = set(
        conn.execute(
            select(e.c.payment_id).where(
                e.c.payment_id.in_([r.id for r in rows]), e.c.delta_paise > 0, e.c.at < until
            )
        ).scalars()
    )
    tracer.arrive_unseen(str(r.id) for r in rows if r.id not in credited)
    # Accounts the taint reaches from a time on, not read from then yet: the sources' payees
    # first, then each payee credited after the step that found it.
    # Every arrival is kept: an account the taint left can be reached again later.
    pending = {(r.payee_account_id, r.executed_at) for r in rows}
    moves: dict[int, LedgerMove] = {}
    unfed: dict[int, LedgerMove] = {}  # read, not fed to the tracer yet
    start = min(at for _, at in pending)
    while start < until:
        # The accounts holding taint are read from the step's start; the others once reached.
        followed = dict.fromkeys((UUID(a) for a in tracer.holding), start)
        _earliest(followed, pending)
        if not followed:
            break
        # With nothing holding taint, jump to the next arrival rather than step through the
        # pending accounts' history before it (a no-op while any account holds taint).
        start = min(followed.values())
        end = _step_end(conn, set(followed), start, until, step)
        frontier = {a: at for a, at in followed.items() if at < end}
        pending = {(a, at) for a, at in pending if at >= end}
        end = _read_step(conn, frontier, pending, moves, unfed, end=end, until=until, step=step)
        # Feed the payments that started before the step's end, each with all its entries;
        # entries read past an end that came forward wait for their own step.
        first: dict[str, int] = {}
        for m in unfed.values():
            first[m.payment_id] = min(first.get(m.payment_id, m.at_us), m.at_us)
        due = [m for m in unfed.values() if first[m.payment_id] < to_us(end)]
        tracer.feed(due)
        for m in due:
            del unfed[m.entry_id]
        start = end
    return sources, sorted(moves.values(), key=lambda m: (m.at_us, m.entry_id))
