"""Evaluations (docs/16 "Learning, evaluation, metrics", docs/22 §1 step 8, #125): an admin
starts one on a profile; anyone may read the runs, their metrics with CIs, and the markdown
report (docs/22 §6)."""

from __future__ import annotations

import base64
from datetime import datetime
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from delphi.api.idempotency import IdempotencyKey, RawBody, job_key, run_idempotent
from delphi.api.parsing import CURSOR_ERRORS, decode_cursor, invalid_cursor
from delphi.api.routers import API_PREFIX
from delphi.api.routers.jobs import JobView
from delphi.api.security import Permission, Principal, require
from delphi.evaluation.store import (
    POLICY_NAMES,
    EvaluationSummaryRecord,
    StoredEvaluation,
    get_evaluation,
    list_evaluations,
    request_evaluation,
)
from delphi.platform.errors import NotFoundError
from delphi.platform.jobs import get_job
from delphi.platform.wiring import Platform

router = APIRouter(prefix=API_PREFIX, tags=["evaluation"])
Admin = Annotated[Principal, Depends(require(Permission.ADMIN))]
Viewer = Annotated[Principal, Depends(require(Permission.VIEW))]
MAX_SEED = 2**63 - 1  # evaluations.seed is a bigint
DEFAULT_SEED = 7  # docs/22 §1
DEFAULT_LIMIT, MAX_LIMIT = 20, 200  # docs/16 §1
MARKDOWN = "text/markdown; charset=utf-8"

PolicyName = Literal["B1", "B2", "DELPHI", "DELPHI-myopic", "DELPHI-no-active"]
# A metric's value or bound: a number, "inf" for +∞ (an unresolved hold), or null (undefined).
Number = float | Literal["inf"] | None


class EvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: Literal["test", "eval"] = Field(
        default="test", description="generated in memory; the bank is not touched"
    )
    policies: list[PolicyName] = Field(
        default_factory=lambda: [cast(PolicyName, p) for p in POLICY_NAMES],
        min_length=1,
        description="default: all five",
    )
    seed: int = Field(default=DEFAULT_SEED, ge=0, le=MAX_SEED)


class EstimateView(BaseModel):
    """A metric's value and its 95% cluster-bootstrap CI (docs/22 §1 step 7)."""

    value: Number
    low: Number
    high: Number


class EvaluationSummary(BaseModel):
    id: UUID
    job_id: UUID
    profile: str
    dataset_seed: int
    policies: list[str]
    seed: int
    created_at: datetime


class EvaluationView(EvaluationSummary):
    # policy → metric → estimate; `info_yield_bits[<probe>]` metrics are DELPHI's per probe.
    metrics: dict[str, dict[str, EstimateView]]


class EvaluationPage(BaseModel):
    items: list[EvaluationSummary]
    next_cursor: str | None


def _platform(request: Request) -> Platform:
    platform: Platform = request.app.state.platform
    return platform


def _encode_cursor(evaluation_id: UUID) -> str:
    return base64.urlsafe_b64encode(evaluation_id.bytes).decode().rstrip("=")


def _decode_cursor(cursor: str) -> UUID:
    try:
        return UUID(bytes=decode_cursor(cursor))
    except CURSOR_ERRORS:
        raise invalid_cursor() from None


def _summary(e: StoredEvaluation | EvaluationSummaryRecord) -> EvaluationSummary:
    return EvaluationSummary(
        id=e.id,
        job_id=e.job_id,
        profile=e.profile,
        dataset_seed=e.dataset_seed,
        policies=e.policies,
        seed=e.seed,
        created_at=e.created_at,
    )


def _found(request: Request, evaluation_id: UUID) -> StoredEvaluation:
    with _platform(request).sessions() as session:
        found = get_evaluation(session, evaluation_id)
    if found is None:
        raise NotFoundError("No evaluation with this id.")
    return found


@router.post("/evaluations", status_code=202, response_model=JobView)
def start_evaluation(
    admin: Admin,
    body: EvaluationRequest,
    raw: RawBody,
    key: IdempotencyKey,
    request: Request,
) -> JSONResponse:
    """Queue a `RUN_EVALUATION` job on a profile (202 with the job). 422 for a profile this
    deployment does not generate (`DELPHI_DATASET_PROFILES`); 409 `JOB_ALREADY_RUNNING` while one
    runs."""
    platform = _platform(request)

    def start(session: Session) -> tuple[int, Any]:
        queued = request_evaluation(
            session,
            platform.clock,
            profile=body.profile,
            policies=body.policies,
            seed=body.seed,
            idempotency_key=job_key("RUN_EVALUATION", admin.user_id, key),
            created_by=admin.user_id,
            allowed_profiles=platform.settings.allowed_dataset_profiles,
        )
        record = get_job(session, queued.job_id)
        assert record is not None
        return 202, JobView.of(record)

    return run_idempotent(request, raw, admin, key, start)


@router.get("/evaluations")
def read_evaluations(
    request: Request,
    _viewer: Viewer,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[str | None, Query()] = None,
) -> EvaluationPage:
    """The runs, newest first, a page at a time (docs/16 §1)."""
    before = _decode_cursor(cursor) if cursor else None
    with _platform(request).sessions() as session:
        rows = list_evaluations(session, limit=limit + 1, before=before)
    page, more = rows[:limit], len(rows) > limit
    return EvaluationPage(
        items=[_summary(r) for r in page],
        next_cursor=_encode_cursor(page[-1].id) if more and page else None,
    )


@router.get("/evaluations/{evaluation_id}")
def read_evaluation(evaluation_id: UUID, request: Request, _viewer: Viewer) -> EvaluationView:
    """One run with every policy's metrics and their CIs."""
    found = _found(request, evaluation_id)
    return EvaluationView(
        **_summary(found).model_dump(),
        metrics={
            policy: {name: EstimateView.model_validate(e) for name, e in results.items()}
            for policy, results in found.metrics.items()
        },
    )


@router.get(
    "/evaluations/{evaluation_id}/report",
    response_class=Response,
    responses={200: {"content": {MARKDOWN: {}}, "description": "docs/22 §6 markdown"}},
)
def read_report(evaluation_id: UUID, request: Request, _viewer: Viewer) -> Response:
    """The run's markdown report (docs/22 §6), for
    `docs/reports/evaluation-<profile>-<date>.md`."""
    found = _found(request, evaluation_id)
    name = f"evaluation-{found.profile}-{found.created_at.date().isoformat()}.md"
    return Response(
        found.report,
        media_type=MARKDOWN,
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )
