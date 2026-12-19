"""KB versions (docs/16 §2 "Scout, typologies, KB", FR-KB-04, #15, #119).

List, get, diff and export; promote a SHADOW version, roll a RETIRED one back, reject a
CANDIDATE or SHADOW one (docs/07 §1, docs/11 §6). A typology draft's version is promoted as
its draft is (four-eyes against the draft's editors). Creating and rebasing versions arrive with
their producers (learning runs, #120).
"""

from __future__ import annotations

import base64
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from delphi.api.parsing import CURSOR_ERRORS, DIGITS, decode_cursor, invalid_cursor
from delphi.api.routers import API_PREFIX
from delphi.api.security import Permission, Principal, require
from delphi.kb.diff import DiffOp, diff_content
from delphi.kb.export import export_zip
from delphi.kb.lifecycle import lifecycle_lock, promote, reject, rollback
from delphi.kb.question_promotion import promote_question_batch
from delphi.kb.store import (
    KbStatus,
    StoredVersion,
    VersionSummary,
    content_of,
    get_version,
    list_versions,
)
from delphi.learning.api import promote_learning_candidate
from delphi.platform.errors import DelphiError, NotFoundError, ProblemCode
from delphi.platform.settings import Environment
from delphi.platform.wiring import Platform
from delphi.probes.registry import CLASSIFIER_NAMES
from delphi.scout.api import promote_draft, typology_drafts
from delphi.sensing.api import model_hypotheses

router = APIRouter(prefix=API_PREFIX, tags=["kb"])

DEFAULT_LIMIT = 50
MAX_LIMIT = 200  # docs/16 §1

Viewer = Annotated[Principal, Depends(require(Permission.VIEW))]
Engineer = Annotated[Principal, Depends(require(Permission.FDE))]


def _platform(request: Request) -> Platform:
    platform: Platform = request.app.state.platform
    return platform


class KbVersionSummaryView(BaseModel):
    id: int
    status: KbStatus
    parent_id: int | None
    content_sha256: str
    change_summary: str
    created_by: UUID | None
    created_at: datetime
    activated_at: datetime | None

    @staticmethod
    def of(v: VersionSummary | StoredVersion) -> KbVersionSummaryView:
        return KbVersionSummaryView(
            id=v.id,
            status=v.status,
            parent_id=v.parent_id,
            content_sha256=v.content_sha256,
            change_summary=v.change_summary,
            created_by=v.created_by,
            created_at=v.created_at,
            activated_at=v.activated_at,
        )


class KbVersionView(KbVersionSummaryView):
    approved_by: UUID | None
    retired_at: datetime | None
    rollback_reason: str | None
    content: dict[str, Any]


class KbVersionPage(BaseModel):
    items: list[KbVersionSummaryView]
    next_cursor: str | None


class KbChangeView(BaseModel):
    path: str  # JSON Pointer (RFC 6901) into the content
    op: DiffOp
    before: Any = None
    after: Any = None


class KbDiffView(BaseModel):
    version_id: int
    against_id: int
    changes: list[KbChangeView]


def _encode_cursor(version_id: int) -> str:
    return base64.urlsafe_b64encode(str(version_id).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> int:
    try:
        version = DIGITS.fullmatch(decode_cursor(cursor).decode("ascii"))
        if version is None:
            raise ValueError("the cursor is not a version id")
        return int(version.group())
    except CURSOR_ERRORS:
        raise invalid_cursor() from None


def _get(request: Request, version_id: int) -> StoredVersion:
    with _platform(request).sessions() as session:
        version = get_version(session, version_id)
    if version is None:
        raise NotFoundError("No KB version with this id.")
    return version


@router.get("/kb/versions")
def read_kb_versions(
    request: Request,
    _principal: Viewer,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[str | None, Query()] = None,
) -> KbVersionPage:
    """Newest first, without the content."""
    before = _decode_cursor(cursor) if cursor else None
    with _platform(request).sessions() as session:
        found = list_versions(session, limit=limit + 1, before_id=before)
    page, more = found[:limit], len(found) > limit
    return KbVersionPage(
        items=[KbVersionSummaryView.of(v) for v in page],
        next_cursor=_encode_cursor(page[-1].id) if more and page else None,
    )


def _view(v: StoredVersion) -> KbVersionView:
    return KbVersionView(
        **KbVersionSummaryView.of(v).model_dump(),
        approved_by=v.approved_by,
        retired_at=v.retired_at,
        rollback_reason=v.rollback_reason,
        content=content_of(v.kb),
    )


@router.get("/kb/versions/{version_id}")
def read_kb_version(version_id: int, request: Request, _principal: Viewer) -> KbVersionView:
    return _view(_get(request, version_id))


class ReasonRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


class PromoteRequest(BaseModel):
    # A learning candidate past the held-out log-loss guard needs one (docs/12 §2).
    override_reason: str | None = Field(default=None, max_length=2000)


class OptionalReasonRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=2000)


def _is_demo(platform: Platform) -> bool:
    return platform.settings.env is Environment.DEMO


