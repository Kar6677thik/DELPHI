"""Read models of Guardian sessions for the API and the monitor (docs/16 "Guardian", docs/08 §6).

Plain reads over `guardian_sessions` and `probe_runs` (and the payment they decide), newest
first, keyset-paged on ``(started_at, id)``. Nothing here changes a session.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Connection,
    Float,
    Select,
    Text,
    and_,
    any_,
    bindparam,
    cast,
    column,
    exists,
    func,
    literal,
    null,
    or_,
    select,
    true,
    tuple_,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session

from delphi.guardian.store import SessionStatus
from delphi.guardian.tables import guardian_sessions, probe_runs
from delphi.kb.model import UNEXPLAINED
from delphi.platform.labels import labels
from delphi.sim import api as bank


@dataclass(frozen=True, slots=True)
class SessionCursor:
    started_at: datetime
    id: UUID


@dataclass(frozen=True, slots=True)
class SessionFilter:
    status: str | None = None
    decision: str | None = None
    unexplained: bool | None = None
    mode: str | None = None
    started_from: datetime | None = None  # inclusive
    started_to: datetime | None = None  # exclusive


@dataclass(frozen=True, slots=True)
class SessionRow:
    """One session with everything the monitor shows (the row's columns as stored)."""

    id: UUID
    payment: bank.PaymentView
    status: str
    decision: str | None
    terminal_reason: str | None
    kb_version_id: int
    prior: Mapping[str, float] | None
    p_model: Mapping[str, float] | None
    anomaly_percentile: float | None
    open_mass: float | None
    top_features: Sequence[Mapping[str, Any]]
    prior_source: str  # MODEL or STORY_SCRIPT (#291)
    posterior: Mapping[str, float] | None
    risk_by_decision: Mapping[str, float] | None
    unexplained: bool
    mode: str
    started_at: datetime
    decided_at: datetime | None
    case_id: UUID | None
    baselines: Mapping[str, str] | None
    dd_pack_complete: bool
    version: int


def _row(row: Any, payment: bank.PaymentView) -> SessionRow:
    return SessionRow(
        id=row.id,
        payment=payment,
        status=row.status,
        decision=row.decision,
        terminal_reason=row.terminal_reason,
        kb_version_id=row.kb_version_id,
        prior=row.prior,
        p_model=row.p_model,
        anomaly_percentile=row.anomaly_percentile,
        open_mass=row.open_mass,
        top_features=row.top_features or (),
        prior_source=row.prior_source,
        posterior=row.posterior,
        risk_by_decision=row.risk_by_decision,
        unexplained=row.unexplained,
        mode=row.mode,
        started_at=row.started_at,
        decided_at=row.decided_at,
        case_id=row.case_id,
        baselines=row.baseline_decisions,
        dd_pack_complete=row.dd_pack_complete,
        version=row.version,
    )


def list_sessions(
    conn: Connection | Session,
    *,
    limit: int,
    after: SessionCursor | None = None,
    where: SessionFilter = SessionFilter(),  # frozen, so a shared default is safe
) -> list[SessionRow]:
    """Newest first. ``after`` continues a page (strictly older than the cursor)."""
    gs = guardian_sessions.c
    query = select(guardian_sessions)
    if where.status is not None:
        query = query.where(gs.status == where.status)
    if where.decision is not None:
        query = query.where(gs.decision == where.decision)
    if where.mode is not None:
        query = query.where(gs.mode == where.mode)
    if where.unexplained is not None:
        query = query.where(gs.unexplained.is_(where.unexplained))
    if where.started_from is not None:
        query = query.where(gs.started_at >= where.started_from)
    if where.started_to is not None:
        query = query.where(gs.started_at < where.started_to)
    if after is not None:
        query = query.where(
            or_(
                gs.started_at < after.started_at,
                and_(gs.started_at == after.started_at, gs.id < after.id),
            )
        )
    rows = conn.execute(query.order_by(gs.started_at.desc(), gs.id.desc()).limit(limit)).all()
    payments = bank.get_payments(conn, [r.payment_id for r in rows])
    return [_row(r, payments[r.payment_id]) for r in rows if r.payment_id in payments]


def get_session_row(conn: Connection | Session, session_id: UUID) -> SessionRow | None:
    row = conn.execute(
        select(guardian_sessions).where(guardian_sessions.c.id == session_id)
    ).one_or_none()
    if row is None:
        return None
    payment = bank.get_payment(conn, row.payment_id)
    return None if payment is None else _row(row, payment)


def probe_run_rows(conn: Connection | Session, session_id: UUID) -> list[Any]:
    """Every probe run of the session in order, with all its stored columns."""
    pr = probe_runs.c
    return list(
        conn.execute(select(probe_runs).where(pr.session_id == session_id).order_by(pr.seq))
    )


def unexplained_sessions_query(since: datetime | None = None) -> Select[Any]:
    """docs/11 §1, the Scout's queue source: decided sessions whose terminal posterior was
    flagged unexplained, as ``(subject_type, subject_id, entered_at, p_unexplained,
    payment_id, account_id)``. A query, so the Scout bounds and pages it in SQL; it uses the
    partial index on ``decided_at WHERE unexplained`` (0020). The filter is the bare column, not
    ``IS true``, which PostgreSQL can't match to that index condition (#254 review)."""
    gs = guardian_sessions.c
    query = select(
        literal("GUARDIAN_SESSION").label("subject_type"),
        gs.id.label("subject_id"),
        gs.decided_at.label("entered_at"),
        func.coalesce(gs.posterior["UNEXPLAINED"].as_float(), 0.0).label("p_unexplained"),
        gs.payment_id.label("payment_id"),
        null().cast(PG_UUID(as_uuid=True)).label("account_id"),
    ).where(gs.unexplained, gs.decided_at.is_not(None))
    if since is not None:
        query = query.where(gs.decided_at >= since)
    return query


def attributed_sessions_query(since: datetime | None = None) -> Select[Any]:
    """docs/11 §2, the Scout's reference set: decided sessions attributed to a known typology
    (the posterior's argmax, taken in SQL, is neither GENUINE nor UNEXPLAINED, and the session
    is not flagged unexplained), with the queue source's columns. The caller bounds it."""
    gs = guardian_sessions.c
    h = (
        func.jsonb_each_text(gs.posterior)
        .table_valued(column("key", Text), column("value", Text))
        .render_derived(name="h")
    )
    top = select(h.c.key).order_by(cast(h.c.value, Float).desc(), h.c.key).limit(1).lateral("top")
    query = (
        select(
            literal("GUARDIAN_SESSION").label("subject_type"),
            gs.id.label("subject_id"),
            gs.decided_at.label("entered_at"),
            func.coalesce(gs.posterior["UNEXPLAINED"].as_float(), 0.0).label("p_unexplained"),
            gs.payment_id.label("payment_id"),
            null().cast(PG_UUID(as_uuid=True)).label("account_id"),
        )
        .select_from(guardian_sessions.join(top, true()))
        .where(
            ~gs.unexplained,  # not IS false: it must match the reference index (#255 review)
            gs.decided_at.is_not(None),
            gs.posterior.is_not(None),
            top.c.key.not_in(("GENUINE", "UNEXPLAINED")),
        )
    )
    if since is not None:
        query = query.where(gs.decided_at >= since)
    return query


def observed_outcomes(conn: Connection | Session, session_id: UUID) -> dict[str, str]:
    """The session's completed probe outcomes, source → outcome, in the order they ran (docs/11
    §2)."""
    pr = probe_runs.c
    rows = conn.execute(
        select(pr.probe_key, pr.outcome)
        .where(pr.session_id == session_id, pr.outcome.is_not(None))
        .order_by(pr.seq)
    )
    return {r.probe_key: r.outcome for r in rows}


# Ids per `= ANY(:ids)` statement when loading many sessions' rows (no 10k-id IN list).
ID_CHUNK = 1_000


def _chunks(ids: Sequence[UUID]) -> list[list[UUID]]:
    return [list(ids[i : i + ID_CHUNK]) for i in range(0, len(ids), ID_CHUNK)]


def _any(ids: Sequence[UUID]) -> Any:
    return any_(bindparam("ids", list(ids), type_=ARRAY(PG_UUID(as_uuid=True))))


@dataclass(frozen=True, slots=True)
class DecidedSession:
    """A decided session with the prior components it stored, for a replay (docs/11 §4)."""

    id: UUID
    payment_id: UUID
    p_model: dict[str, float]
    anomaly_percentile: float
    unexplained: bool
    decided_at: datetime


def decided_sessions_with_prior(
    conn: Connection | Session, *, since: datetime, limit: int
) -> list[DecidedSession]:
    """The newest ``limit`` sessions decided since ``since`` that stored ``p_model`` and the
    anomaly percentile. Two branches, the unexplained ones and the rest, so each is served by
    one of 0020_scout's partial indexes on ``decided_at``; the newest ``limit`` of both win.
    Only DECIDED sessions count: a cancelled one also has ``decided_at`` and must not take a
    decided session's place in the sample (#300 review)."""
    g = guardian_sessions.c
    columns = (g.id, g.payment_id, g.p_model, g.anomaly_percentile, g.unexplained, g.decided_at)

    def branch(where: Any) -> list[Any]:
        query = (
            select(*columns)
            .where(
                where,
                g.status == SessionStatus.DECIDED.value,
                g.decided_at >= since,
                g.p_model.is_not(None),
                g.anomaly_percentile.is_not(None),
            )
            .order_by(g.decided_at.desc(), g.id.desc())
            .limit(limit)
        )
        return list(conn.execute(query))

    rows = branch(g.unexplained) + branch(and_(~g.unexplained, g.decided_at.is_not(None)))
    rows.sort(key=lambda r: (r.decided_at, r.id), reverse=True)
    return [
        DecidedSession(
            r.id,
            r.payment_id,
            {str(h): float(v) for h, v in r.p_model.items()},
            float(r.anomaly_percentile),
            bool(r.unexplained),
            r.decided_at,
        )
        for r in rows[:limit]
    ]


def learnable_sessions(
    conn: Connection | Session,
    *,
    kb_version_ids: Collection[int],
    after: tuple[datetime, UUID] | None,
    limit: int,
    known_by: datetime,
    unread: Callable[[Any], Any],
) -> list[DecidedSession]:
    """For a learning run (docs/12 §2): up to ``limit`` decided sessions of ``kb_version_ids``,
    oldest first after the keyset ``after`` (``decided_at``, id), that stored their prior, have
    a completed probe, whose payment has a label other than UNEXPLAINED known by ``known_by``,
    and for whose id column ``unread`` (the caller's condition) holds. The filters run in SQL, so
    the limit counts only sessions a run can learn from."""
    g, pr, lb = guardian_sessions.c, probe_runs.c, labels.c
    query = (
        select(g.id, g.payment_id, g.p_model, g.anomaly_percentile, g.unexplained, g.decided_at)
        .where(
            g.status == SessionStatus.DECIDED.value,
            g.decided_at.is_not(None),
            g.p_model.is_not(None),
            g.anomaly_percentile.is_not(None),
            g.kb_version_id.in_(list(kb_version_ids)),
            exists().where(pr.session_id == g.id, pr.outcome.is_not(None)),
            exists().where(
                lb.subject_type == "PAYMENT",
                lb.subject_id == g.payment_id,
                lb.hypothesis_key != UNEXPLAINED,
                lb.known_at <= known_by,
            ),
            unread(g.id),
            true() if after is None else tuple_(g.decided_at, g.id) > tuple_(*after),
        )
        .order_by(g.decided_at, g.id)
        .limit(limit)
    )
    return [
        DecidedSession(
            r.id,
            r.payment_id,
            {str(h): float(v) for h, v in r.p_model.items()},
            float(r.anomaly_percentile),
            bool(r.unexplained),
            r.decided_at,
        )
        for r in conn.execute(query)
    ]


@dataclass(frozen=True, slots=True)
class FirstActiveProbe:
    """A labelled, decided session's first active probe run, as off-policy evaluation reads it
    (docs/12 §3): its KB version, its payment (whose label is the reward's truth) and the run's
    logged columns."""

    session_id: UUID
    kb_version_id: int
    payment_id: UUID
    run: Mapping[str, Any]
    # What the planner's losses read (docs/06 §5), so a learning run can re-plan the context
    # with its candidate KB (#521). The payer's vulnerability is read as it is now.
    amount_paise: int | None = None
    vulnerable: bool | None = None


#: The ``probe_runs`` columns ``delphi.learning.ope.logged_probe`` reads.
OPE_RUN_COLUMNS = (
    "probe_key",
    "status",
    "selected_by",
    "propensity",
    "candidates",
    "exploration_set",
    "posterior_before",
    "posterior_after",
)


def first_active_probes(
    conn: Connection | Session, *, limit: int, known_by: datetime
) -> list[FirstActiveProbe]:
    """Up to ``limit`` decided sessions, newest first, whose payment has a label other than
    UNEXPLAINED known by ``known_by``, each with its first active probe run (lowest ``seq``).
    A session that ran no active probe is left out; the run's status and propensity are the
    caller's to check (docs/12 §3)."""
    g, pr, lb = guardian_sessions.c, probe_runs.c, labels.c
    p, a, c = bank.payments.c, bank.accounts.c, bank.customers.c
    first = (
        select(pr.session_id, func.min(pr.seq).label("seq"))
        .where(pr.mode == "ACTIVE")
        .group_by(pr.session_id)
        .subquery()
    )
    query = (
        select(
            g.id,
            g.kb_version_id,
            g.payment_id,
            p.amount_paise,
            c.is_vulnerable,
            *(pr[col] for col in OPE_RUN_COLUMNS),
        )
        .join(first, first.c.session_id == g.id)
        .join(probe_runs, and_(pr.session_id == g.id, pr.seq == first.c.seq))
        .outerjoin(bank.payments, p.id == g.payment_id)
        .outerjoin(bank.accounts, a.id == p.payer_account_id)
        .outerjoin(bank.customers, c.id == a.customer_id)
        .where(
            g.status == SessionStatus.DECIDED.value,
            g.decided_at.is_not(None),
            exists().where(
                lb.subject_type == "PAYMENT",
                lb.subject_id == g.payment_id,
                lb.hypothesis_key != UNEXPLAINED,
                lb.known_at <= known_by,
            ),
        )
        .order_by(g.decided_at.desc(), g.id.desc())
        .limit(limit)
    )
    return [
        FirstActiveProbe(
            r.id,
            r.kb_version_id,
            r.payment_id,
            {col: r._mapping[col] for col in OPE_RUN_COLUMNS},
            amount_paise=r.amount_paise,
            vulnerable=r.is_vulnerable,
        )
        for r in conn.execute(query)
    ]


def outcomes_by_session(
    conn: Connection | Session, session_ids: Sequence[UUID]
) -> dict[UUID, list[tuple[str, str]]]:
    """Each session's completed probe outcomes in the order they ran, ``(source, outcome)``, in
    chunks of ``ID_CHUNK`` sessions. A probe that ran twice keeps its first outcome, as
    ``observed_outcomes`` keeps one per source."""
    pr = probe_runs.c
    found: dict[UUID, list[tuple[str, str]]] = {i: [] for i in session_ids}
    seen: set[tuple[UUID, str]] = set()
    for chunk in _chunks(list(dict.fromkeys(session_ids))):
        rows = conn.execute(
            select(pr.session_id, pr.probe_key, pr.outcome)
            .where(pr.session_id == _any(chunk), pr.outcome.is_not(None))
            .order_by(pr.session_id, pr.seq)
        )
        for r in rows:
            if (r.session_id, r.probe_key) not in seen:
                seen.add((r.session_id, r.probe_key))
                found[r.session_id].append((r.probe_key, r.outcome))
    return found
