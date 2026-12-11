"""The question bank's in-app route (docs/16 "KB", docs/07 §9, FR-KB-05, #110): draft variants
with the LLM, review them, and bundle the approved ones into a CANDIDATE KB version."""

from __future__ import annotations

import base64
import json
from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from delphi.api.idempotency import (
    REPLAY_HEADER,
    IdempotencyKey,
    RawBody,
    job_key,
    run_idempotent,
)
from delphi.api.parsing import (
    CURSOR_ERRORS,
    decode_keyset,
    invalid_cursor,
    keyset_id,
    keyset_time,
)
from delphi.api.routers import API_PREFIX
from delphi.api.security import Permission, Principal, require
from delphi.kb.model import Language
from delphi.kb.question_variants import (
    BATCH_IDS_SHOWN,
    LANGUAGES,
    Decision,
    VariantRecord,
    VariantStatus,
    approve_batch,
    canonical_variant,
    get_variant,
    list_variants,
    review,
)
from delphi.kb.store import active_version, kb_versions
from delphi.llm.schemas import VARIANT_MAX_CHARS
from delphi.platform.errors import (
    DelphiError,
    InvalidStateTransitionError,
    NotFoundError,
    ProblemCode,
)
from delphi.platform.jobs import JobType, enqueue
from delphi.platform.wiring import Platform
from delphi.probes.registry import CLASSIFIER_NAMES

router = APIRouter(prefix=API_PREFIX, tags=["kb"])

Viewer = Annotated[Principal, Depends(require(Permission.VIEW))]
Fde = Annotated[Principal, Depends(require(Permission.FDE))]
DEFAULT_LIMIT = 50
MAX_LIMIT = 200


class OptionView(BaseModel):
    key: str
    text: str


class OriginalView(BaseModel):
    """The ACTIVE KB's canonical English variant, shown beside a draft (docs/18 §2)."""

    variant_id: str
    text: str
    options: list[OptionView]


class VariantView(BaseModel):
    id: UUID
    probe_key: str
    language: Language
    text: str
    options: list[OptionView]
    status: VariantStatus
    generated_by: str
    llm_call_id: UUID | None
    reviewed_by: UUID | None
    reviewed_at: datetime | None
    included_in_kb_version: int | None
    created_at: datetime
    original: OriginalView | None = Field(
        description="the ACTIVE KB's English variant 1 of the probe; null if it has none"
    )

    @staticmethod
    def of(record: VariantRecord, original: OriginalView | None) -> VariantView:
        return VariantView(
            id=record.id,
            probe_key=record.probe_key,
            language=record.language,
            text=record.text,
            options=[OptionView(**o) for o in record.options],
            status=record.status,
            generated_by=record.generated_by.value,
            llm_call_id=record.llm_call_id,
            reviewed_by=record.reviewed_by,
            reviewed_at=record.reviewed_at,
            included_in_kb_version=record.included_in_kb_version,
            created_at=record.created_at,
            original=original,
        )


class VariantPage(BaseModel):
    items: list[VariantView]
    next_cursor: str | None


class GenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    probe_key: str = Field(min_length=1, max_length=64)
    languages: list[Language] = Field(min_length=1, max_length=len(LANGUAGES))


class GenerateQueued(BaseModel):
    job_id: UUID
    created: bool


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Decision
    edited_text: str | None = Field(
        default=None,
        max_length=VARIANT_MAX_CHARS,
        description="APPROVE only: the question text as approved, replacing the draft's",
    )
    reason: str | None = Field(
        default=None,
        max_length=2000,
        description="WITHDRAW only, and needed there: why the approval is taken back",
    )


class BatchView(BaseModel):
    kb_version_id: int
    variant_count: int
    variant_ids: list[UUID] = Field(
        description=f"The first {BATCH_IDS_SHOWN} of the variants' ids, oldest first;"
        " variant_count says how many the version holds."
    )


def _platform(request: Request) -> Platform:
    platform: Platform = request.app.state.platform
    return platform


def _originals(session: Session, probe_keys: set[str]) -> dict[str, OriginalView]:
    active = active_version(session)
    if active is None:
        return {}
    found: dict[str, OriginalView] = {}
    for key in probe_keys:
        try:
            v = canonical_variant(active.kb, key)
        except NotFoundError:
            continue
        found[key] = OriginalView(
            variant_id=v.variant_id,
            text=v.text,
            options=[OptionView(key=o.key, text=o.text) for o in v.options],
        )
    return found


def _encode_cursor(record: VariantRecord) -> str:
    raw = json.dumps({"at": record.created_at.isoformat(), "id": str(record.id)})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    """The shared keyset parser (#321, #332): any hand-made cursor is a 422, never a 500."""
    try:
        raw = decode_keyset(cursor)
        return keyset_time(raw["at"]), keyset_id(raw)
    except CURSOR_ERRORS:
        raise invalid_cursor() from None


