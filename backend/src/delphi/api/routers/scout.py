"""The Scout's unexplained queue (docs/16 "Scout", docs/11 §1, #117).

`GET /scout/queue` lists the items still in the queue, oldest first, with docs/16 keyset paging
(`limit` ≤ 200, `cursor`, `{items, next_cursor}`); `POST /scout/queue/{item_id}/dismiss` is an
FDE engineer removing one, with a reason (audited).
"""

from __future__ import annotations

import base64
import json
from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, true, tuple_
from sqlalchemy.orm import Session

from delphi.api.idempotency import IdempotencyKey, RawBody, run_idempotent
from delphi.api.parsing import (
    CURSOR_ERRORS,
    decode_keyset,
    if_match_version,
    invalid_cursor,
    keyset_id,
    keyset_time,
)
from delphi.api.problems import problem
from delphi.api.routers import API_PREFIX
from delphi.api.security import Permission, Principal, require
from delphi.kb.lifecycle import lifecycle_lock, shadow_minimum, shadow_report
from delphi.kb.store import active_version
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.jobs import JobRecord, JobStatus, JobType, enqueue, job_by_key
from delphi.platform.settings import Environment
from delphi.platform.wiring import Platform
from delphi.scout.api import (
    EDITABLE,
    DraftInvalidError,
    DraftPatch,
    DraftStatus,
    QueueCursor,
    QueueItem,
    backtest_is_stale,
    backtest_target,
    dismiss,
    edit_draft,
    get_draft,
    list_drafts,
    promote_draft,
    queue_items,
    rebase_draft,
    reject_draft,
    scout_clusters,
    shadow_draft,
    stored_spec,
    typology_drafts,
    validate_draft,
)
from delphi.sensing.api import model_hypotheses

router = APIRouter(prefix=API_PREFIX, tags=["scout"])


class QueueItemView(BaseModel):
    id: UUID
    subject_type: str
    entered_at: datetime
    p_unexplained: float
    payment_id: UUID | None
    account_id: UUID | None


class QueueView(BaseModel):
    items: list[QueueItemView]
    next_cursor: str | None


DEFAULT_LIMIT = 50
MAX_LIMIT = 200  # docs/16 §1


class Dismissal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


def _platform(request: Request) -> Platform:
    platform: Platform = request.app.state.platform
    return platform


def _kb(session: Session) -> Any:
    version = active_version(session)
    if version is None:
        raise DelphiError("No ACTIVE KB version.", code=ProblemCode.NOT_INITIALISED)
    return version.kb


def _item(i: QueueItem) -> QueueItemView:
    return QueueItemView(
        id=i.subject_id,
        subject_type=i.subject_type.value,
        entered_at=i.entered_at,
        p_unexplained=round(i.p_unexplained, 6),
        payment_id=i.payment_id,
        account_id=i.account_id,
    )


def _encode_keyset(at: datetime, item_id: UUID) -> str:
    raw = json.dumps({"at": at.isoformat(), "id": str(item_id)})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _encode_cursor(item: QueueItem) -> str:
    return _encode_keyset(item.entered_at, item.subject_id)


def _decode_cursor(cursor: str) -> QueueCursor:
    try:
        raw = decode_keyset(cursor)
        return QueueCursor(keyset_time(raw["at"]), keyset_id(raw))
    except CURSOR_ERRORS:
        raise invalid_cursor() from None


@router.get("/scout/queue")
def read_queue(
    request: Request,
    _principal: Annotated[Principal, Depends(require(Permission.VIEW))],
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[str | None, Query()] = None,
) -> QueueView:
    after = _decode_cursor(cursor) if cursor else None
    with _platform(request).sessions() as session:
        items = queue_items(session, _kb(session), limit=limit + 1, after=after)
    page, more = items[:limit], len(items) > limit
    return QueueView(
        items=[_item(i) for i in page],
        next_cursor=_encode_cursor(page[-1]) if more and page else None,
    )


