"""Learning runs (docs/16 "Learning, evaluation, metrics", docs/12 §2, #120): an engineer starts
`RUN_LEARNING`; anyone reads a run's report."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from delphi.api.idempotency import IdempotencyKey, RawBody, job_key, run_idempotent
from delphi.api.routers import API_PREFIX
from delphi.api.routers.jobs import JobView
from delphi.api.security import Permission, Principal, require
from delphi.learning.run import learning_runs
from delphi.platform.errors import DelphiError, NotFoundError, ProblemCode
from delphi.platform.jobs import JobStatus, JobType, enqueue, get_job
from delphi.platform.tables import jobs
from delphi.platform.wiring import Platform

router = APIRouter(prefix=API_PREFIX, tags=["learning"])
Engineer = Annotated[Principal, Depends(require(Permission.FDE))]
Viewer = Annotated[Principal, Depends(require(Permission.VIEW))]
_ACTIVE = (JobStatus.QUEUED.value, JobStatus.RUNNING.value)


class LearningRunView(BaseModel):
    id: UUID
    job_id: UUID | None
    parent_kb_version_id: int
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
        running = session.execute(
            select(jobs.c.id).where(
                jobs.c.type == JobType.RUN_LEARNING.value, jobs.c.status.in_(_ACTIVE)
            )
        ).first()
        if running is not None:
            raise DelphiError(
                f"A learning run is already queued or running (job {running.id}).",
                code=ProblemCode.JOB_ALREADY_RUNNING,
            )
        queued = enqueue(
            session,
            platform.clock,
            JobType.RUN_LEARNING,
            idempotency_key=job_key("RUN_LEARNING", engineer.user_id, key),
            params={},
            created_by=engineer.user_id,
            max_attempts=1,  # a failed run fails the same way again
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
        row = session.execute(
            select(learning_runs).where(learning_runs.c.id == run_id)
        ).one_or_none()
    if row is None:
        raise NotFoundError("No learning run with this id.")
    return LearningRunView(
        id=row.id,
        job_id=row.job_id,
        parent_kb_version_id=row.parent_kb_version_id,
        candidate_kb_version_id=row.candidate_kb_version_id,
        report=row.report,
        created_at=row.created_at,
    )
