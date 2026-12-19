"""The chase module's jobs (docs/04 §5.4): ``CHASE_RETRACE``."""

from __future__ import annotations

from collections.abc import Callable, Collection
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from delphi.chase.operations import CandidateSource
from delphi.chase.tickets import ChaseRetraceJob, simulated_ack_delay
from delphi.platform.clock import Clock
from delphi.platform.jobs import JobRegistry, JobType


def register_chase_jobs(
    registry: JobRegistry,
    *,
    sessions: sessionmaker[Session],
    clock: Clock,
    tickets_per_run: int,
    retrace_batch: int,
    retrace_max_per_run: int,
    candidates: CandidateSource,
    on_changed: Callable[[Collection[UUID]], None],
) -> None:
    # The latencies run in real time until the DEMO time mode is wired, as the Guardian's do.
    registry.register(
        JobType.CHASE_RETRACE,
        ChaseRetraceJob(
            sessions,
            clock,
            simulated_ack_delay,
            tickets_per_run=tickets_per_run,
            retrace_batch=retrace_batch,
            retrace_max_per_run=retrace_max_per_run,
            # The api's own source (#112): a re-trace keeps the candidates scored.
            candidates=candidates,
            on_changed=on_changed,
        ),
    )