@router.post("/scout/queue/{item_id}/dismiss", response_model=QueueItemView)
def dismiss_item(
    item_id: UUID,
    *,
    principal: Annotated[Principal, Depends(require(Permission.FDE))],
    body: Dismissal,
    raw: RawBody,
    key: IdempotencyKey,
    request: Request,
) -> JSONResponse:
    """docs/11 §1: 404 for an id not in the queue (already dismissed, or assigned); 409 when a
    concurrent dismissal of the same item won."""
    platform = _platform(request)

    def run(session: Session) -> tuple[int, Any]:
        item = dismiss(
            session, platform.clock, _kb(session), item_id, reason=body.reason, by=principal.user_id
        )
        return HTTPStatus.OK, _item(item).model_dump(mode="json")

    return run_idempotent(request, raw, principal, key, run)


class RunRequested(BaseModel):
    job_id: UUID
    created: bool


class BacktestRequested(BaseModel):
    job_id: UUID
    created: bool
    # The job's status: QUEUED for a new run; for an existing one, where it is, so the UI can
    # tell a new run from one already queued, running or done.
    status: JobStatus


def _rerunnable(job: JobRecord) -> bool:
    """A revision's backtest can run again once its job FAILED or was CANCELLED, or ended
    without a report (``skipped``, e.g. no ACTIVE KB then)."""
    if job.status in (JobStatus.FAILED.value, JobStatus.CANCELLED.value):
        return True
    return job.status == JobStatus.SUCCEEDED.value and "skipped" in (job.result or {})


def _ran_on_older_active(job: JobRecord, active_id: int, *, stale: bool) -> bool:
    """A finished backtest is not reused while the draft's report is stale, or when the job
    itself compared the draft with a version that is not ACTIVE now: a new attempt is queued
    (#119). Both count, since an earlier attempt can name the ACTIVE a rollback restored while
    the report a later attempt wrote names another (#422 review). A queued or running job is
    still reused, and so is a finished one once its replay left the report fresh."""
    if job.status != JobStatus.SUCCEEDED.value:
        return False
    ran_on = (job.result or {}).get("kb_version_id")
    return stale or (ran_on is not None and int(ran_on) != active_id)


def backtest_key(draft_id: UUID, revision: int, attempt: int) -> str:
    base = f"RUN_BACKTEST:{draft_id}:{revision}"
    return base if attempt == 1 else f"{base}:{attempt}"


class TypologyDescriptionView(BaseModel):
    """``LLM_TYPOLOGY_DESCRIPTION``'s suggestion for a cluster (docs/11 §2, docs/15 §1, #530):
    the model's text (``LLM``, shown as AI-written) or the template's (``TEMPLATE``)."""

    name: str
    description: str
    source: Literal["LLM", "TEMPLATE"]


class ClusterView(BaseModel):
    id: UUID
    run_id: UUID
    size: int
    member_refs: list[dict[str, str]]
    distinguishing_features: dict[str, Any]
    outcome_profile: dict[str, Any]
    created_at: datetime
    draft_id: UUID | None
    draft_status: str | None
    suggested_name: str | None
    # None until the cluster's LLM_TYPOLOGY_DESCRIPTION job has written it, or when the job ended
    # without text: the screen then shows ``suggested_name``, the run's template name (#530).
    typology_description: TypologyDescriptionView | None = None


@router.post("/scout/runs", status_code=202, response_model=RunRequested)
def request_run(
    *,
    principal: Annotated[Principal, Depends(require(Permission.FDE))],
    raw: RawBody,
    key: IdempotencyKey,
    request: Request,
) -> JSONResponse:
    """docs/11 §2: a manual Scout run, as a `RUN_SCOUT` job (docs/16 "→ job")."""
    platform = _platform(request)

    def run(session: Session) -> tuple[int, Any]:
        job = enqueue(
            session,
            platform.clock,
            JobType.RUN_SCOUT,
            idempotency_key=f"scout-manual:{key}",
            params={"trigger": "manual"},
            created_by=principal.user_id,
        )
        return HTTPStatus.ACCEPTED, {"job_id": str(job.job_id), "created": job.created}

    return run_idempotent(request, raw, principal, key, run)


class ClusterPage(BaseModel):
    items: list[ClusterView]
    next_cursor: str | None


