"""Evaluation runs in the database (docs/22 §1 step 8, docs/16 "Learning, evaluation", #125).

``POST /evaluations`` queues ``RUN_EVALUATION`` on a profile; the job (``delphi.evaluation.jobs``)
generates its dataset in memory, replays it, and stores one ``evaluations`` row: every policy's
metrics with their CIs and the markdown report. The bank is not touched.

This module is what the api needs: the table, the request, and the reads. It imports none of
the evaluation's heavy machinery.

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

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    MetaData,
    Table,
    Text,
    Uuid,
    func,
    select,
    tuple_,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.jobs import Enqueued, JobStatus, JobType, enqueue, requeue_failed
from delphi.platform.locks import EVALUATION_REQUEST_LOCK_KEY
from delphi.platform.tables import jobs

metadata = MetaData(schema="delphi")

evaluations = Table(
    "evaluations",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("job_id", Uuid, nullable=False, unique=True),
    Column("profile", Text, nullable=False),
    Column("dataset_seed", BigInteger, nullable=False),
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
# The params a RUN_EVALUATION job carries (request_evaluation).
PARAM_NAMES = ("profile", "policies", "seed")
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
    profile: str,
    policies: Collection[str],
    seed: int,
    idempotency_key: str,
    created_by: UUID | None,
    allowed_profiles: Collection[str],
) -> Enqueued:
    """Queue ``RUN_EVALUATION`` in the caller's transaction. A key already used returns that
    job. 422 for a profile with no evaluation window, one this deployment may not generate
    (``DELPHI_DATASET_PROFILES``: `eval` needs more memory than the home server has, docs/23
    §4), or an unknown policy; 409 ``JOB_ALREADY_RUNNING`` while an evaluation is queued or
    running. The check and the enqueue hold a lock, so two requests at once cannot both pass
    it."""
    session.execute(select(func.pg_advisory_xact_lock(EVALUATION_REQUEST_LOCK_KEY)))
    known = session.execute(
        select(jobs.c.id).where(jobs.c.idempotency_key == idempotency_key)
    ).scalar_one_or_none()
    if known is not None:
        return Enqueued(known, created=False)
    _admit(session, profile=profile, policies=policies, allowed_profiles=allowed_profiles)
    return enqueue(
        session,
        clock,
        JobType.RUN_EVALUATION,
        idempotency_key=idempotency_key,
        params={
            "profile": profile,
            "policies": [p for p in POLICY_NAMES if p in set(policies)],
            "seed": seed,
        },
        created_by=created_by,
        max_attempts=1,  # deterministic: a failed run fails the same way again
    )


def retry_evaluation(
    session: Session, clock: Clock, job_id: UUID, *, allowed_profiles: Collection[str]
) -> bool:
    """``POST /jobs/{id}/retry`` for a FAILED ``RUN_EVALUATION`` (#341), in the caller's
    transaction. The run is queued again only if a new request with its params would be: the
    same lock (58) and the same refusals (422 for a policy or profile this deployment does not
    evaluate, 409 ``JOB_ALREADY_RUNNING`` while another evaluation is queued or running).
    False if the job is not a FAILED ``RUN_EVALUATION``."""
    session.execute(select(func.pg_advisory_xact_lock(EVALUATION_REQUEST_LOCK_KEY)))
    params = session.execute(
        select(jobs.c.params).where(
            jobs.c.id == job_id,
            jobs.c.type == JobType.RUN_EVALUATION.value,
            jobs.c.status == JobStatus.FAILED.value,
        )
    ).scalar_one_or_none()
    if params is None:
        return False
    policies = params.get("policies")
    _admit(
        session,
        profile=str(params.get("profile")),
        policies=[str(p) for p in policies] if isinstance(policies, list) else [],
        allowed_profiles=allowed_profiles,
    )
    return requeue_failed(session, clock, job_id)


def _admit(
    session: Session,
    *,
    profile: str,
    policies: Collection[str],
    allowed_profiles: Collection[str],
) -> None:
    """The checks a run passes to be queued, new or retried. The caller holds lock 58."""
    unknown = sorted(set(policies) - set(POLICY_NAMES))
    if not policies or unknown:
        raise DelphiError(
            f"Choose policies from {', '.join(POLICY_NAMES)}"
            + (f"; unknown: {', '.join(unknown)}." if unknown else "."),
            code=ProblemCode.VALIDATION_FAILED,
        )
    if profile not in WINDOWED_PROFILES:
        raise DelphiError(
            f"The {profile} profile has no evaluation window; evaluate test or eval (docs/22 §1).",
            code=ProblemCode.VALIDATION_FAILED,
        )
    if profile not in allowed_profiles:
        raise DelphiError(
            f"This deployment does not generate the {profile} profile (DELPHI_DATASET_PROFILES).",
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


def unrunnable(params: Mapping[str, Any], allowed_profiles: Collection[str]) -> list[str]:
    """Why this release cannot run a ``RUN_EVALUATION`` job's params; empty when it can
    (#341). A run queued by another release (a newer one, then rolled back) may carry a param,
    a policy or a profile this one does not know: the job fails with these reasons instead of
    running something other than what was asked (docs/22 §1)."""
    problems: list[str] = []
    extra = sorted(set(params) - set(PARAM_NAMES))
    if extra:
        problems.append(f"unknown params: {', '.join(extra)}")
    missing = [name for name in PARAM_NAMES if name not in params]
    if missing:
        problems.append(f"missing params: {', '.join(missing)}")
    if "profile" in params:
        profile = params["profile"]
        if profile not in WINDOWED_PROFILES:
            problems.append(f"profile {profile!r} has no evaluation window")
        elif profile not in allowed_profiles:
            problems.append(f"profile {profile!r} is not in DELPHI_DATASET_PROFILES")
    if "policies" in params:
        policies = params["policies"]
        if not isinstance(policies, list) or not policies:
            problems.append("policies must be a non-empty list")
        else:
            unknown = sorted({str(p) for p in policies} - set(POLICY_NAMES))
            if unknown:
                problems.append(f"unknown policies: {', '.join(unknown)}")
    if "seed" in params:
        seed = params["seed"]
        if isinstance(seed, bool) or not isinstance(seed, int):
            problems.append(f"seed {seed!r} is not an integer")
    return problems


@dataclass(frozen=True, slots=True)
class StoredEvaluation:
    id: UUID
    job_id: UUID
    profile: str
    dataset_seed: int
    policies: list[str]
    seed: int
    metrics: Mapping[str, Mapping[str, Mapping[str, Number]]]  # policy → metric → estimate
    report: str
    created_at: datetime


def _stored(row: Any) -> StoredEvaluation:
    return StoredEvaluation(
        row.id,
        row.job_id,
        row.profile,
        int(row.dataset_seed),
        list(row.policies),
        int(row.seed),
        row.metrics,
        row.report,
        row.created_at,
    )


@dataclass(frozen=True, slots=True)
class EvaluationSummaryRecord:
    """A run without its metrics and report, for the list."""

    id: UUID
    job_id: UUID
    profile: str
    dataset_seed: int
    policies: list[str]
    seed: int
    created_at: datetime


def list_evaluations(
    session: Session, *, limit: int, before: UUID | None = None
) -> list[EvaluationSummaryRecord]:
    """The newest runs first, after the run ``before`` (keyset paging on the
    ``(created_at, id)`` index). The metrics and the report are not read."""
    e = evaluations.c
    query = (
        select(e.id, e.job_id, e.profile, e.dataset_seed, e.policies, e.seed, e.created_at)
        .order_by(e.created_at.desc(), e.id.desc())
        .limit(limit)
    )
    if before is not None:
        anchor = select(e.created_at, e.id).where(e.id == before).subquery()
        query = query.where(
            tuple_(e.created_at, e.id) < select(anchor.c.created_at, anchor.c.id).scalar_subquery()
        )
    return [
        EvaluationSummaryRecord(
            r.id,
            r.job_id,
            r.profile,
            int(r.dataset_seed),
            list(r.policies),
            int(r.seed),
            r.created_at,
        )
        for r in session.execute(query)
    ]


def get_evaluation(session: Session, evaluation_id: UUID) -> StoredEvaluation | None:
    row = session.execute(
        select(evaluations).where(evaluations.c.id == evaluation_id)
    ).one_or_none()
    return _stored(row) if row is not None else None
