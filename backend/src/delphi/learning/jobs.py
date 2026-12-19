"""The learning jobs: ``RUN_LEARNING`` (docs/12 §2, #120), the job around ``delphi.learning.run``,
and ``PROBE_YIELD_DAILY`` (docs/12 §5, #356), around ``delphi.learning.probe_yield``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy.orm import Session, sessionmaker

from delphi.learning.dirichlet import LearningParams
from delphi.learning.drift import DriftConfig
from delphi.learning.ope import OpeConfig
from delphi.learning.probe_yield import gauge_values, refresh, try_lock, utc_day, window_rows
from delphi.learning.run import run_learning
from delphi.platform.clock import Clock
from delphi.platform.jobs import JobContext, JobRegistry, JobType
from delphi.platform.metrics import PROBE_YIELD_DEGRADED

log = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class RunLearningJob:
    sessions: sessionmaker[Session]
    clock: Clock
    params: LearningParams
    max_subjects: int
    ope: OpeConfig | None = None  # docs/12 §3, #521: the DELPHI_OPE_* settings

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        with self.sessions.begin() as session:
            done = run_learning(
                session,
                self.clock,
                job_id=ctx.job.id,
                params=self.params,
                max_subjects=self.max_subjects,
                ope=self.ope,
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
            values = gauge_values(rows, today, self.config)
            # Set while the refresh still holds its lock (#388 review): refreshes then publish
            # in the order they write, so an earlier one can't overwrite a later one's gauge. If
            # the commit fails, the job fails, and its retry sets the gauge again.
            publish_gauge(values)
        down = sorted(source for source, value in values.items() if value)
        return {"day": today.isoformat(), "rows": len(rows), "degraded": down}


def publish_gauge(values: Mapping[str, int]) -> None:
    """Set ``PROBE_YIELD_DEGRADED`` to ``values`` in place (#406): each source's series is set,
    and only the sources that are gone are removed, so a scrape never sees the series missing."""
    shown = {
        sample.labels["source_key"]
        for family in PROBE_YIELD_DEGRADED.collect()
        for sample in family.samples
    }
    for source, value in values.items():
        PROBE_YIELD_DEGRADED.labels(source_key=source).set(value)
    for gone in shown - values.keys():
        PROBE_YIELD_DEGRADED.remove(gone)


def restore_probe_yield_gauge(
    sessions: sessionmaker[Session], clock: Clock, config: DriftConfig
) -> bool:
    """At worker start, set the process's gauge from the committed rows (#406), under the
    refresh's lock: the gauge is process-local, and the day's refresh may already have run.
    False when a refresh holds the lock; that refresh sets the gauge itself."""
    today = utc_day(clock.now())
    with sessions.begin() as session:
        if not try_lock(session):
            return False
        publish_gauge(gauge_values(window_rows(session, today, config), today, config))
    log.info("learning.probe_yield_gauge_restored", day=today.isoformat())
    return True


def register_learning_jobs(
    registry: JobRegistry,
    *,
    sessions: sessionmaker[Session],
    clock: Clock,
    params: LearningParams,
    max_subjects: int,
    drift: DriftConfig,
    ope: OpeConfig | None = None,
) -> None:
    registry.register(
        JobType.RUN_LEARNING, RunLearningJob(sessions, clock, params, max_subjects, ope)
    )
    registry.register(JobType.PROBE_YIELD_DAILY, ProbeYieldDailyJob(sessions, clock, drift))
