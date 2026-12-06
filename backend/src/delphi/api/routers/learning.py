"""Learning runs (docs/16 "Learning, evaluation, metrics", docs/12 §2, #120): an engineer starts
`RUN_LEARNING`; anyone reads a run's report."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from delphi.api.idempotency import IdempotencyKey, RawBody, job_key, run_idempotent
from delphi.api.routers import API_PREFIX
from delphi.api.routers.jobs import JobView
from delphi.api.security import Permission, Principal, require
from delphi.learning.api import get_learning_run, request_learning_run
from delphi.platform.errors import NotFoundError
from delphi.platform.jobs import get_job
from delphi.platform.wiring import Platform

router = APIRouter(prefix=API_PREFIX, tags=["learning"])
Engineer = Annotated[Principal, Depends(require(Permission.FDE))]
Viewer = Annotated[Principal, Depends(require(Permission.VIEW))]


class LearningRunView(BaseModel):
    id: UUID
    job_id: UUID | None
    parent_kb_version_id: int
    base_kb_version_id: int  # ACTIVE, or the newest pending learning candidate it built on
    candidate_kb_version_id: int | None  # None: the run had nothing new to learn
    report: dict[str, Any]
    created_at: datetime


def _platform(request: Request) -> Platform:
    platform: Platform = request.app.state.platform
    return platform


@router.post("/learning/runs", status_code=202, response_model=JobView)
def start_learning_run(
    engineer: Engineer, raw: RawBody, key: IdempotencyKey, request: Request
) -> JSONResponse:
    """Queue `RUN_LEARNING` (202 with the job): a CANDIDATE KB version and its diff report from
    the labelled sessions and cases not yet learned from (docs/12 §2). 409
    `JOB_ALREADY_RUNNING` while one is queued or running."""
    platform = _platform(request)

    def start(session: Session) -> tuple[int, Any]:
        queued = request_learning_run(
            session,
            platform.clock,
            idempotency_key=job_key("RUN_LEARNING", engineer.user_id, key),
            created_by=engineer.user_id,
        )
        record = get_job(session, queued.job_id)
        assert record is not None
        return 202, JobView.of(record)

    return run_idempotent(request, raw, engineer, key, start)


@router.get("/learning/runs/{run_id}")
def read_learning_run(run_id: UUID, request: Request, _viewer: Viewer) -> LearningRunView:
    """A run with its diff report: rows changed (old and new mean, KL, observations), the
    held-out log loss under the parent and the candidate, and the selection-bias note."""
    with _platform(request).sessions() as session:
        run = get_learning_run(session, run_id)
    if run is None:
        raise NotFoundError("No learning run with this id.")
    return LearningRunView(
        id=run.id,
        job_id=run.job_id,
        parent_kb_version_id=run.parent_kb_version_id,
        base_kb_version_id=run.base_kb_version_id,
        candidate_kb_version_id=run.candidate_kb_version_id,
        report=run.report,
        created_at=run.created_at,
    )
