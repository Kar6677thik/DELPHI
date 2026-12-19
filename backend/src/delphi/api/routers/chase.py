"""Chase operations and liens (docs/16 "Chase", docs/10 §5, #113).

`POST /chase/operations` traces a complaint's (or the given payments') money and stores the
freeze candidates. `POST /chase/operations/{id}/liens` is the investigator's approval: the only
way a lien is placed or a CFCFRMS ticket sent (FR-CHS-04). `GET /chase/operations/{id}` returns
the operation with its candidates, liens and tickets.

The graph (#115) is read in a snapshot of its own, never in a write's transaction (#397): a
write stores its idempotent reply without the graph and commits, and then the graph is read and
added to the reply, a replay's too. So drawing the graph never lengthens a write nor rolls one
back, and the graph is the operation's as of the reply, which a re-read on `chase.updated`
refreshes anyway. A GET reads the whole view in one snapshot (#380).

The writes answer 409 while a demo reset is queued or running, before they write anything, as a
payment's start does (#393): the reset locks its tables in name order, and a chase write locks
`chase_operations` before its candidates, flows, liens and tickets, so the two could deadlock.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from delphi.api.idempotency import REPLAY_HEADER, IdempotencyKey, RawBody, run_idempotent
from delphi.api.parsing import (
    CURSOR_ERRORS,
    decode_keyset,
    invalid_cursor,
    keyset_id,
    keyset_time,
)
from delphi.api.routers import API_PREFIX
from delphi.api.security import Permission, Principal, require
from delphi.chase.api import (
    CandidateSource,
    ChaseStatus,
    ChaseSummary,
    TracedOnly,
    account_banks,
    approve_liens,
    cfcfrms_tickets,
    chase_candidates,
    chase_operations,
    close_operation,
    create_operation,
    liens,
    list_complaints,
    list_operations,
    operation_graph,
    release_lien,
)
from delphi.guardian.api import case_trail
from delphi.kb.store import StoredVersion, get_version
from delphi.navigator.api import chase_source, refresh_chased_cases
from delphi.platform.errors import DelphiError, NotFoundError, ProblemCode
from delphi.platform.wiring import Platform
from delphi.sim.api import hold_off_reset, refuse_during_reset

router = APIRouter(prefix=API_PREFIX, tags=["chase"])

# The first statement of a read: its queries see one snapshot (as ``api/routers/learning.py``).
_SNAPSHOT = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"


class StartChase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    complaint_id: UUID | None = None
    payment_ids: list[UUID] = Field(default_factory=list, max_length=50)
    # docs/10 §1 "Manual" (#519): a disposed RELEASE case whose payment was executed. Its payment
    # is chased; any other case is a 409. Give one of the three.
    case_id: UUID | None = None


class ApproveLiens(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_ids: list[UUID] = Field(min_length=1)


class CandidateView(BaseModel):
    id: UUID
    account_id: UUID
    bank_code: str  # docs/10 §7: the candidate's bank
    hop: int
    taint_paise: int
    balance_paise: int
    p_present: float | None
    p_mule: float | None
    erv_paise: int | None
    wrongful_cost_paise: int | None
    net_paise: int | None
    rank: int | None
    recommended: bool | None


class LienView(BaseModel):
    id: UUID
    candidate_id: UUID
    account_id: UUID
    bank_code: str
    amount_paise: int
    status: str
    recorded_reasons: str
    evidence_refs: list[str]
    approved_by: UUID
    approved_at: datetime
    placed_at: datetime | None
    review_due_at: datetime | None
    released_at: datetime | None
    release_reason: str | None


class TicketView(BaseModel):
    id: UUID
    lien_id: UUID
    target_bank: str
    status: str
    sent_at: datetime | None
    acknowledged_at: datetime | None


class GraphNodeView(BaseModel):
    """An account the taint reached (docs/10 §7): sized by ``taint_now_paise``, coloured by
    ``p_mule``, its border by ``internal``, laid out by ``hop`` (0: the victim's account)."""

    account_id: UUID
    bank_code: str
    internal: bool
    hop: int
    taint_now_paise: int
    p_mule: float | None


class GraphEdgeView(BaseModel):
    """A payment that carried taint (docs/10 §7), labelled with ``taint_paise``. ``reported``:
    one of the operation's payments; otherwise an onward transfer (the demo's live feed).
    ``to_account_id`` is null when the money was cashed out or is still in flight."""

    payment_id: UUID
    from_account_id: UUID
    to_account_id: UUID | None
    at: datetime
    taint_paise: int
    in_flight: bool
    reported: bool


class GraphView(BaseModel):
    """The last trace's graph: nodes by hop, edges oldest first."""

    nodes: list[GraphNodeView]
    edges: list[GraphEdgeView]


class ChaseView(BaseModel):
    """docs/16 `ChaseView` (the metrics come later)."""

    id: UUID
    complaint_id: UUID | None
    source_payment_ids: list[UUID]
    status: str
    reported_at: datetime
    reported_loss_paise: int
    golden_hour_ends_at: datetime
    last_traced_at: datetime
    graph: GraphView
    candidates: list[CandidateView]
    liens: list[LienView]
    tickets: list[TicketView]
    # The most candidates one approval may take (KB `chase.max_liens_per_round`, docs/10 §5),
    # so the screen can cap what it selects by default.
    max_liens_per_round: int
    version: int


def _platform(request: Request) -> Platform:
    platform: Platform = request.app.state.platform
    return platform


def _source(request: Request) -> CandidateSource:
    source: CandidateSource | None = getattr(request.app.state, "chase_candidates", None)
    return source if source is not None else TracedOnly()


def _view(session: Session, operation_id: UUID, *, graph: bool = True) -> ChaseView:
    op = session.execute(
        select(chase_operations).where(chase_operations.c.id == operation_id)
    ).one_or_none()
    if op is None:
        raise NotFoundError("No chase operation with this id.")
    cands = session.execute(
        select(chase_candidates)
        .where(chase_candidates.c.operation_id == operation_id)
        .order_by(chase_candidates.c.rank.nulls_last(), chase_candidates.c.taint_paise.desc())
    ).all()
    lien_rows = session.execute(
        select(liens).where(liens.c.operation_id == operation_id).order_by(liens.c.approved_at)
    ).all()
    tickets = session.execute(
        select(cfcfrms_tickets).where(cfcfrms_tickets.c.lien_id.in_([r.id for r in lien_rows]))
    ).all()
    banks = account_banks(session, [c.account_id for c in cands])
    return ChaseView(
        id=op.id,
        complaint_id=op.complaint_id,
        source_payment_ids=list(op.source_payment_ids),
        status=op.status,
        reported_at=op.reported_at,
        reported_loss_paise=op.reported_loss_paise,
        golden_hour_ends_at=op.golden_hour_ends_at,
        last_traced_at=op.last_traced_at,
        graph=_graph(session, op) if graph else GraphView(nodes=[], edges=[]),
        candidates=[
            CandidateView.model_validate({**c._mapping, "bank_code": banks[c.account_id]})
            for c in cands
        ],
        liens=[LienView.model_validate(r, from_attributes=True) for r in lien_rows],
        tickets=[TicketView.model_validate(t, from_attributes=True) for t in tickets],
        max_liens_per_round=_require_version(
            session, op.kb_version_id
        ).kb.config.chase.max_liens_per_round,
        version=op.version,
    )


def _graph(session: Session, op: Any) -> GraphView:
    graph = operation_graph(session, op.id, list(op.source_payment_ids))
    return GraphView(
        nodes=[GraphNodeView.model_validate(n, from_attributes=True) for n in graph.nodes],
        edges=[GraphEdgeView.model_validate(e, from_attributes=True) for e in graph.edges],
    )


def _stored(session: Session, operation_id: UUID) -> dict[str, Any]:
    """A write's reply as stored for its idempotency key: the view without the graph (#397)."""
    view = _view(session, operation_id, graph=False)
    return view.model_dump(mode="json", exclude={"graph"})


def _with_graph(request: Request, reply: JSONResponse, ok: int) -> JSONResponse:
    """A write's reply with the graph, read after the commit in a snapshot of its own (#397),
    and its ETag. A body stored before the graph existed (#384) gets its candidates' banks too.
    Any other reply (an error) is returned as it is."""
    if reply.status_code != ok:
        return reply
    body: dict[str, Any] = json.loads(bytes(reply.body))
    with _platform(request).sessions() as session:
        session.execute(text(_SNAPSHOT))
        op = session.execute(
            select(chase_operations).where(chase_operations.c.id == UUID(body["id"]))
        ).one_or_none()
        # Gone after the commit (a demo reset): nothing is left to draw.
        graph = _graph(session, op) if op is not None else GraphView(nodes=[], edges=[])
        missing = [c for c in body["candidates"] if "bank_code" not in c]
        banks = account_banks(session, [UUID(c["account_id"]) for c in missing])
    for candidate in missing:
        candidate["bank_code"] = banks.get(UUID(candidate["account_id"]))
    body["graph"] = graph.model_dump(mode="json")
    headers = (
        {REPLAY_HEADER: reply.headers[REPLAY_HEADER]} if REPLAY_HEADER in reply.headers else {}
    )
    headers["ETag"] = f'"{body["version"]}"'
    return JSONResponse(body, status_code=reply.status_code, headers=headers)


def _finish(request: Request, reply: JSONResponse, ok: int) -> JSONResponse:
    """After a write has committed: recompute the DD pack flag of the cases that show this chase
    (docs/09 §7, #512), on a replay too in case the first reply died before it, then add the
    graph."""
    if reply.status_code == ok:
        operation_id = UUID(json.loads(bytes(reply.body))["id"])
        refresh_chased_cases(_platform(request).sessions, [operation_id], case_trail)
    return _with_graph(request, reply, ok)


def _require_version(session: Session, version_id: int) -> StoredVersion:
    version = get_version(session, version_id)
    if version is None:
        raise NotFoundError(f"No KB version {version_id}.")
    return version


@router.post("/chase/operations", status_code=201, response_model=ChaseView)
def start_chase(
    *,
    principal: Annotated[Principal, Depends(require(Permission.CHASE_WRITE))],
    body: StartChase,
    raw: RawBody,
    key: IdempotencyKey,
    request: Request,
) -> JSONResponse:
    """docs/10 §1: trace a complaint's (or the payments', or a released case's payment's)
    money; 422 if nothing executed, 409 for a case that can't start a chase."""
    platform = _platform(request)
    source = _source(request)
    if body.case_id is not None and (body.complaint_id is not None or body.payment_ids):
        raise DelphiError(
            "Give a case_id, a complaint_id or payment_ids, only one.",
            code=ProblemCode.VALIDATION_FAILED,
        )

    def run(session: Session) -> tuple[int, Any]:
        hold_off_reset(session)  # first: a reset and a chase write would deadlock (#393)
        refuse_during_reset(session)
        payment_ids = (
            [chase_source(session, body.case_id)] if body.case_id is not None else body.payment_ids
        )
        op_id = create_operation(
            session,
            platform.clock,
            complaint_id=body.complaint_id,
            payment_ids=payment_ids,
            created_by=principal.user_id,
            source=source,
            lock_timeout_ms=platform.settings.chase_start_lock_timeout_ms,
            case_id=body.case_id,
        )
        return HTTPStatus.CREATED, _stored(session, op_id)

    return _finish(request, run_idempotent(request, raw, principal, key, run), HTTPStatus.CREATED)


class ComplaintView(BaseModel):
    """docs/16: a complaint and the newest chase started from it (null until one is)."""

    id: UUID
    victim_customer_id: UUID
    channel: str
    category: str
    reported_at: datetime
    payment_ids: list[UUID]
    operation_id: UUID | None


#: docs/16: the most complaints one read returns.
MAX_COMPLAINTS = 200


@router.get("/chase/complaints")
def read_complaints(
    request: Request,
    _principal: Annotated[Principal, Depends(require(Permission.VIEW))],
    victim_customer_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_COMPLAINTS)] = 50,
) -> list[ComplaintView]:
    """docs/10 §8: the complaints an investigator can start a chase from, newest first, each
    with the chase already started from it; ``victim_customer_id`` narrows to one customer."""
    with _platform(request).sessions() as session:
        found = list_complaints(session, victim_customer_id=victim_customer_id, limit=limit)
    return [
        ComplaintView(
            id=f.id,
            victim_customer_id=f.victim_customer_id,
            channel=f.channel,
            category=f.category,
            reported_at=f.reported_at,
            payment_ids=list(f.payment_ids),
            operation_id=f.operation_id,
        )
        for f in found
    ]


