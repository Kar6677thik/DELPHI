"""The learning jobs: ``RUN_LEARNING`` (docs/12 §2, #120), the job around ``delphi.learning.run``,
and ``PROBE_YIELD_DAILY`` (docs/12 §5, #356), around ``delphi.learning.probe_yield``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from delphi.learning.dirichlet import LearningParams
from delphi.learning.drift import DriftConfig
from delphi.learning.probe_yield import degraded, refresh, utc_day
from delphi.learning.run import run_learning
from delphi.platform.clock import Clock
from delphi.platform.jobs import JobContext, JobRegistry, JobType
from delphi.platform.metrics import PROBE_YIELD_DEGRADED


@dataclass(frozen=True, slots=True)
class RunLearningJob:
    sessions: sessionmaker[Session]
    clock: Clock
    params: LearningParams
    max_subjects: int

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        with self.sessions.begin() as session:
            done = run_learning(
                session,
                self.clock,
                job_id=ctx.job.id,
                params=self.params,
                max_subjects=self.max_subjects,
            )
        # The job's result: what the API's job view shows; the full report is on the run.
        return {
            "learning_run_id": done["learning_run_id"],
            "candidate_kb_version_id": done["candidate_kb_version_id"],
            "rows_changed": done["rows_changed"],
            "held_out_log_loss": done["held_out_log_loss"],
        }


@dataclass(frozen=True, slots=True)
class ProbeYieldDailyJob:
    """Rebuild today's window of ``probe_yield_daily``, then set the gauge from those rows."""

    sessions: sessionmaker[Session]
    clock: Clock
    config: DriftConfig

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        today = utc_day(self.clock.now())
        with self.sessions.begin() as session:
            rows = refresh(session, today, self.config)
            alerts = degraded(session, today, self.config)
        down = {a.source_key for a in alerts}
        PROBE_YIELD_DEGRADED.clear()  # a source with no rows any more has no series
        for source in sorted({r.source_key for r in rows}):
            PROBE_YIELD_DEGRADED.labels(source_key=source).set(1 if source in down else 0)
        return {"day": today.isoformat(), "rows": len(rows), "degraded": sorted(down)}


def register_learning_jobs(
    registry: JobRegistry,
    *,
    sessions: sessionmaker[Session],
    clock: Clock,
    params: LearningParams,
    max_subjects: int,
    drift: DriftConfig,
) -> None:
    registry.register(JobType.RUN_LEARNING, RunLearningJob(sessions, clock, params, max_subjects))
    registry.register(JobType.PROBE_YIELD_DAILY, ProbeYieldDailyJob(sessions, clock, drift))
