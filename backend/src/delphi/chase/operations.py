"""Chase operations and liens (docs/10 §1, §5; docs/05 §6; #113).

``create_operation`` traces a reported fraud (docs/10 §3) and stores every account still holding
taint as a freeze candidate, scored (docs/10 §4, #112). Candidates come through
``CandidateSource``, so the scoring stays the owner's (#112) and a test can feed its own.

``approve_liens`` is the only way a lien comes to exist (FR-CHS-04): an investigator approves
selected candidates. For each one the amount is recomputed **at approval**, as the lower of the
traced taint and the account's balance now (FR-CHS-05), with the recorded reasons and the
payments along the taint's path as evidence (docs/10 §5 step 2).
- An internal account (`DLPH`) is liened at once: PLACED, or FAILED_FUNDS_MOVED when nothing
  is left (docs/10 §5 step 3).
- An external account gets a CFCFRMS ticket, DRAFTED then SENT_SIMULATED, and its lien waits
  as TICKET_SENT (step 4). The worker acknowledges or expires tickets (#113 PR 2).

Liens are recorded here; holding the liened money back from the account's later debits is the
live mule movement's (#114).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import Connection, Text, and_, cast, func, literal, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from delphi.chase.graph import store_flows
from delphi.chase.ledger import CASH_OUT_CHANNEL, load_trace_inputs, visible_until
from delphi.chase.metrics import LienFacts, operation_metrics
from delphi.chase.tables import cfcfrms_tickets, chase_candidates, chase_operations, liens
from delphi.chase.tracer import TraceResult, trace
from delphi.kb.model import KnowledgeBase
from delphi.kb.store import active_version, get_version
from delphi.platform.audit import ActorType, record
from delphi.platform.clock import Clock
from delphi.platform.errors import (
    DelphiError,
    InvalidStateTransitionError,
    NotFoundError,
    ProblemCode,
)
from delphi.platform.events import EventType, publish
from delphi.platform.ids import uuid7
from delphi.platform.locks import (
    COMPLAINT_CHASE_LOCK_CLASS,
    LIEN_ACCOUNT_LOCK_CLASS,
    PAYMENT_CHASE_LOCK_CLASS,
)
from delphi.sim import api as bank

PAISE_PER_INR = 100
_MS_PER_S = 1000
LOCK_NOT_AVAILABLE = "55P03"  # PostgreSQL's SQLSTATE when lock_timeout expires
EXECUTED = "EXECUTED"


@dataclass(frozen=True, slots=True)
class TracedCandidate:
    """An account still holding taint, and its score once scored (None: not scored)."""

    account_id: UUID
    hop: int
    taint_paise: int
    balance_paise: int
    p_present: float | None = None
    p_mule: float | None = None
    erv_paise: int | None = None
    wrongful_cost_paise: int | None = None
    net_paise: int | None = None
    rank: int | None = None
    recommended: bool | None = None


class CandidateSource(Protocol):
    """Turns a trace into freeze candidates (docs/10 §4). #112's scoring plugs in here."""

    def candidates(
        self, session: Session, kb: KnowledgeBase, traced: TraceResult, now: datetime
    ) -> list[TracedCandidate]: ...


class TracedOnly:
    """Candidates as the tracer gives them, unscored (docs/10 §4's floor applies)."""

    def candidates(
        self, session: Session, kb: KnowledgeBase, traced: TraceResult, now: datetime
    ) -> list[TracedCandidate]:
        floor = round(kb.config.chase.min_trace_inr * PAISE_PER_INR)
        held = {UUID(a): t for a, t in traced.taint_now.items() if t >= floor}
        balances = _balances(session, held)
        return [
            TracedCandidate(a, traced.depth[str(a)], t, balances.get(a, 0))
            for a, t in sorted(held.items(), key=lambda kv: (-kv[1], str(kv[0])))
        ]


# A backstop: the trace loader reads only while the taint lasts (#266), but an account that holds
# taint for its whole history is still read in full. The request's statements are limited the way
# the recurring jobs' are (#263): `statement_timeout` applies to each statement, not to the whole
# trace, so one slow statement fails the request instead of loading the database.
TRACE_STATEMENT_TIMEOUT = "30s"
TRACE_WORK_MEM = "16MB"


