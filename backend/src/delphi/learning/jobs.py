"""``RUN_LEARNING`` (docs/12 §2, #120): the job around ``delphi.learning.run``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from delphi.learning.dirichlet import LearningParams
from delphi.learning.run import run_learning
from delphi.platform.clock import Clock
from delphi.platform.jobs import JobContext, JobRegistry, JobType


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


def register_learning_jobs(
    registry: JobRegistry,
    *,
    sessions: sessionmaker[Session],
    clock: Clock,
    params: LearningParams,
    max_subjects: int,
) -> None:
    registry.register(JobType.RUN_LEARNING, RunLearningJob(sessions, clock, params, max_subjects))
