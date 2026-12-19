"""CFCFRMS tickets, lien release and closing operations (docs/10 §5 steps 4, 6, 7; docs/05 §6;
docs/14 §9; #113).

``process_tickets`` settles the tickets still SENT_SIMULATED, oldest sent first, at most
``limit`` per call (bounded after #263; the next ``CHASE_RETRACE`` run carries on):
- **Acknowledged** once the simulated CFCFRMS latency has passed (``AckDelay``: docs/14 §9,
  ``delphi.sim.external.cfcfrms_ack_delay``, one stream per ticket; 10% never acknowledge).
  The external bank then honours the lien for min(the approved amount, the balance at that
  moment): PLACED, or FAILED_FUNDS_MOVED at 0.
- **Expired** once ``ticket_expiry_min`` has passed without an acknowledgement: the lien is
  FAILED_NO_RESPONSE. Expiry needs no simulator: with no dataset seeded (no ``AckDelay``),
  tickets still expire.

A ticket also settles after its operation was closed by hand: the external bank acts on the
request it was sent, so a lien it places stays under periodic review and is released with
``release_lien`` (docs/10 §5).

``close_due_operations`` closes an OPEN operation once its golden hour has ended and no ticket is
still SENT_SIMULATED (step 7). ``close_operation`` is the manual close, at any time, and
``release_lien`` releases a PLACED lien with a reason (PLACED → RELEASED).

All of them run in the caller's transaction. ``CHASE_RETRACE`` (docs/04 §5.4) calls the first
two; re-tracing open operations (step 5) joins it with the live mule movement (#114).
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import timedelta
from functools import cache
from typing import Any
from uuid import UUID

from sqlalchemy import exists, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from delphi.chase.operations import (
    CandidateSource,
    active_liens_paise,
    current_metrics,
    lock_lien_accounts,
    retrace_due,
)
from delphi.chase.tables import cfcfrms_tickets, chase_operations, liens
from delphi.kb.store import get_version
from delphi.platform.audit import ActorType, record
from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, NotFoundError, ProblemCode
from delphi.platform.events import EventType, publish
from delphi.platform.jobs import JobContext
from delphi.platform.locks import CHASE_RETRACE_LOCK_KEY
from delphi.sim import api as bank

AckDelay = Callable[[str], timedelta | None]
"""The ticket's simulated acknowledgement delay (None: never acknowledged)."""

SENT = "SENT_SIMULATED"


def _scale(demo_time: bool, kb: Any) -> float:
    return float(kb.config.time.demo_time_scale) if demo_time else 1.0


def _balance(session: Session, account_id: UUID) -> int:
    a = bank.accounts.c
    value = session.execute(select(a.balance_paise).where(a.id == account_id)).scalar_one()
    return int(value)


def _lien_event(session: Session, lien_id: UUID, operation_id: UUID, status: str) -> None:
    publish(
        session,
        EventType.CHASE_LIEN_UPDATED,
        str(lien_id),
        {"operation_id": str(operation_id), "lien_id": str(lien_id), "status": status},
    )