def bound_trace(session: Session) -> None:
    session.execute(text(f"SET LOCAL statement_timeout = '{TRACE_STATEMENT_TIMEOUT}'"))
    session.execute(text(f"SET LOCAL work_mem = '{TRACE_WORK_MEM}'"))


ACTIVE_LIEN_STATUSES = ("PLACED", "TICKET_SENT")  # money a lien holds, or is about to


def lock_lien_accounts(session: Session, accounts: Sequence[UUID]) -> None:
    """Serialise lien setting per account (FR-CHS-05), in a fixed order so two transactions
    locking overlapping accounts cannot deadlock. Held until the transaction ends."""
    for account in sorted(set(accounts), key=str):
        session.execute(
            select(
                func.pg_advisory_xact_lock(
                    LIEN_ACCOUNT_LOCK_CLASS, func.hashtext(cast(literal(account), Text))
                )
            )
        )


def active_liens_paise(
    session: Session, accounts: Sequence[UUID], *, excluding: UUID | None = None
) -> dict[UUID, int]:
    """Each account's money already under an active lien (PLACED or TICKET_SENT), any
    operation's; ``excluding`` leaves one lien out (the one being settled)."""
    if not accounts:
        return {}
    n = liens.c
    query = (
        select(n.account_id, func.sum(n.amount_paise))
        .where(n.account_id.in_(list(accounts)), n.status.in_(ACTIVE_LIEN_STATUSES))
        .group_by(n.account_id)
    )
    if excluding is not None:
        query = query.where(n.id != excluding)
    return {a: int(total) for a, total in session.execute(query).tuples()}


def _balances(session: Session, accounts: Mapping[UUID, Any]) -> dict[UUID, int]:
    if not accounts:
        return {}
    a = bank.accounts.c
    rows = session.execute(select(a.id, a.balance_paise).where(a.id.in_(list(accounts))))
    return {r.id: int(r.balance_paise) for r in rows}


@dataclass(frozen=True, slots=True)
class FiledComplaint:
    """A complaint (docs/10 §1) and the newest chase started from it, if any."""

    id: UUID
    victim_customer_id: UUID
    channel: str
    category: str
    reported_at: datetime
    payment_ids: tuple[UUID, ...]
    operation_id: UUID | None