@router.get("/scout/clusters")
def read_clusters(
    request: Request,
    _principal: Annotated[Principal, Depends(require(Permission.VIEW))],
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[str | None, Query()] = None,
) -> ClusterPage:
    """The clusters of every run, newest first, each with its latest typology draft; docs/16
    keyset paging (``limit`` ≤ 200, ``cursor``), on the ``(created_at, id)`` index."""
    c, t = scout_clusters.c, typology_drafts.c
    draft = (  # a cluster's latest draft, so a cluster with several drafts appears once
        select(t.id.label("draft_id"), t.status, t.spec)
        .where(t.cluster_id == c.id)
        .order_by(t.updated_at.desc(), t.id.desc())
        .limit(1)
        .lateral("draft")
    )
    query = (
        select(scout_clusters, draft.c.draft_id, draft.c.status, draft.c.spec)
        .outerjoin(draft, true())
        .order_by(c.created_at.desc(), c.id.desc())
        .limit(limit + 1)
    )
    if cursor:
        after = _decode_cursor(cursor)
        query = query.where(tuple_(c.created_at, c.id) < tuple_(after.entered_at, after.subject_id))
    with _platform(request).sessions() as session:
        rows = session.execute(query).all()
    page, more = rows[:limit], len(rows) > limit
    return ClusterPage(
        items=[
            ClusterView(
                id=r.id,
                run_id=r.run_id,
                size=r.size,
                member_refs=r.member_refs,
                distinguishing_features=r.distinguishing_features,
                outcome_profile=r.outcome_profile,
                created_at=r.created_at,
                draft_id=r.draft_id,
                draft_status=r.status,
                suggested_name=(r.spec or {}).get("name"),
                typology_description=(
                    TypologyDescriptionView(
                        name=r.described_name,
                        description=r.description,
                        source=r.description_source,
                    )
                    if r.description is not None
                    else None
                ),
            )
            for r in page
        ],
        next_cursor=_encode_keyset(page[-1].created_at, page[-1].id) if more and page else None,
    )


# --------------------------------------------------------------------------- typology drafts


class DraftIssue(BaseModel):
    path: str
    code: str
    message: str


class DraftView(BaseModel):
    id: UUID
    cluster_id: UUID | None
    status: str
    revision: int
    spec: dict[str, Any]
    editors: list[UUID]
    last_edited_by: UUID | None
    backtest_report: dict[str, Any] | None
    backtested_revision: int | None
    # docs/11 §5–6: the SHADOW (then ACTIVE) KB version it became, who approved it, and why it
    # was rejected.
    shadow_kb_version_id: int | None
    # PROMOTED, but ACTIVE no longer has its typology: a rollback re-activated an earlier
    # version, so this draft's assignment of its cluster was removed (docs/11 §6).
    rolled_back: bool
    approved_by: UUID | None
    rejected_reason: str | None
    created_at: datetime
    updated_at: datetime
    version: int
    # The current spec checked against ACTIVE + the draft (docs/11 §3): what still stops it
    # being backtested. A CANDIDATE lacks at least a key and a colour. Empty once it can no
    # longer be edited (a promoted draft's key is ACTIVE's own hypothesis then).
    issues: list[DraftIssue]


class DraftPage(BaseModel):
    items: list[DraftView]
    next_cursor: str | None


def _draft_view(row: Any, kb: Any) -> DraftView:
    editable = DraftStatus(row.status) in EDITABLE
    issues = validate_draft(kb, stored_spec(row)) if editable else []
    return DraftView(
        id=row.id,
        cluster_id=row.cluster_id,
        status=row.status,
        revision=row.revision,
        spec=row.spec,
        editors=list(row.editors),
        last_edited_by=row.last_edited_by,
        backtest_report=row.backtest_report,
        backtested_revision=row.backtested_revision,
        shadow_kb_version_id=row.shadow_kb_version_id,
        rolled_back=row.status == DraftStatus.PROMOTED and row.spec.get("key") not in kb.hypotheses,
        approved_by=row.approved_by,
        rejected_reason=row.rejected_reason,
        created_at=row.created_at,
        updated_at=row.updated_at,
        version=row.version,
        issues=[DraftIssue(path=i.path, code=i.code, message=i.message) for i in issues],
    )


def _with_etag(view: DraftView) -> JSONResponse:
    return JSONResponse(view.model_dump(mode="json"), headers={"ETag": f'"{view.version}"'})


