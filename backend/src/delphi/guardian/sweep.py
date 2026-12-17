"""``SESSION_TIMEOUT_SWEEP``: end the sessions nobody drives any more (docs/04 §5.4, docs/08 §2,
#513).

A session's timeouts are enforced by the task that drives it. If that task is gone (its process
died for good, or a demo reset dropped its sessions and then failed, docs/14 §10), the session
stays open and its payment waits for ever; ``resume_all`` helps only when the same kind of process
starts again. This job runs every 30 seconds in the worker, for both runners' sessions, and ends
those past their maximum duration with ``GuardianService.expire``.

**Which sessions.** Nothing records whether a session has a live owner, so the job goes by time: a
live runner acts within moments of a timeout, so a session more than ``grace``
(``DELPHI_SESSION_SWEEP_GRACE_S``) past its KB version's ``session_max_duration_s``, with no probe
run that a customer may still answer, has none.

**Bounded** (the 2026-11-22 incident): one short transaction per session, oldest first, at most
``max_per_run`` a run, each statement under ``statement_timeout``. The sessions are found on the
partial index ``guardian_sessions_open_started_idx`` (migration 0031). Two sweeps at once are
harmless: each session is taken under its row lock, skipping one that is locked.
"""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import DateTime, and_, cast, exists, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from delphi.guardian.service import DONE, GuardianService
from delphi.guardian.store import ProbeRunStatus, SessionStatus
from delphi.guardian.tables import guardian_sessions, probe_runs
from delphi.platform.clock import Clock
from delphi.platform.jobs import JobContext, JobRegistry, JobType
from delphi.platform.logging import get_logger
from delphi.sensing.api import PriorInputs
from delphi.sim import api as bank

log = get_logger(__name__)

OPEN = tuple(s.value for s in SessionStatus if s not in DONE)


class _NoPrior:
    """The sweep ends sessions; it never starts one, so it needs no sensing inference."""

    def prior_inputs(self, payment: bank.PaymentView) -> PriorInputs:
        raise RuntimeError("the session sweep builds no prior")


@dataclass(frozen=True, slots=True)
class SweepConfig:
    grace: timedelta
    max_per_run: int
    statement_timeout_ms: int


def overdue_sessions(
    session: Session, service: GuardianService, now: datetime, *, grace: timedelta, limit: int
) -> list[UUID]:
    """Open sessions that may have been abandoned, oldest first. ``expire`` decides under the row
    lock: a COOLING_OFF window, which doesn't count towards the age, is only known there."""
    gs, pr = guardian_sessions.c, probe_runs.c
    versions = (
        session.execute(select(gs.kb_version_id).where(gs.status.in_(OPEN)).distinct())
        .scalars()
        .all()
    )
    if not versions:
        return []
    too_old = or_(
        *(
            and_(gs.kb_version_id == v, gs.started_at < now - service.max_duration(v) - grace)
            for v in versions
        )
    )
    still_answerable = exists().where(
        pr.session_id == gs.id,
        pr.status == ProbeRunStatus.AWAITING_CUSTOMER.value,
        cast(pr.raw_response["deadline_at"].astext, DateTime(timezone=True)) > now - grace,
    )
    return list(
        session.execute(
            select(gs.id)
            .where(gs.status.in_(OPEN), too_old, ~still_answerable)
            .order_by(gs.started_at, gs.id)
            .limit(limit)
        ).scalars()
    )


@dataclass(frozen=True, slots=True)
class SessionTimeoutSweepJob:
    service: GuardianService
    sessions: sessionmaker[Session]
    clock: Clock
    config: SweepConfig

    def __call__(self, _ctx: JobContext) -> Mapping[str, Any]:
        config = self.config
        with self.sessions.begin() as session:
            session.execute(
                select(func.set_config("statement_timeout", str(config.statement_timeout_ms), True))
            )
            found = overdue_sessions(
                session,
                self.service,
                self.clock.now(),
                grace=config.grace,
                limit=config.max_per_run,
            )
        ended = 0
        for session_id in found:
            record = self.service.expire(
                session_id,
                grace=config.grace,
                statement_timeout_ms=config.statement_timeout_ms,
            )
            ended += record is not None
        return {"found": len(found), "ended": ended}


def register_guardian_jobs(
    registry: JobRegistry, *, sessions: sessionmaker[Session], clock: Clock, config: SweepConfig
) -> None:
    """Needs no simulator: the api's sessions are swept wherever a worker runs. The service here
    only ends sessions, so it has no prior, no passive probes (its executor never starts a
    thread) and no OTP key (it issues nothing)."""
    service = GuardianService(
        sessions, clock, _NoPrior(), {}, ThreadPoolExecutor(max_workers=1), otp_key=b""
    )
    registry.register(
        JobType.SESSION_TIMEOUT_SWEEP, SessionTimeoutSweepJob(service, sessions, clock, config)
    )