@router.get("/question-bank/variants")
def read_variants(
    *,
    request: Request,
    _principal: Viewer,
    status: Annotated[VariantStatus | None, Query()] = None,
    probe_key: Annotated[str | None, Query(max_length=64)] = None,
    included: Annotated[bool | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[str | None, Query()] = None,
) -> VariantPage:
    """Drafted variants, oldest first, each with the ACTIVE KB's English original (docs/18 §2).
    ``status=PENDING_REVIEW`` is the review queue; ``status=APPROVED&included=false`` is what
    "Approve batch" would take."""
    after = _decode_cursor(cursor) if cursor else None
    with _platform(request).sessions() as session:
        records = list_variants(
            session,
            status=status,
            probe_key=probe_key,
            included=included,
            limit=limit + 1,
            after=after,
        )
        page, more = records[:limit], len(records) > limit
        originals = _originals(session, {r.probe_key for r in page})
    return VariantPage(
        items=[VariantView.of(r, originals.get(r.probe_key)) for r in page],
        next_cursor=_encode_cursor(page[-1]) if more and page else None,
    )


@router.post("/question-bank/generate", status_code=202, response_model=GenerateQueued)
def generate_variants(
    body: GenerateRequest,
    *,
    principal: Fde,
    raw: RawBody,
    key: IdempotencyKey,
    request: Request,
) -> JSONResponse:
    """Queue an ``LLM_QUESTION_VARIANTS`` job: one draft per language for the probe (docs/15
    §1). 404 when the ACTIVE KB's question bank has no such probe."""
    platform = _platform(request)
    languages = list(dict.fromkeys(body.languages))

    def run(session: Session) -> tuple[int, Any]:
        active = active_version(session)
        if active is None:
            raise DelphiError("There is no ACTIVE KB version.", code=ProblemCode.NOT_INITIALISED)
        canonical_variant(active.kb, body.probe_key)
        job = enqueue(
            session,
            platform.clock,
            JobType.LLM_QUESTION_VARIANTS,
            # Per user, as request keys are (#321): two users' same key are two jobs.
            idempotency_key=job_key(JobType.LLM_QUESTION_VARIANTS.value, principal.user_id, key),
            params={"probe_key": body.probe_key, "languages": languages},
            created_by=principal.user_id,
        )
        return HTTPStatus.ACCEPTED, {"job_id": str(job.job_id), "created": job.created}

    return run_idempotent(request, raw, principal, key, run)


@router.post("/question-bank/variants/{variant_id}/review")
def review_variant(
    variant_id: UUID, body: ReviewRequest, *, principal: Fde, request: Request
) -> VariantView:
    """APPROVE (optionally with ``edited_text``) or REJECT a PENDING_REVIEW variant, or WITHDRAW
    an APPROVED one that no KB version holds yet (with a ``reason``): it becomes REJECTED, so the
    next batch goes ahead without it. Audited. 404 for an unknown variant, 409 for a variant in
    any other state, 422 for an edit on anything but an approval, an edit with a link or a phone
    number (docs/15 §5), or a withdrawal without a reason (only a withdrawal takes one)."""
    platform = _platform(request)
    with platform.sessions.begin() as session:
        reviewed = review(
            session,
            platform.clock,
            variant_id,
            body.decision,
            reviewer=principal.user_id,
            edited_text=body.edited_text,
            reason=body.reason,
        )
        originals = _originals(session, {reviewed.probe_key})
    return VariantView.of(reviewed, originals.get(reviewed.probe_key))


@router.post("/question-bank/approve-batch", status_code=201, response_model=BatchView)
def approve_variants(
    *, principal: Fde, raw: RawBody, key: IdempotencyKey, request: Request
) -> JSONResponse:
    """docs/07 §9 "Approve batch": every APPROVED variant not yet included goes into one new
    CANDIDATE KB version (parent = ACTIVE), for the KB lifecycle to promote (docs/07 §1). 409
    when none is waiting; 422 ``KB_VALIDATION_FAILED`` when the result breaks a KB rule, naming
    each variant at fault by its id, for the FDE to withdraw."""
    platform = _platform(request)

    def run(session: Session) -> tuple[int, Any]:
        batch = approve_batch(
            session, platform.clock, user=principal.user_id, classifiers=CLASSIFIER_NAMES
        )
        return HTTPStatus.CREATED, {
            "kb_version_id": batch.kb_version_id,
            "variant_count": batch.variant_count,
            "variant_ids": [str(i) for i in batch.variant_ids],
        }

    reply = run_idempotent(request, raw, principal, key, run)
    if reply.headers.get(REPLAY_HEADER) == "true" and reply.status_code == HTTPStatus.CREATED:
        _refuse_a_deleted_batch(platform, json.loads(bytes(reply.body))["kb_version_id"])
    return reply


def _refuse_a_deleted_batch(platform: Platform, version_id: int) -> None:
    """A replayed batch whose version a demo reset has since deleted (#376): replaying 201 would
    report a version that is gone. 409. The reset kept the batch's variants from before the seed
    (they wait for the next batch again) and deleted those drafted since (#443 review)."""
    with platform.sessions() as session:
        found = session.execute(
            select(kb_versions.c.id).where(kb_versions.c.id == version_id)
        ).one_or_none()
    if found is None:
        raise InvalidStateTransitionError(
            f"The KB version this batch made (v{version_id}) no longer exists: a demo reset"
            " deleted it. Its variants drafted before the seed wait for the next batch again"
            " (approve it with a new Idempotency-Key); those drafted since were deleted with"
            " it, so draft and review them again."
        )


@router.get("/question-bank/variants/{variant_id}")
def read_variant(variant_id: UUID, *, request: Request, _principal: Viewer) -> VariantView:
    with _platform(request).sessions() as session:
        record = get_variant(session, variant_id)
        if record is None:
            raise NotFoundError(f"No question variant {variant_id}.")
        originals = _originals(session, {record.probe_key})
    return VariantView.of(record, originals.get(record.probe_key))