def _if_match(raw: str | None) -> int:
    return if_match_version(raw, missing="An edit needs an If-Match header with the draft's ETag.")


@router.get("/typology-drafts")
def read_drafts(
    request: Request,
    _principal: Annotated[Principal, Depends(require(Permission.VIEW))],
    status: Annotated[DraftStatus, Query()] = DraftStatus.CANDIDATE,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[str | None, Query()] = None,
) -> DraftPage:
    """The drafts of one status (CANDIDATE unless asked, the owner's decision on #255), most
    recently edited first; keyset paging (docs/16 §1)."""
    after = _decode_cursor(cursor) if cursor else None
    with _platform(request).sessions() as session:
        kb = _kb(session)
        rows = list_drafts(
            session,
            limit=limit + 1,
            status=status,
            after=(after.entered_at, after.subject_id) if after else None,
        )
        views = [_draft_view(r, kb) for r in rows[:limit]]
    more = len(rows) > limit
    return DraftPage(
        items=views,
        next_cursor=_encode_keyset(views[-1].updated_at, views[-1].id) if more else None,
    )


@router.get("/typology-drafts/{draft_id}", response_model=DraftView)
def read_draft(
    draft_id: UUID,
    request: Request,
    _principal: Annotated[Principal, Depends(require(Permission.VIEW))],
) -> JSONResponse:
    with _platform(request).sessions() as session:
        return _with_etag(_draft_view(get_draft(session, draft_id), _kb(session)))


