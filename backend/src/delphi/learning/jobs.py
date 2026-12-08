"""The learning jobs: ``RUN_LEARNING`` (docs/12 §2, #120), the job around ``delphi.learning.run``,
and ``PROBE_YIELD_DAILY`` (docs/12 §5, #356), around ``delphi.learning.probe_yield``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from delphi.learning.dirichlet import LearningParams
from delphi.learning.drift import DriftConfig
from delphi.learning.probe_yield import degraded, refresh, utc_day, window_start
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
    """Rebuild ``probe_yield_daily`` up to today, then set the gauge for the sources with rows in
    today's window. Skipped, changing nothing, while another refresh runs."""

    sessions: sessionmaker[Session]
    clock: Clock
    config: DriftConfig

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        today = utc_day(self.clock.now())
        with self.sessions.begin() as session:
            rows = refresh(session, today, self.config)
            if rows is None:
                return {"skipped": "another probe-yield refresh is running"}
            down = {a.source_key for a in degraded(session, today, self.config)}
            # Set while the refresh still holds its lock (#388 review): refreshes then publish
            # in the order they write, so an earlier one can't overwrite a later one's gauge. If
            # the commit fails, the job fails, and its retry sets the gauge again.
            first = window_start(today, self.config)
            PROBE_YIELD_DEGRADED.clear()  # a source with no rows any more has no series
            for source in sorted({r.source_key for r in rows if r.day >= first}):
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