@router.post("/kb/versions/{version_id}/promote")
def promote_kb_version(
    version_id: int,
    request: Request,
    principal: Engineer,
    body: PromoteRequest | None = None,
) -> KbVersionView:
    """SHADOW → ACTIVE (docs/07 §1, docs/11 §6), a learning run's CANDIDATE → ACTIVE
    (docs/12 §2), or a question-bank batch's (docs/07 §9); the previous ACTIVE is retired. 409
    `KB_STALE_PARENT` when its parent is no longer ACTIVE; `LEARNING_GUARD` when a learning
    candidate's held-out log loss is worse than its parent's by more than
    `DELPHI_LEARNING_PROMOTION_MAX_LOSS_INCREASE` (or was not scored) and no `override_reason` is
    given; `SHADOW_INSUFFICIENT` below `scout.shadow_min_sessions` (`…_demo` in DEMO);
    `FOUR_EYES_REQUIRED` when the approver edited the typology draft it came from (or, for any
    other SHADOW version, created it); and `INVALID_STATE_TRANSITION` for any other status (any
    other CANDIDATE, which can't be shadowed either). 422 `KB_VALIDATION_FAILED` when a
    question-bank batch's version does more than add approved variants, or when its KB-only
    typologies' `open_mass_share` values would sum to more than 0.9 under the sensing models
    ACTIVE now (docs/06 §11)."""
    platform = _platform(request)
    with platform.sessions.begin() as session:
        # Before the draft lookup: a draft entering shadow meanwhile waits, so its version is
        # always promoted under the draft's four-eyes rule, never the creator-only one.
        lifecycle_lock(session)
        t = typology_drafts.c
        draft = session.execute(
            select(t.id).where(t.shadow_kb_version_id == version_id)
        ).scalar_one_or_none()
        models = model_hypotheses(session)
        if draft is not None:
            promote_draft(
                session,
                platform.clock,
                draft,
                by=principal.user_id,
                demo=_is_demo(platform),
                model_hypotheses=models,
            )
        elif (
            promote_learning_candidate(
                session,
                platform.clock,
                version_id,
                by=principal.user_id,
                override_reason=body.override_reason if body is not None else None,
                max_increase=platform.settings.learning_promotion_max_loss_increase,
                model_hypotheses=models,
            )
            is None
            and promote_question_batch(
                session,
                platform.clock,
                version_id,
                by=principal.user_id,
                model_hypotheses=models,
                classifiers=CLASSIFIER_NAMES,
            )
            is None
        ):
            # No draft's, learning run's or batch's: a SHADOW, approved by anyone but its maker.
            version = get_version(session, version_id)
            if version is None:
                raise NotFoundError("No KB version with this id.")
            promote(
                session,
                platform.clock,
                version_id,
                by=principal.user_id,
                demo=_is_demo(platform),
                model_hypotheses=models,
                not_by=[version.created_by] if version.created_by is not None else [],
            )
        promoted = get_version(session, version_id)
        assert promoted is not None
        return _view(promoted)


@router.post("/kb/versions/{version_id}/rollback")
def rollback_kb_version(
    version_id: int, body: ReasonRequest, request: Request, principal: Engineer
) -> KbVersionView:
    """RETIRED → ACTIVE again, with a reason (docs/07 §1); the current ACTIVE is retired. 422
    `KB_VALIDATION_FAILED` when the version's KB-only typologies' `open_mass_share` values would
    sum to more than 0.9 under the sensing models ACTIVE now (docs/06 §11)."""
    platform = _platform(request)
    with platform.sessions.begin() as session:
        # Before the models are read: an artifact activation takes it first too (#464).
        lifecycle_lock(session)
        restored = rollback(
            session,
            platform.clock,
            version_id,
            by=principal.user_id,
            reason=body.reason,
            model_hypotheses=model_hypotheses(session),
        )
        return _view(restored)


@router.post("/kb/versions/{version_id}/reject")
def reject_kb_version(
    version_id: int, body: OptionalReasonRequest, request: Request, principal: Engineer
) -> KbVersionView:
    """CANDIDATE or SHADOW → REJECTED (docs/07 §1). A typology draft's SHADOW version is
    rejected with its draft (`POST /typology-drafts/{id}/reject`)."""
    platform = _platform(request)
    with platform.sessions.begin() as session:
        # Before the linked-draft check: a draft entering shadow meanwhile waits, so a version
        # is never rejected while its draft stays IN_SHADOW.
        lifecycle_lock(session)
        t = typology_drafts.c
        if (
            session.execute(select(t.id).where(t.shadow_kb_version_id == version_id)).first()
            is not None
        ):
            raise DelphiError(
                "This version belongs to a typology draft in shadow: reject the draft.",
                code=ProblemCode.INVALID_STATE_TRANSITION,
            )
        reject(session, platform.clock, version_id, by=principal.user_id, reason=body.reason)
        rejected = get_version(session, version_id)
        assert rejected is not None
        return _view(rejected)


@router.get("/kb/versions/{version_id}/diff")
def read_kb_diff(
    version_id: int,
    request: Request,
    _principal: Viewer,
    against: Annotated[int | None, Query(description="default: the version's parent")] = None,
) -> KbDiffView:
    """What changed from ``against`` (default: the parent) to this version."""
    version = _get(request, version_id)
    against_id = against if against is not None else version.parent_id
    if against_id is None:
        raise DelphiError(
            "This version has no parent: pass `against`.", code=ProblemCode.VALIDATION_FAILED
        )
    base = _get(request, against_id)
    changes = diff_content(content_of(base.kb), content_of(version.kb))
    return KbDiffView(
        version_id=version.id,
        against_id=base.id,
        changes=[
            KbChangeView(path=c.path, op=c.op, before=c.before, after=c.after) for c in changes
        ],
    )


@router.get(
    "/kb/versions/{version_id}/export",
    response_class=Response,
    responses={200: {"content": {"application/zip": {}}, "description": "The YAML tree"}},
)
def export_kb_version(version_id: int, request: Request, _principal: Viewer) -> Response:
    """The version as the `kb/` YAML tree, zipped (docs/07 §1)."""
    v = _get(request, version_id)
    return Response(
        export_zip(v.kb, version_id=v.id, content_sha256=v.content_sha256),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="delphi-kb-v{v.id}.zip"'},
    )