@router.patch("/typology-drafts/{draft_id}", response_model=DraftView)
def patch_draft(
    draft_id: UUID,
    body: DraftPatch,
    request: Request,
    principal: Annotated[Principal, Depends(require(Permission.FDE))],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> JSONResponse:
    """docs/11 §3: a partial edit, validated as ACTIVE + the draft; the next revision, back to
    DRAFT. 412 on a stale If-Match; 422 with `errors` when it breaks KB rules (nothing saved);
    409 for a draft in shadow, promoted or rejected."""
    expected = _if_match(if_match)
    platform = _platform(request)
    try:
        with platform.sessions.begin() as session:
            kb = _kb(session)
            row = edit_draft(
                session,
                platform.clock,
                kb,
                draft_id,
                body,
                expected_version=expected,
                by=principal.user_id,
            )
            view = _draft_view(row, kb)
    except DraftInvalidError as err:
        return problem(
            request,
            ProblemCode.VALIDATION_FAILED,
            err.detail,
            errors=[{"path": i.path, "code": i.code, "message": i.message} for i in err.issues],
        )
    return _with_etag(view)


@router.post(
    "/typology-drafts/{draft_id}/backtest", status_code=202, response_model=BacktestRequested
)
def request_backtest(
    draft_id: UUID,
    *,
    principal: Annotated[Principal, Depends(require(Permission.FDE))],
    raw: RawBody,
    key: IdempotencyKey,
    request: Request,
) -> JSONResponse:
    """docs/11 §4: backtest the draft's current revision as a `RUN_BACKTEST` job (docs/16
    "→ job"). 404 for an unknown draft, 409 unless it is DRAFT or BACKTESTED, 422 with the
    issues while ACTIVE + the draft breaks a KB rule. One live job per revision: asking again
    returns that job (``created: false``, with its ``status``) while it is queued, running or has
    written its report; once it FAILED, was cancelled or was skipped, a new attempt is queued,
    and so it is once ACTIVE has moved since the report was written (#119)."""
    platform = _platform(request)

    def run(session: Session) -> tuple[int, Any]:
        active = active_version(session)
        if active is None:
            raise DelphiError("No ACTIVE KB version.", code=ProblemCode.NOT_INITIALISED)
        row = backtest_target(session, active.kb, draft_id)
        stale = backtest_is_stale(row, active.id)
        # Only the revision's latest attempt is ever reused: an earlier one was passed over
        # when its successor was queued, and can be an old success (#422 review). Each lookup
        # is the jobs' unique idempotency-key index; attempts only grow when an engineer asks
        # again after a failed or skipped run, or one whose report is stale.
        attempt = 1
        while job_by_key(session, backtest_key(draft_id, row.revision, attempt + 1)):
            attempt += 1
        latest = job_by_key(session, backtest_key(draft_id, row.revision, attempt))
        if latest is not None and (
            _rerunnable(latest) or _ran_on_older_active(latest, active.id, stale=stale)
        ):
            attempt += 1
        job = enqueue(
            session,
            platform.clock,
            JobType.RUN_BACKTEST,
            idempotency_key=backtest_key(draft_id, row.revision, attempt),
            params={"draft_id": str(draft_id), "revision": row.revision},
            created_by=principal.user_id,
            max_attempts=platform.settings.scout_backtest_max_attempts,
        )
        # A concurrent request may have queued this attempt first: read that job's status.
        if job.created:
            status = JobStatus.QUEUED.value
        else:
            existing = job_by_key(session, backtest_key(draft_id, row.revision, attempt))
            status = existing.status if existing is not None else JobStatus.QUEUED.value
        return HTTPStatus.ACCEPTED, {
            "job_id": str(job.job_id),
            "created": job.created,
            "status": status,
        }

    try:
        return run_idempotent(request, raw, principal, key, run)
    except DraftInvalidError as err:
        return problem(
            request,
            ProblemCode.VALIDATION_FAILED,
            err.detail,
            errors=[{"path": i.path, "code": i.code, "message": i.message} for i in err.issues],
        )


class RejectDraftRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


@router.post("/typology-drafts/{draft_id}/shadow", response_model=DraftView)
def shadow_typology_draft(
    draft_id: UUID,
    request: Request,
    principal: Annotated[Principal, Depends(require(Permission.FDE))],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> JSONResponse:
    """docs/11 §5: ACTIVE + the BACKTESTED draft becomes a SHADOW KB version, evaluated beside
    ACTIVE from now on; the draft is IN_SHADOW. `If-Match` names the draft the engineer
    reviewed: 412 if it was edited or backtested since (#362). 409 unless BACKTESTED at its
    current revision, or while another version is in shadow; 422 with `errors` if it breaks a
    KB rule."""
    expected = if_match_version(
        if_match, missing="Putting a draft in shadow needs an If-Match header with its ETag."
    )
    platform = _platform(request)
    try:
        with platform.sessions.begin() as session:
            # Before ACTIVE is read: a promotion or rollback meanwhile would leave the new
            # SHADOW on a stale parent, holding the only shadow slot.
            lifecycle_lock(session)
            active = active_version(session)
            if active is None:
                raise DelphiError("No ACTIVE KB version.", code=ProblemCode.NOT_INITIALISED)
            row = shadow_draft(
                session,
                platform.clock,
                active,
                draft_id,
                expected_version=expected,
                by=principal.user_id,
            )
            view = _draft_view(row, active.kb)
    except DraftInvalidError as err:
        return problem(
            request,
            ProblemCode.VALIDATION_FAILED,
            err.detail,
            errors=[{"path": i.path, "code": i.code, "message": i.message} for i in err.issues],
        )
    return _with_etag(view)


@router.post("/typology-drafts/{draft_id}/rebase", response_model=DraftView)
def rebase_typology_draft(
    draft_id: UUID,
    request: Request,
    principal: Annotated[Principal, Depends(require(Permission.FDE))],
) -> JSONResponse:
    """docs/07 §1 "Recreate on current ACTIVE" for a draft IN_SHADOW on a stale parent (#352):
    its revision becomes a new SHADOW version on ACTIVE, the stale one is REJECTED
    (`superseded by rebase`), and the draft stays IN_SHADOW on the new one. 409 unless the
    draft is IN_SHADOW and its version's parent is no longer ACTIVE; 422 with `errors` if the
    draft breaks a KB rule against the current ACTIVE."""
    platform = _platform(request)
    try:
        with platform.sessions.begin() as session:
            lifecycle_lock(session)  # before ACTIVE is read, as for shadow
            active = active_version(session)
            if active is None:
                raise DelphiError("No ACTIVE KB version.", code=ProblemCode.NOT_INITIALISED)
            row = rebase_draft(session, platform.clock, active, draft_id, by=principal.user_id)
            view = _draft_view(row, active.kb)
    except DraftInvalidError as err:
        return problem(
            request,
            ProblemCode.VALIDATION_FAILED,
            err.detail,
            errors=[{"path": i.path, "code": i.code, "message": i.message} for i in err.issues],
        )
    return _with_etag(view)


@router.post("/typology-drafts/{draft_id}/promote", response_model=DraftView)
def promote_typology_draft(
    draft_id: UUID,
    request: Request,
    principal: Annotated[Principal, Depends(require(Permission.FDE))],
) -> JSONResponse:
    """docs/11 §6: the draft's SHADOW version becomes ACTIVE (the previous one RETIRED), and the
    draft is PROMOTED. 409 `FOUR_EYES_REQUIRED` for anyone who edited any revision of it (even
    an ADMIN), `SHADOW_INSUFFICIENT` below the shadow minimum (`scout.shadow_min_sessions`,
    `…_demo` in DEMO), `KB_STALE_PARENT` once its parent is no longer ACTIVE, and
    `INVALID_STATE_TRANSITION` unless it is IN_SHADOW. 422 `KB_VALIDATION_FAILED` when its
    KB-only typologies' `open_mass_share` values would sum to more than 0.9 under the sensing
    models ACTIVE now (docs/06 §11)."""
    platform = _platform(request)
    with platform.sessions.begin() as session:
        # Before the models are read: a sensing model activating meanwhile then waits, and the
        # check sees the models this promotion commits against (#464).
        lifecycle_lock(session)
        row = promote_draft(
            session,
            platform.clock,
            draft_id,
            by=principal.user_id,
            demo=platform.settings.env is Environment.DEMO,
            model_hypotheses=model_hypotheses(session),
        )
        view = _draft_view(row, _kb(session))
    return _with_etag(view)


@router.post("/typology-drafts/{draft_id}/reject", response_model=DraftView)
def reject_typology_draft(
    draft_id: UUID,
    body: RejectDraftRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require(Permission.FDE))],
) -> JSONResponse:
    """Reject a draft with a reason; one in shadow takes its SHADOW version with it. 409 for a
    draft already promoted, rejected or superseded."""
    platform = _platform(request)
    with platform.sessions.begin() as session:
        row = reject_draft(
            session, platform.clock, draft_id, by=principal.user_id, reason=body.reason
        )
        view = _draft_view(row, _kb(session))
    return _with_etag(view)