def process_tickets(
    session: Session,
    clock: Clock,
    *,
    ack_delay: AckDelay | None,
    limit: int,
    demo_time: bool = False,
    changed: set[UUID] | None = None,
) -> Mapping[str, int]:
    """Acknowledge or expire the due tickets among the ``limit`` oldest SENT ones (``ack_delay``
    None: none is acknowledged, but they still expire). A ticket of a closed operation settles
    too, and that operation's stored metrics are refreshed. Returns the counts, and adds the
    operations of the settled tickets to ``changed``."""
    now = clock.now()
    t, lien = cfcfrms_tickets.c, liens.c
    rows = session.execute(
        select(
            t.id,
            t.lien_id,
            t.sent_at,
            lien.account_id,
            lien.amount_paise,
            lien.operation_id,
            chase_operations.c.kb_version_id,
        )
        .join(liens, lien.id == t.lien_id)
        .join(chase_operations, chase_operations.c.id == lien.operation_id)
        .where(t.status == SENT)
        .order_by(t.sent_at, t.id)
        .limit(limit)
        .with_for_update(of=cfcfrms_tickets, skip_locked=True)
    ).all()
    counts = {"acknowledged": 0, "expired": 0}
    settled: set[UUID] = set()
    kbs: dict[int, Any] = {}

    def kb_of(row: Any) -> Any:
        if row.kb_version_id not in kbs:
            version = get_version(session, row.kb_version_id)
            assert version is not None
            kbs[row.kb_version_id] = version.kb
        return kbs[row.kb_version_id]

    def ack_due(row: Any) -> bool:
        delay = ack_delay(str(row.id)) if ack_delay is not None else None
        return delay is not None and row.sent_at + delay * _scale(demo_time, kb_of(row)) <= now

    acknowledging = {row.id for row in rows if ack_due(row)}
    # FR-CHS-05 across operations: an acknowledged lien takes at most the balance less the
    # account's other active liens, under the same per-account lock as approval (#250 review).
    # Only the accounts of tickets acknowledged now are locked, so a ticket not yet due never
    # holds an account an approval is waiting for (#253 review).
    lock_lien_accounts(session, [r.account_id for r in rows if r.id in acknowledging])
    for row in rows:
        kb = kb_of(row)
        scale = _scale(demo_time, kb)
        if row.id in acknowledging:
            others = active_liens_paise(session, [row.account_id], excluding=row.lien_id)
            headroom = _balance(session, row.account_id) - others.get(row.account_id, 0)
            amount = max(min(int(row.amount_paise), headroom), 0)
            placed = amount > 0
            status = "PLACED" if placed else "FAILED_FUNDS_MOVED"
            session.execute(
                update(cfcfrms_tickets)
                .where(t.id == row.id)
                .values(status="ACKNOWLEDGED", acknowledged_at=now)
            )
            session.execute(
                update(liens)
                .where(lien.id == row.lien_id)
                .values(
                    status=status,
                    amount_paise=amount,
                    placed_at=now if placed else None,
                    review_due_at=(
                        now + timedelta(days=kb.regulatory.chase.lien_review_interval_days)
                        if placed
                        else None
                    ),
                )
            )
            counts["acknowledged"] += 1
        elif now >= row.sent_at + timedelta(minutes=kb.config.chase.ticket_expiry_min * scale):
            status = "FAILED_NO_RESPONSE"
            session.execute(update(cfcfrms_tickets).where(t.id == row.id).values(status="EXPIRED"))
            session.execute(update(liens).where(lien.id == row.lien_id).values(status=status))
            counts["expired"] += 1
        else:
            continue
        record(
            session,
            clock,
            actor_type=ActorType.SYSTEM,
            actor_id=None,
            action="chase.ticket.settled",
            entity_type="lien",
            entity_id=str(row.lien_id),
            payload={"ticket_id": str(row.id), "lien_status": status},
        )
        _lien_event(session, row.lien_id, row.operation_id, status)
        settled.add(row.operation_id)
    _refresh_closed(session, settled)
    if changed is not None:
        changed |= settled
    return counts


def _refresh_closed(session: Session, operation_ids: set[UUID]) -> None:
    """A ticket may settle after its operation closed (docs/10 §5 lets it), and a closed
    operation is never re-traced, so its stored metrics are refreshed here: a lien placed
    after a manual close still reaches the recovery ratio and the tracing delay (#258 review)."""
    if not operation_ids:
        return
    c = chase_operations.c
    closed = session.execute(
        select(chase_operations)
        .where(c.id.in_(sorted(operation_ids, key=str)), c.status == "CLOSED")
        .order_by(c.id)
    ).all()
    for op in closed:
        session.execute(
            update(chase_operations)
            .where(c.id == op.id)
            .values(metrics=current_metrics(session, op), version=op.version + 1)
        )
    for op in closed:
        publish(session, EventType.CHASE_UPDATED, str(op.id), {"operation_id": str(op.id)})


