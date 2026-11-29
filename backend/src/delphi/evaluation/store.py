"""Evaluation runs in the database (docs/22 §1 step 8, docs/16 "Learning, evaluation", #125).

``POST /evaluations`` queues ``RUN_EVALUATION`` on the dataset in the bank; the job
(``delphi.evaluation.jobs``) replays it in memory and stores one ``evaluations`` row: every
policy's metrics with their CIs and the markdown report. This module is what the api needs: the
table, the request, and the reads. It imports none of the evaluation's heavy machinery.

**Infinity.** A hold resolution time is +∞ when a hold is never resolved (docs/22 §4). JSON has
no infinity, so a metric's value or bound is stored as the string ``"inf"`` there.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import BigInteger, Column, DateTime, MetaData, Table, Text, Uuid, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, InvalidStateTransitionError, ProblemCode
from delphi.platform.jobs import Enqueued, JobStatus, JobType, enqueue
from delphi.platform.tables import jobs
from delphi.sim.api import current_dataset

metadata = MetaData(schema="delphi")

evaluations = Table(
    "evaluations",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("job_id", Uuid, nullable=False, unique=True),
    Column("dataset_id", Uuid, nullable=False),
    Column("policies", JSONB, nullable=False),
    Column("seed", BigInteger, nullable=False),
    Column("metrics", JSONB, nullable=False),
    Column("report", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

# docs/22 §2. Kept here, not imported from the pipeline, so the api stays light.
POLICY_NAMES = ("B1", "B2", "DELPHI", "DELPHI-myopic", "DELPHI-no-active")
# The profiles with an evaluation window (docs/14 §4): `demo` has none.
WINDOWED_PROFILES = frozenset({"test", "eval"})
INFINITY = "inf"
_ACTIVE = (JobStatus.QUEUED.value, JobStatus.RUNNING.value)

Number = float | str | None  # a metric's value or bound; "inf" for +∞


def encode(value: float | None) -> Number:
    """A metric value as jsonb can hold it."""
    if value is None or math.isnan(value):
        return None
    return INFINITY if math.isinf(value) and value > 0 else value


def request_evaluation(
    session: Session,
    clock: Clock,
    *,
    dataset_id: UUID,
    policies: Collection[str],
    seed: int,
    idempotency_key: str,
    created_by: UUID | None,
) -> Enqueued:
    """Queue ``RUN_EVALUATION`` in the caller's transaction. A key already used returns that
    job. 422 for a dataset that is not the bank's, a profile with no evaluation window, or an
    unknown policy; 409 ``JOB_ALREADY_RUNNING`` while an evaluation is queued or running."""
    known = session.execute(
        select(jobs.c.id).where(jobs.c.idempotency_key == idempotency_key)
    ).scalar_one_or_none()
    if known is not None:
        return Enqueued(known, created=False)
    unknown = sorted(set(policies) - set(POLICY_NAMES))
    if not policies or unknown:
        raise DelphiError(
            f"Choose policies from {', '.join(POLICY_NAMES)}"
            + (f"; unknown: {', '.join(unknown)}." if unknown else "."),
            code=ProblemCode.VALIDATION_FAILED,
        )
    dataset = current_dataset(session)
    if dataset is None:
        raise InvalidStateTransitionError("There is no dataset to evaluate; generate one first.")
    if dataset.id != dataset_id:
        raise DelphiError(
            f"Dataset {dataset_id} is not the one in the bank ({dataset.id}).",
            code=ProblemCode.VALIDATION_FAILED,
        )
    if dataset.profile not in WINDOWED_PROFILES:
        raise DelphiError(
            f"The {dataset.profile} profile has no evaluation window; evaluate a test or eval"
            " dataset (docs/22 §1).",
            code=ProblemCode.VALIDATION_FAILED,
        )
    running = session.execute(
        select(jobs.c.id).where(
            jobs.c.type == JobType.RUN_EVALUATION.value, jobs.c.status.in_(_ACTIVE)
        )
    ).scalar_one_or_none()
    if running is not None:
        raise DelphiError(
            f"An evaluation is already running (job {running}).",
            code=ProblemCode.JOB_ALREADY_RUNNING,
        )
    return enqueue(
        session,
        clock,
        JobType.RUN_EVALUATION,
        idempotency_key=idempotency_key,
        params={
            "dataset_id": str(dataset_id),
            "policies": [p for p in POLICY_NAMES if p in set(policies)],
            "seed": seed,
        },
        created_by=created_by,
        max_attempts=1,  # deterministic: a failed run fails the same way again
    )


@dataclass(frozen=True, slots=True)
class StoredEvaluation:
    id: UUID
    job_id: UUID
    dataset_id: UUID
    policies: list[str]
    seed: int
    metrics: Mapping[str, Mapping[str, Mapping[str, Number]]]  # policy → metric → estimate
    report: str
    created_at: datetime


def _stored(row: Any) -> StoredEvaluation:
    return StoredEvaluation(
        row.id,
        row.job_id,
        row.dataset_id,
        list(row.policies),
        int(row.seed),
        row.metrics,
        row.report,
        row.created_at,
    )


def list_evaluations(session: Session, *, limit: int) -> list[StoredEvaluation]:
    """The newest runs first."""
    e = evaluations.c
    rows = session.execute(
        select(evaluations).order_by(e.created_at.desc(), e.id.desc()).limit(limit)
    )
    return [_stored(r) for r in rows]


def get_evaluation(session: Session, evaluation_id: UUID) -> StoredEvaluation | None:
    row = session.execute(
        select(evaluations).where(evaluations.c.id == evaluation_id)
    ).one_or_none()
    return _stored(row) if row is not None else None