def list_complaints(
    session: Session, *, victim_customer_id: UUID | None, limit: int
) -> list[FiledComplaint]:
    """The complaints filed, newest first, each with its newest chase operation (None until
    an investigator starts one, docs/10 §8): what an investigator can start a chase from."""
    c = bank.complaints.c
    o = chase_operations.c
    chase = (
        select(o.id)
        .where(o.complaint_id == c.id)
        .order_by(o.created_at.desc(), o.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    query = select(
        c.id,
        c.victim_customer_id,
        c.channel,
        c.category,
        c.reported_at,
        c.payment_ids,
        chase.label("operation_id"),
    ).order_by(c.reported_at.desc(), c.id.desc())
    if victim_customer_id is not None:
        query = query.where(c.victim_customer_id == victim_customer_id)
    return [
        FiledComplaint(
            id=r.id,
            victim_customer_id=r.victim_customer_id,
            channel=r.channel,
            category=r.category,
            reported_at=r.reported_at,
            payment_ids=tuple(r.payment_ids),
            operation_id=r.operation_id,
        )
        for r in session.execute(query.limit(limit))
    ]


class ChaseStatus(StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"


@dataclass(frozen=True, slots=True)
class ChaseSummary:
    """One chase in the list (docs/16, #529): the operation without what its trace found."""

    id: UUID
    complaint_id: UUID | None
    status: ChaseStatus
    reported_at: datetime
    reported_loss_paise: int
    golden_hour_ends_at: datetime
    last_traced_at: datetime
    created_by: UUID | None
    created_at: datetime
    version: int


def list_operations(
    session: Session,
    *,
    limit: int,
    status: ChaseStatus | None = None,
    after: tuple[datetime, UUID] | None = None,
) -> list[ChaseSummary]:
    """The chases started, newest first; ``after`` is the last one's (created_at, id) of the page
    before (docs/16 §1)."""
    c = chase_operations.c
    query = select(
        c.id,
        c.complaint_id,
        c.status,
        c.reported_at,
        c.reported_loss_paise,
        c.golden_hour_ends_at,
        c.last_traced_at,
        c.created_by,
        c.created_at,
        c.version,
    )
    if status is not None:
        query = query.where(c.status == status.value)
    if after is not None:
        at, last_id = after
        query = query.where(or_(c.created_at < at, and_(c.created_at == at, c.id < last_id)))
    rows = session.execute(query.order_by(c.created_at.desc(), c.id.desc()).limit(limit))
    return [ChaseSummary(**{**r._mapping, "status": ChaseStatus(r.status)}) for r in rows]


def _sources(
    session: Session, complaint_id: UUID | None, payment_ids: Sequence[UUID]
) -> tuple[list[UUID], datetime | None]:
    if complaint_id is None:
        return list(payment_ids), None
    c = bank.complaints.c
    row = session.execute(
        select(c.payment_ids, c.reported_at).where(c.id == complaint_id)
    ).one_or_none()
    if row is None:
        raise NotFoundError(f"No complaint {complaint_id}.")
    return list(row.payment_ids), row.reported_at


EVAL_PROFILE: bank.DatasetProfile = "eval"  # checked against the profiles by mypy


def visibility_lag(session: Session, kb: KnowledgeBase) -> float:
    """docs/10 §2: the minutes Chase lags the payment network, by the seeded dataset's profile:
    ``eval``'s lag on an `eval` dataset, ``demo``'s otherwise (`demo` and `test`)."""
    dataset = bank.current_dataset(session)
    lags = kb.config.chase.visibility_lag_min
    return lags.eval if dataset is not None and dataset.profile == EVAL_PROFILE else lags.demo


def _lock_starts(
    session: Session, lock_class: int, ids: Sequence[UUID], what: str, lock_timeout_ms: int | None
) -> None:
    """Take a start's two-key lock on each id, in id order so two starts locking overlapping ids
    cannot deadlock; held until the transaction ends. Each lock is waited for at most
    ``lock_timeout_ms`` (None: no bound), then the start answers 409 with Retry-After: the start
    it waited for is still tracing, and a retry then finds its chase. The bound covers only these
    locks: the setting goes back to its default once they are held."""
    if lock_timeout_ms is not None:
        session.execute(text(f"SET LOCAL lock_timeout = {int(lock_timeout_ms)}"))
    for held in sorted(set(ids), key=str):
        try:
            session.execute(
                select(
                    func.pg_advisory_xact_lock(lock_class, func.hashtext(cast(literal(held), Text)))
                )
            )
        except OperationalError as e:
            if getattr(e.orig, "sqlstate", None) != LOCK_NOT_AVAILABLE:
                raise
            assert lock_timeout_ms is not None  # only a lock_timeout raises it here
            raise InvalidStateTransitionError(
                f"Another start for {what} {held} is still running: try again shortly.",
                headers={"Retry-After": str(math.ceil(lock_timeout_ms / _MS_PER_S))},
            ) from e
    if lock_timeout_ms is not None:
        session.execute(text("SET LOCAL lock_timeout TO DEFAULT"))


def _refuse_a_second_open_chase(
    session: Session, complaint_id: UUID, lock_timeout_ms: int | None
) -> None:
    """409 when the complaint already has an OPEN chase (#408, docs/10 §1). Under the
    complaint's lock (``_lock_starts``): two starts at once see each other."""
    _lock_starts(session, COMPLAINT_CHASE_LOCK_CLASS, [complaint_id], "complaint", lock_timeout_ms)
    found = _open_chase(session, complaint_id)
    if found is not None:
        raise _already_open(complaint_id, found)


def _refuse_a_payment_already_chased(
    session: Session, payment_ids: Sequence[UUID], lock_timeout_ms: int | None
) -> None:
    """409 when any of the payments is in an OPEN chase's ``source_payment_ids`` (#559, docs/10
    §1): the whole start is refused, even if only some of them are. Under each payment's lock
    (``_lock_starts``), taken after the complaint's: two starts over one payment see each other.
    The database has no backstop here, unlike the complaint rule's partial unique (#449): an
    exclusion constraint on overlapping arrays needs an extension (btree_gist and intarray do not
    cover uuid[]), so the lock and this check are the rule."""
    _lock_starts(session, PAYMENT_CHASE_LOCK_CLASS, payment_ids, "payment", lock_timeout_ms)
    o = chase_operations.c
    rows = session.execute(
        select(o.id, o.source_payment_ids)
        .where(o.status == "OPEN", o.source_payment_ids.overlap(list(payment_ids)))
        .order_by(o.created_at, o.id)
    ).all()
    if not rows:
        return
    asked = set(payment_ids)
    chased = sorted({p for r in rows for p in r.source_payment_ids if p in asked}, key=str)
    payments = ", ".join(str(p) for p in chased)
    operations = ", ".join(str(r.id) for r in rows)
    raise InvalidStateTransitionError(
        f"Already in an open chase: payment {payments} (operation {operations}). Close it before"
        " starting another; a start is refused whole when any of its payments is in one."
    )


def _open_chase(session: Session, complaint_id: UUID) -> UUID | None:
    o = chase_operations.c
    found: UUID | None = session.execute(
        select(o.id).where(o.complaint_id == complaint_id, o.status == "OPEN").limit(1)
    ).scalar_one_or_none()
    return found


def _already_open(complaint_id: UUID, found: UUID | None) -> InvalidStateTransitionError:
    named = f" (operation {found})" if found is not None else ""
    return InvalidStateTransitionError(
        f"Complaint {complaint_id} already has an open chase{named}: close it"
        " before starting another."
    )


ONE_OPEN_CHASE_INDEX = "chase_operations_one_open_idx"  # migration 0033 (#449)


def _is_one_open_violation(exc: IntegrityError) -> bool:
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None) == ONE_OPEN_CHASE_INDEX


def create_operation(
    session: Session,
    clock: Clock,
    *,
    complaint_id: UUID | None,
    payment_ids: Sequence[UUID],
    created_by: UUID | None,
    source: CandidateSource,
    demo_time: bool = False,
    lock_timeout_ms: int | None = None,
    case_id: UUID | None = None,
) -> UUID:
    """docs/10 §1: an operation from a complaint (its payments) or from payment ids, traced and
    with its candidates stored. Only executed payments carry money; none is a 422. A start from
    a complaint, or over a payment, waits at most ``lock_timeout_ms`` behind another start for
    it (the api passes ``chase_start_lock_timeout_ms``; None waits as long as it takes). A
    complaint, and each payment, has at most one OPEN chase (#408, #559): a start that would make
    a second is a 409. ``case_id`` is the case a manual start came from (its payment is
    ``payment_ids``), recorded in the audit entry."""
    if (complaint_id is None) == (not payment_ids):
        raise DelphiError(
            "Give a complaint_id or payment_ids, not both.", code=ProblemCode.VALIDATION_FAILED
        )
    version = active_version(session)
    if version is None:
        raise DelphiError("No ACTIVE KB version.", code=ProblemCode.NOT_INITIALISED)
    kb = version.kb
    if complaint_id is not None:
        _refuse_a_second_open_chase(session, complaint_id, lock_timeout_ms)
    ids, complained_at = _sources(session, complaint_id, payment_ids)
    _refuse_a_payment_already_chased(session, ids, lock_timeout_ms)
    # After the locks (#408, #559): a start that waited for one that rolled back traces the
    # visibility window as it is now, not as it was when it began waiting.
    now = clock.now()
    bound_trace(session)
    sources, moves = load_trace_inputs(
        session.connection(),
        ids,
        until=visible_until(now, visibility_lag(session, kb)),
        min_trace_paise=round(kb.config.chase.min_trace_inr * PAISE_PER_INR),
    )
    if not sources:
        raise DelphiError(
            "None of these payments was executed: there is no money to chase.",
            code=ProblemCode.VALIDATION_FAILED,
        )
    traced = trace(
        sources,
        moves,
        min_trace_paise=round(kb.config.chase.min_trace_inr * PAISE_PER_INR),
        cash_out_channel=CASH_OUT_CHANNEL,
    )
    scale = kb.config.time.demo_time_scale if demo_time else 1.0
    reported_at = complained_at or now
    op_id = uuid7(unix_ms=int(now.timestamp() * 1000))
    try:
        # The database holds the rule too (#449, migration 0033's partial unique): a start that
        # took no lock (an api pod from before #442, during a rolling update) and commits first
        # fails this insert, and the start gets the same 409 as the check above gives.
        with session.begin_nested():
            session.execute(
                chase_operations.insert().values(
                    id=op_id,
                    complaint_id=complaint_id,
                    source_payment_ids=[UUID(s.payment_id) for s in sources],
                    status="OPEN",
                    reported_at=reported_at,
                    reported_loss_paise=traced.initial_paise,
                    kb_version_id=version.id,
                    golden_hour_ends_at=reported_at
                    + timedelta(minutes=kb.regulatory.chase.golden_hour_minutes * scale),
                    last_traced_at=now,
                    metrics={},
                    created_by=created_by,
                    created_at=now,
                    version=1,
                )
            )
    except IntegrityError as exc:
        if complaint_id is None or not _is_one_open_violation(exc):
            raise
        raise _already_open(complaint_id, _open_chase(session, complaint_id)) from None
    store_flows(session, op_id, traced)
    for n, c in enumerate(source.candidates(session, kb, traced, now)):
        session.execute(
            chase_candidates.insert().values(
                id=uuid7(unix_ms=int(now.timestamp() * 1000) + n + 1),
                operation_id=op_id,
                account_id=c.account_id,
                hop=c.hop,
                taint_paise=c.taint_paise,
                balance_paise=c.balance_paise,
                p_present=c.p_present,
                p_mule=c.p_mule,
                erv_paise=c.erv_paise,
                wrongful_cost_paise=c.wrongful_cost_paise,
                net_paise=c.net_paise,
                rank=c.rank,
                recommended=c.recommended,
                traced_at=now,
            )
        )
    record(
        session,
        clock,
        actor_type=ActorType.USER if created_by else ActorType.SYSTEM,
        actor_id=str(created_by) if created_by else None,
        action="chase.operation.created",
        entity_type="chase_operation",
        entity_id=str(op_id),
        payload={
            "complaint_id": str(complaint_id) if complaint_id else None,
            "case_id": str(case_id) if case_id else None,  # a manual start (#554 review)
        },
    )
    publish(session, EventType.CHASE_UPDATED, str(op_id), {"operation_id": str(op_id)})
    return op_id


def lien_amount(taint_paise: int, balance_paise: int) -> int:
    """FR-CHS-05 / docs/05 §6: at most the traced taint and at most the balance now; never the
    whole balance unless all of it is taint."""
    return max(min(taint_paise, balance_paise), 0)


def _path(traced_flows: Sequence[Any], account: str) -> list[str]:
    """The payments that carried taint into ``account`` and the accounts before it."""
    into: dict[str, list[Any]] = {}
    for f in traced_flows:
        if f.to_account_id is not None:
            into.setdefault(f.to_account_id, []).append(f)
    seen: set[str] = set()
    refs: list[str] = []
    stack = [account]
    while stack:
        current = stack.pop()
        for f in into.get(current, []):
            if f.payment_id not in seen:
                seen.add(f.payment_id)
                refs.append(f.payment_id)
                stack.append(f.from_account_id)
    return refs


def approve_liens(
    session: Session,
    clock: Clock,
    operation_id: UUID,
    candidate_ids: Sequence[UUID],
    *,
    approved_by: UUID,
) -> list[UUID]:
    """docs/10 §5 steps 1–4 for the candidates an investigator approved. Returns the liens."""
    op = session.execute(
        select(chase_operations).where(chase_operations.c.id == operation_id).with_for_update()
    ).one_or_none()
    if op is None:
        raise NotFoundError("No chase operation with this id.")
    if op.status != "OPEN":
        raise DelphiError(
            "A closed operation takes no liens.", code=ProblemCode.INVALID_STATE_TRANSITION
        )
    version = get_version(session, op.kb_version_id)
    assert version is not None
    kb = version.kb
    if not candidate_ids or len(candidate_ids) > kb.config.chase.max_liens_per_round:
        raise DelphiError(
            f"Approve 1 to {kb.config.chase.max_liens_per_round} candidates at a time.",
            code=ProblemCode.VALIDATION_FAILED,
        )
    k = chase_candidates.c
    rows = session.execute(
        select(chase_candidates).where(k.operation_id == operation_id, k.id.in_(candidate_ids))
    ).all()
    if len(rows) != len(set(candidate_ids)):
        raise NotFoundError("A candidate is not in this operation.")
    now = clock.now()
    # The taint's path for the evidence refs: re-traced as of now (docs/10 §5 step 2).
    bound_trace(session)
    sources, moves = load_trace_inputs(
        session.connection(),
        list(op.source_payment_ids),
        until=visible_until(now, visibility_lag(session, kb)),
        min_trace_paise=round(kb.config.chase.min_trace_inr * PAISE_PER_INR),
    )
    traced = trace(
        sources,
        moves,
        min_trace_paise=round(kb.config.chase.min_trace_inr * PAISE_PER_INR),
        cash_out_channel=CASH_OUT_CHANNEL,
    )
    accounts = [r.account_id for r in rows]
    # FR-CHS-05 across operations: a lien is capped by the balance less what other liens on
    # the account already hold, under a per-account lock (#250 review).
    lock_lien_accounts(session, accounts)
    held = active_liens_paise(session, accounts)
    balances = {
        a: max(b - held.get(a, 0), 0)
        for a, b in _balances(session, {a: None for a in accounts}).items()
    }
    a = bank.accounts.c
    banks = dict(
        session.execute(
            select(a.id, a.bank_code).where(a.id.in_([r.account_id for r in rows]))
        ).all()
    )
    created: list[UUID] = []
    for n, row in enumerate(sorted(rows, key=lambda r: str(r.id))):
        if session.execute(select(liens.c.id).where(liens.c.candidate_id == row.id)).first():
            raise DelphiError(
                "A candidate already has a lien.", code=ProblemCode.INVALID_STATE_TRANSITION
            )
        account = str(row.account_id)
        taint_now = traced.taint_now.get(account, 0)
        amount = lien_amount(taint_now, balances.get(row.account_id, 0))
        balances[row.account_id] = balances.get(row.account_id, 0) - amount
        refs = _path(traced.flows, account) or [str(p) for p in op.source_payment_ids]
        internal = banks[row.account_id] == bank.HOME_BANK
        p_mule = (
            f"The mule score is {row.p_mule:.2f}."
            if row.p_mule is not None
            else "The account has no mule score yet (not scored)."
        )
        reasons = (
            f"Traced ₹{taint_now / PAISE_PER_INR:,.2f} of reported fraud "
            f"{op.complaint_id or 'payments ' + ', '.join(map(str, op.source_payment_ids))} "
            f"reached this account via {row.hop} hop(s) ({' → '.join(reversed(refs))}). "
            f"{p_mule} A lien is placed on the traced amount only, per "
            f"DELPHI chase operation {operation_id}."
        )
        if internal:
            status = "PLACED" if amount > 0 else "FAILED_FUNDS_MOVED"
        else:
            status = "TICKET_SENT" if amount > 0 else "FAILED_FUNDS_MOVED"
        placed = status == "PLACED"
        lien_id = uuid7(unix_ms=int(now.timestamp() * 1000) + n)
        session.execute(
            liens.insert().values(
                id=lien_id,
                operation_id=operation_id,
                candidate_id=row.id,
                account_id=row.account_id,
                bank_code=banks[row.account_id],
                amount_paise=amount,
                taint_at_approval_paise=taint_now,
                status=status,
                recorded_reasons=reasons,
                evidence_refs=refs,
                approved_by=approved_by,
                approved_at=now,
                placed_at=now if placed else None,
                review_due_at=(
                    now + timedelta(days=kb.regulatory.chase.lien_review_interval_days)
                    if placed
                    else None
                ),
            )
        )
        if status == "TICKET_SENT":
            session.execute(
                cfcfrms_tickets.insert().values(
                    id=uuid7(unix_ms=int(now.timestamp() * 1000) + n),
                    lien_id=lien_id,
                    target_bank=banks[row.account_id],
                    status="SENT_SIMULATED",
                    payload={
                        "complaint_id": str(op.complaint_id) if op.complaint_id else None,
                        "account_id": account,
                        "bank": banks[row.account_id],
                        "amount_paise": amount,
                        "reasons": reasons,
                    },
                    sent_at=now,
                )
            )
        record(
            session,
            clock,
            actor_type=ActorType.USER,
            actor_id=str(approved_by),
            action="chase.lien.approved",
            entity_type="lien",
            entity_id=str(lien_id),
            payload={"operation_id": str(operation_id), "status": status, "amount_paise": amount},
        )
        publish(
            session,
            EventType.CHASE_LIEN_UPDATED,
            str(lien_id),
            {"operation_id": str(operation_id), "lien_id": str(lien_id), "status": status},
        )
        created.append(lien_id)
    session.execute(
        update(chase_operations)
        .where(chase_operations.c.id == operation_id)
        .values(version=op.version + 1)
    )
    return created


def placed_lien_totals(conn: Connection, account_ids: Iterable[UUID]) -> dict[UUID, int]:
    """Each account's liened amount: the sum of its PLACED liens (the simulator honours them,
    docs/14 §9)."""
    ids = list(account_ids)
    if not ids:
        return {}
    lien = liens.c
    rows = conn.execute(
        select(lien.account_id, func.sum(lien.amount_paise))
        .where(lien.account_id.in_(ids), lien.status == "PLACED")
        .group_by(lien.account_id)
    )
    return {r[0]: int(r[1]) for r in rows}


def current_metrics(session: Session, op: Any) -> dict[str, Any]:
    """The operation's §6 metrics, from each lien's taint at approval: re-traces overwrite the
    candidates' taint, so it can't come from there (#258 review)."""
    lien = liens.c
    rows = session.execute(
        select(lien.amount_paise, lien.status, lien.placed_at, lien.taint_at_approval_paise).where(
            lien.operation_id == op.id
        )
    ).all()
    return dict(
        operation_metrics(
            reported_at=op.reported_at,
            golden_hour_ends_at=op.golden_hour_ends_at,
            reported_loss_paise=op.reported_loss_paise,
            liens=[LienFacts(int(r[0]), r[1], r[2], int(r[3])) for r in rows],
        )
    )


@dataclass(frozen=True, slots=True)
class GoldenHour:
    """One chase's golden hour: its recovery ratio, and whether the hour is still running."""

    recovery_ratio: float
    running: bool


def last_golden_hour(session: Session, now: datetime) -> GoldenHour | None:
    """The golden hour of the chase started last, for the Overview (docs/22 §7, #527); None
    when there is no chase. An open chase counts: its ratio is what has been recovered so far.
    Computed from the liens, since the stored metrics are written only when the operation is
    re-traced, settled or closed."""
    c = chase_operations.c
    op = session.execute(
        select(chase_operations).order_by(c.created_at.desc(), c.id.desc()).limit(1)
    ).one_or_none()
    if op is None:
        return None
    return GoldenHour(
        recovery_ratio=float(current_metrics(session, op)["golden_hour_recovery_ratio"]),
        running=now < op.golden_hour_ends_at,
    )


def due_for_retrace(session: Session, now: datetime, *, limit: int) -> list[Any]:
    """The OPEN operations last traced ``retrace_interval_min`` (their KB version's) ago or more,
    least recently traced first, at most ``limit``, locked; one another transaction holds is
    skipped. The interval is applied in SQL, per KB version (there are few)."""
    c = chase_operations.c
    versions = session.execute(
        select(c.kb_version_id).where(c.status == "OPEN").distinct()
    ).scalars()
    cutoffs = []
    for version_id in versions:
        version = get_version(session, version_id)
        assert version is not None
        interval = timedelta(minutes=version.kb.config.chase.retrace_interval_min)
        cutoffs.append(and_(c.kb_version_id == version_id, c.last_traced_at <= now - interval))
    if not cutoffs:
        return []
    return list(
        session.execute(
            select(chase_operations)
            .where(c.status == "OPEN", or_(*cutoffs))
            .order_by(c.last_traced_at, c.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        ).all()
    )


def retrace_due(session: Session, clock: Clock, source: CandidateSource, *, limit: int) -> int:
    """docs/10 §5 step 5: re-trace up to ``limit`` due OPEN operations (``due_for_retrace``), in
    the caller's transaction, which ``bound_trace`` bounds. New candidates appear, existing ones
    get their taint, balance and score now, and those the trace left get taint 0 and no score;
    liens are not changed. The operation's metrics are
    refreshed. Their CHASE_UPDATED events are published together at the end. Returns how many
    re-traced."""
    now = clock.now()
    bound_trace(session)
    retraced: list[UUID] = []
    for op in due_for_retrace(session, now, limit=limit):
        version = get_version(session, op.kb_version_id)
        assert version is not None
        kb = version.kb
        floor = round(kb.config.chase.min_trace_inr * PAISE_PER_INR)
        sources, moves = load_trace_inputs(
            session.connection(),
            list(op.source_payment_ids),
            until=visible_until(now, visibility_lag(session, kb)),
            min_trace_paise=floor,  # the bounded loader (#266)
        )
        traced = trace(
            sources,
            moves,
            min_trace_paise=floor,
            cash_out_channel=CASH_OUT_CHANNEL,
        )
        for n, c in enumerate(source.candidates(session, kb, traced, now)):
            values = {
                "hop": c.hop,
                "taint_paise": c.taint_paise,
                "balance_paise": c.balance_paise,
                "p_present": c.p_present,
                "p_mule": c.p_mule,
                "erv_paise": c.erv_paise,
                "wrongful_cost_paise": c.wrongful_cost_paise,
                "net_paise": c.net_paise,
                "rank": c.rank,
                "recommended": c.recommended,
                "traced_at": now,
            }
            session.execute(
                pg_insert(chase_candidates)
                .values(
                    id=uuid7(unix_ms=int(now.timestamp() * 1000) + n + 1),
                    operation_id=op.id,
                    account_id=c.account_id,
                    **values,
                )
                .on_conflict_do_update(index_elements=["operation_id", "account_id"], set_=values)
            )
        store_flows(session, op.id, traced)
        # An account this trace no longer returns (its taint moved on, or fell below the floor)
        # keeps its row, which its liens point at, but holds no taint now: taint 0 and unscored,
        # so it is neither ranked nor recommended. Its hop, balance and traced_at stay those of
        # the last trace that found taint there (#323).
        k = chase_candidates.c
        session.execute(
            update(chase_candidates)
            .where(k.operation_id == op.id, k.traced_at < now)
            .values(
                taint_paise=0,
                p_present=None,
                p_mule=None,
                erv_paise=None,
                wrongful_cost_paise=None,
                net_paise=None,
                rank=None,
                recommended=None,
            )
        )
        session.execute(
            update(chase_operations)
            .where(chase_operations.c.id == op.id)
            .values(
                last_traced_at=now, metrics=current_metrics(session, op), version=op.version + 1
            )
        )
        retraced.append(op.id)
    # Published after every trace, still in this transaction: `publish` holds the outbox lock
    # until commit, so publishing per operation would make every other publisher wait through
    # the rest of the batch's traces (#285, #258 review).
    for op_id in retraced:
        publish(session, EventType.CHASE_UPDATED, str(op_id), {"operation_id": str(op_id)})
    return len(retraced)