def _close(session: Session, clock: Clock, op: Any, *, by: UUID | None, reason: str) -> None:
    """A closed operation is never re-traced, so its metrics are computed here, from its liens
    as they are now: a ticket acknowledged in the same transaction counts (#258 review).

    The audit record comes first, and the metrics after it. A ticket settlement takes the audit
    lock (its own ``record``) and holds it until it commits, so a close that waits for it then
    reads the lien that settlement placed; and a close that commits first is seen, CLOSED, by
    that settlement's ``_refresh_closed``. Either way the stored metrics include the lien. The
    lock order doesn't change: a settlement only touches this row once the close has committed
    (#258 CodeRabbit finding)."""
    record(
        session,
        clock,
        actor_type=ActorType.USER if by else ActorType.SYSTEM,
        actor_id=str(by) if by else None,
        action="chase.operation.closed",
        entity_type="chase_operation",
        entity_id=str(op.id),
        payload={"reason": reason},
    )
    session.execute(
        update(chase_operations)
        .where(chase_operations.c.id == op.id)
        .values(status="CLOSED", metrics=current_metrics(session, op), version=op.version + 1)
    )
    publish(session, EventType.CHASE_UPDATED, str(op.id), {"operation_id": str(op.id)})


def close_due_operations(
    session: Session, clock: Clock, *, limit: int, changed: set[UUID] | None = None
) -> int:
    """Step 7: OPEN operations past their golden hour with no ticket still pending, at most
    ``limit``. An operation another transaction holds (an approval) is skipped, not waited
    for, so this can't deadlock with an approval that holds it and waits for an account lock
    the ticket pass took (#253 review); the next run closes it. The closed operations are
    added to ``changed``."""
    now = clock.now()
    c, t, lien = chase_operations.c, cfcfrms_tickets.c, liens.c
    pending = (
        exists()
        .where(lien.operation_id == c.id, t.lien_id == lien.id, t.status == SENT)
        .correlate(chase_operations)
    )
    due = session.execute(
        select(chase_operations)
        .where(c.status == "OPEN", c.golden_hour_ends_at <= now, ~pending)
        .order_by(c.golden_hour_ends_at, c.id)
        .limit(limit)
        .with_for_update(of=chase_operations, skip_locked=True)
    ).all()
    for op in due:
        _close(session, clock, op, by=None, reason="GOLDEN_HOUR_ELAPSED")
    if changed is not None:
        changed |= {op.id for op in due}
    return len(due)


def close_duplicate_open_operations(session: Session, clock: Clock) -> int:
    """docs/10 §1, #449: a complaint left with more than one OPEN chase (from before #442, or
    from a pod without its check) keeps its oldest, the one a later start's 409 would have
    named, and the others are closed as a close by the system is, reason DUPLICATE_OPEN.
    Migration 0033 runs this before it adds the partial unique that keeps it so. Returns how
    many were closed."""
    c = chase_operations.c
    rank = (
        func.row_number().over(partition_by=c.complaint_id, order_by=(c.created_at, c.id))
    ).label("rank")
    ranked = select(c.id, rank).where(c.status == "OPEN", c.complaint_id.is_not(None)).subquery()
    duplicates = session.execute(
        select(chase_operations)
        .where(c.id.in_(select(ranked.c.id).where(ranked.c.rank > 1)))
        .order_by(c.id)
        .with_for_update()
    ).all()
    for op in duplicates:
        _close(session, clock, op, by=None, reason="DUPLICATE_OPEN")
    return len(duplicates)


def close_operation(session: Session, clock: Clock, operation_id: UUID, *, by: UUID) -> None:
    """Manual close, allowed at any time (docs/10 §5 step 7)."""
    op = session.execute(
        select(chase_operations).where(chase_operations.c.id == operation_id).with_for_update()
    ).one_or_none()
    if op is None:
        raise NotFoundError("No chase operation with this id.")
    if op.status == "CLOSED":
        raise DelphiError(
            "The operation is already closed.", code=ProblemCode.INVALID_STATE_TRANSITION
        )
    _close(session, clock, op, by=by, reason="MANUAL")