class ShadowDisagreementView(BaseModel):
    subject_type: str
    subject_id: UUID
    shadow_decision: str
    would_select_first: str | None
    at: datetime


class ShadowReportView(BaseModel):
    kb_version_id: int
    status: str
    evaluations: int  # subjects: sessions and cases, each by its latest evaluation
    # GUARDIAN_SESSION and CASE apart; the promotion minimum counts sessions (docs/11 §6).
    evaluations_by_subject: dict[str, int]
    agreeing: int
    agreement_rate: float | None
    new_hypotheses: list[str]
    attributed_to_new: int  # evaluations whose most probable hypothesis is a new one
    disagreements: list[ShadowDisagreementView]  # the latest 50
    # Enabled only in the shadow: never asked while it was in shadow (docs/11 §5).
    shadow_only_sources: list[str]
    # docs/11 §6 (#525): the Guardian sessions a promotion needs now, by ACTIVE's KB and the
    # environment, as the promotion checks it; null with no ACTIVE version.
    minimum_sessions: int | None


@router.get("/typology-drafts/{draft_id}/shadow-report")
def read_shadow_report(
    draft_id: UUID,
    request: Request,
    _principal: Annotated[Principal, Depends(require(Permission.VIEW))],
) -> ShadowReportView:
    """docs/11 §5: how the draft's SHADOW version compares with ACTIVE on live sessions and case
    updates. 404 for
    an unknown draft, 409 for one that never entered shadow."""
    with _platform(request).sessions() as session:
        row = get_draft(session, draft_id)
        if row.shadow_kb_version_id is None:
            raise DelphiError(
                "This draft has not been in shadow.", code=ProblemCode.INVALID_STATE_TRANSITION
            )
        report = shadow_report(session, row.shadow_kb_version_id)
        active = active_version(session)
        demo = _platform(request).settings.env is Environment.DEMO
        minimum = shadow_minimum(active, demo=demo) if active is not None else None
        return ShadowReportView.model_validate({**report, "minimum_sessions": minimum})