class ChaseSummaryView(BaseModel):
    """docs/16: one chase in the list. `GET /chase/operations/{id}` adds its graph, candidates,
    liens and tickets."""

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


class ChasePage(BaseModel):
    items: list[ChaseSummaryView]
    next_cursor: str | None


MAX_LIMIT = 200  # docs/16 §1


def _encode_cursor(last: ChaseSummary) -> str:
    raw = json.dumps({"at": last.created_at.isoformat(), "id": str(last.id)})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = decode_keyset(cursor)
        return keyset_time(raw["at"]), keyset_id(raw)
    except CURSOR_ERRORS:
        raise invalid_cursor() from None


@router.get("/chase/operations")
def read_chases(
    request: Request,
    _principal: Annotated[Principal, Depends(require(Permission.VIEW))],
    status: Annotated[ChaseStatus | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 50,
    cursor: Annotated[str | None, Query()] = None,
) -> ChasePage:
    """The chases started, newest first (docs/16, #529)."""
    after = _decode_cursor(cursor) if cursor else None
    with _platform(request).sessions() as session:
        found = list_operations(session, limit=limit + 1, status=status, after=after)
    page, more = found[:limit], len(found) > limit
    return ChasePage(
        items=[ChaseSummaryView.model_validate(f, from_attributes=True) for f in page],
        next_cursor=_encode_cursor(page[-1]) if more and page else None,
    )


@router.get("/chase/operations/{operation_id}")
def read_chase(
    operation_id: UUID,
    request: Request,
    response: Response,
    _principal: Annotated[Principal, Depends(require(Permission.VIEW))],
) -> ChaseView:
    with _platform(request).sessions() as session:
        # One snapshot (#380): a re-trace committing between the view's reads can't mix them.
        session.execute(text(_SNAPSHOT))
        view = _view(session, operation_id)
    response.headers["ETag"] = f'"{view.version}"'
    return view


@router.post("/chase/operations/{operation_id}/liens", response_model=ChaseView)
def approve(
    operation_id: UUID,
    *,
    principal: Annotated[Principal, Depends(require(Permission.CHASE_WRITE))],
    body: ApproveLiens,
    raw: RawBody,
    key: IdempotencyKey,
    request: Request,
) -> JSONResponse:
    """FR-CHS-04: the investigator approves candidates; each lien is the taint still traced to
    the account, at most its balance now (FR-CHS-05). 409 for a closed operation or a
    candidate already liened; 422 for more than `max_liens_per_round`."""
    platform = _platform(request)

    def run(session: Session) -> tuple[int, Any]:
        hold_off_reset(session)
        refuse_during_reset(session)
        approve_liens(
            session,
            platform.clock,
            operation_id,
            body.candidate_ids,
            approved_by=principal.user_id,
        )
        return HTTPStatus.OK, _stored(session, operation_id)

    return _finish(request, run_idempotent(request, raw, principal, key, run), HTTPStatus.OK)


class ReleaseLien(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


@router.post("/chase/operations/{operation_id}/liens/{lien_id}/release", response_model=ChaseView)
def release(
    operation_id: UUID,
    lien_id: UUID,
    *,
    principal: Annotated[Principal, Depends(require(Permission.CHASE_WRITE))],
    body: ReleaseLien,
    raw: RawBody,
    key: IdempotencyKey,
    request: Request,
) -> JSONResponse:
    """docs/05 §6: a PLACED lien is released, with the reason; 409 for any other status."""
    platform = _platform(request)

    def run(session: Session) -> tuple[int, Any]:
        hold_off_reset(session)
        refuse_during_reset(session)
        release_lien(
            session, platform.clock, operation_id, lien_id, by=principal.user_id, reason=body.reason
        )
        return HTTPStatus.OK, _stored(session, operation_id)

    return _finish(request, run_idempotent(request, raw, principal, key, run), HTTPStatus.OK)


@router.post("/chase/operations/{operation_id}/close", response_model=ChaseView)
def close(
    operation_id: UUID,
    *,
    principal: Annotated[Principal, Depends(require(Permission.CHASE_WRITE))],
    raw: RawBody,
    key: IdempotencyKey,
    request: Request,
) -> JSONResponse:
    """docs/10 §5 step 7: a manual close, at any time; 409 once closed."""
    platform = _platform(request)

    def run(session: Session) -> tuple[int, Any]:
        hold_off_reset(session)
        refuse_during_reset(session)
        close_operation(session, platform.clock, operation_id, by=principal.user_id)
        return HTTPStatus.OK, _stored(session, operation_id)

    return _finish(request, run_idempotent(request, raw, principal, key, run), HTTPStatus.OK)