def release_lien(
    session: Session, clock: Clock, operation_id: UUID, lien_id: UUID, *, by: UUID, reason: str
) -> None:
    """docs/05 §6: PLACED → RELEASED, with the reason."""
    if not reason.strip():
        raise DelphiError("A release needs a reason.", code=ProblemCode.VALIDATION_FAILED)
    row = session.execute(
        select(liens)
        .where(liens.c.id == lien_id, liens.c.operation_id == operation_id)
        .with_for_update()
    ).one_or_none()
    if row is None:
        raise NotFoundError("No lien with this id in this operation.")
    if row.status != "PLACED":
        raise DelphiError(
            f"A {row.status} lien cannot be released.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    session.execute(
        update(liens)
        .where(liens.c.id == lien_id)
        .values(status="RELEASED", released_at=clock.now(), release_reason=reason.strip())
    )
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(by),
        action="chase.lien.released",
        entity_type="lien",
        entity_id=str(lien_id),
        payload={"operation_id": str(operation_id), "reason": reason.strip()},
    )
    _lien_event(session, lien_id, operation_id, "RELEASED")


@dataclass(frozen=True, slots=True)
class ChaseRetraceJob:
    """``CHASE_RETRACE`` (docs/04 §5.4): settle due tickets, close due operations, then
    re-trace the open ones whose interval has passed (#114)."""

    sessions: sessionmaker[Session]
    clock: Clock
    ack_delay: Callable[[Session], AckDelay | None]
    tickets_per_run: int
    retrace_batch: int
    retrace_max_per_run: int
    # The same source as the api's (#112), passed in: no default, so the worker can't fall back
    # to unscored candidates while the api scores them (#323).
    candidates: CandidateSource
    # Told, after the commit, which operations a run settled or closed (#512: the DD packs of
    # the cases that show them). The chase does not know the Navigator, so the caller wires it.
    on_changed: Callable[[Collection[UUID]], None]
    demo_time: bool = False

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        counts = self._settle_and_close()
        counts["retraced"] = 0
        # Re-traces after #263: one transaction per batch of at most retrace_batch operations,
        # bounded (bound_trace), under lock 56, which skips while another run holds it; at most
        # retrace_max_per_run per run, the next run carrying on (#258 review).
        while counts["retraced"] < self.retrace_max_per_run:
            room = min(self.retrace_batch, self.retrace_max_per_run - counts["retraced"])
            with self.sessions.begin() as session:
                got = session.execute(
                    select(func.pg_try_advisory_xact_lock(CHASE_RETRACE_LOCK_KEY))
                ).scalar_one()
                if not got:
                    counts["retrace_skipped"] = "busy"
                    break
                done = retrace_due(session, self.clock, self.candidates, limit=room)
            counts["retraced"] += done
            if done < room:
                break
        return counts

    def _settle_and_close(self) -> dict[str, Any]:
        changed: set[UUID] = set()
        with self.sessions.begin() as session:
            counts: dict[str, Any] = dict(
                process_tickets(
                    session,
                    self.clock,
                    ack_delay=self.ack_delay(session),
                    limit=self.tickets_per_run,
                    demo_time=self.demo_time,
                    changed=changed,
                )
            )
            counts["closed"] = close_due_operations(
                session, self.clock, limit=self.tickets_per_run, changed=changed
            )
        if changed:
            self.on_changed(changed)
        return counts


def simulated_ack_delay(session: Session) -> AckDelay | None:
    """The simulator's CFCFRMS (docs/14 §9), seeded by the bank's dataset; None before a seed."""
    dataset = bank.current_dataset(session)
    if dataset is None:
        return None
    config = _generator_config()
    return lambda ticket_id: bank.cfcfrms_ack_delay(config, dataset.seed, ticket_id)


@cache
def _generator_config() -> bank.GeneratorConfig:
    """Parsed once per process, not every 20 s (the file is part of the release)."""
    return bank.load_generator_config()


__all__ = [
    "AckDelay",
    "ChaseRetraceJob",
    "close_due_operations",
    "close_operation",
    "process_tickets",
    "release_lien",
    "simulated_ack_delay",
]
