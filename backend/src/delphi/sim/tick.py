"""Live mule movement: ``SIM_TICK`` step 1 (docs/14 §8, docs/10 §5, FR-CHS-08, #114).

The generator leaves the mule rings' payments that fall after the history in
``bank.sim_schedule`` (TRANSFER rows, docs/14 §4). Each tick executes the rows now due, in due
order: the payment is written EXECUTED with both ledger entries, so Chase's tracer sees the money
move on. **A placed lien is honoured** (docs/14 §9, "external banks"): the mule can move only
what its account holds beyond the liened amount, so a transfer moves ``min(amount, balance −
held)`` and nothing when that is 0. The row is then done either way: the mule tries once.

The payment's id is the schedule row's, so a tick that dies before committing is redone exactly.
Runs as ``delphi_sim`` in the caller's transaction. One tick runs at a time (advisory lock
``SIM_TICK_LOCK_KEY``): two overlapping ticks could otherwise run a funding transfer and the one
that spends it out of order (#323). A tick that finds the lock taken moves nothing; the next
one carries on. Step 2, the background payments (#101), is ``delphi.sim.background``: it runs
after step 1, in its own transaction, and its payments' sessions start once it has committed.
Step 3 (the CFCFRMS acknowledgements) is done by ``CHASE_RETRACE`` (#113).
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, Engine, Text, cast, func, literal, select, update

from delphi.platform.clock import Clock
from delphi.platform.jobs import JobContext
from delphi.platform.locks import LIEN_ACCOUNT_LOCK_CLASS, SIM_TICK_LOCK_KEY
from delphi.sim.background import BackgroundTraffic
from delphi.sim.bank import accounts, ledger_entries, payments, sim_schedule

TRANSFER = "TRANSFER"
EXECUTED = "EXECUTED"
LIVE = "SIM_LIVE"
BATCH = 500  # rows per tick: a long outage catches up over several ticks

HeldPaise = Callable[[Connection, Iterable[UUID]], Mapping[UUID, int]]
"""Each account's liened amount (the sum of its PLACED liens): Chase's, read by the caller."""


@dataclass(frozen=True, slots=True)
class Moved:
    schedule_id: UUID
    payer_account_id: UUID
    payee_account_id: UUID
    requested_paise: int
    moved_paise: int


def _balance(conn: Connection, account_id: UUID) -> int:
    value = conn.execute(
        select(accounts.c.balance_paise).where(accounts.c.id == account_id).with_for_update()
    ).scalar_one()
    return int(value)


def _move(conn: Connection, account_id: UUID, delta: int) -> int:
    a = accounts.c
    return int(
        conn.execute(
            update(accounts)
            .where(a.id == account_id)
            .values(balance_paise=a.balance_paise + delta, version=a.version + 1)
            .returning(a.balance_paise)
        ).scalar_one()
    )


def advance_transfers(
    conn: Connection, clock: Clock, *, held: HeldPaise, only: Collection[UUID] | None = None
) -> list[Moved]:
    """Execute the TRANSFER rows due now (oldest first, at most ``BATCH``); nothing while
    another tick holds the lock. ``only`` limits it to those rows (S-3's own, #401)."""
    if not conn.execute(select(func.pg_try_advisory_xact_lock(SIM_TICK_LOCK_KEY))).scalar_one():
        return []
    s = sim_schedule.c
    due = select(s.id, s.due_at, s.payload).where(
        s.kind == TRANSFER, s.done_at.is_(None), s.due_at <= clock.now()
    )
    if only is not None:
        due = due.where(s.id.in_(list(only)))
    rows = conn.execute(
        due.order_by(s.due_at, s.id).limit(BATCH).with_for_update(skip_locked=True)
    ).all()
    payers = {UUID(str(r.payload["payer_account_id"])) for r in rows}
    # The same per-account locks as a lien's approval and acknowledgement (FR-CHS-05), taken
    # before reading what is liened, in a fixed order: an approval racing this tick waits, so
    # a transfer never moves money a lien set meanwhile holds (#258 review).
    for payer in sorted(payers, key=str):
        conn.execute(
            select(
                func.pg_advisory_xact_lock(
                    LIEN_ACCOUNT_LOCK_CLASS, func.hashtext(cast(literal(payer), Text))
                )
            )
        )
    liened = dict(held(conn, payers)) if payers else {}
    # Stamped after the rows are locked, not with the due cutoff read before: a seed committed in
    # between gets a reset marker later than that cutoff, and the reset deletes what was created
    # after its marker, so these rows must not look older than the seed (#323).
    now = clock.now()
    moved: list[Moved] = []
    for r in rows:
        payer = UUID(str(r.payload["payer_account_id"]))
        payee = UUID(str(r.payload["payee_account_id"]))
        requested = int(r.payload["amount_paise"])
        available = _balance(conn, payer) - liened.get(payer, 0)
        amount = max(min(requested, available), 0)
        if amount > 0:
            conn.execute(
                payments.insert().values(
                    id=r.id,
                    payer_account_id=payer,
                    payee_account_id=payee,
                    amount_paise=amount,
                    channel=str(r.payload["channel"]),
                    initiated_at=r.due_at,
                    status=EXECUTED,
                    origin=LIVE,
                    executed_at=r.due_at,
                    created_at=now,
                )
            )
            for account, delta in ((payer, -amount), (payee, amount)):
                after = _move(conn, account, delta)
                conn.execute(
                    ledger_entries.insert().values(
                        account_id=account,
                        payment_id=r.id,
                        delta_paise=delta,
                        balance_after_paise=after,
                        at=r.due_at,
                    )
                )
        conn.execute(update(sim_schedule).where(s.id == r.id).values(done_at=now))
        moved.append(Moved(r.id, payer, payee, requested, amount))
    return moved


@dataclass(frozen=True, slots=True)
class SimTickJob:
    """``SIM_TICK`` (every 10 s, docs/04 §5.4): step 1, the mule network's due transfers;
    step 2, the background payments, when ``background`` is set (docs/14 §8)."""

    sim_engine: Engine
    clock: Clock
    held: HeldPaise
    background: BackgroundTraffic | None = None

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        with self.sim_engine.begin() as conn:
            moved = advance_transfers(conn, self.clock, held=self.held)
        made: list[UUID] = []
        if self.background is not None:
            with self.sim_engine.begin() as conn:
                made = self.background.make(conn, ctx.job.id, self.clock)
            for payment_id in made:  # committed: the runner reads the payment and its telemetry
                self.background.submit(payment_id)
        return {
            "transfers": len(moved),
            "held_back_paise": sum(m.requested_paise - m.moved_paise for m in moved),
            "background_payments": len(made),
        }
