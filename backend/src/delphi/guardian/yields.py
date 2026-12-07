"""Guardian's completed probe runs, as the probe-yield drift detector reads them (docs/12 §5,
#356): each run's source, when it completed and its ``info_yield_bits``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from delphi.guardian.store import ProbeRunStatus
from delphi.guardian.tables import probe_runs


@dataclass(frozen=True, slots=True)
class CompletedRun:
    probe_key: str
    completed_at: datetime  # stamped by the platform clock (the sim clock in DEMO mode)
    info_yield_bits: float


def completed_runs(session: Session, *, since: datetime, until: datetime) -> list[CompletedRun]:
    """The COMPLETED runs whose ``completed_at`` is in [since, until), oldest first."""
    pr = probe_runs.c
    rows = session.execute(
        select(pr.probe_key, pr.completed_at, pr.info_yield_bits)
        .where(
            pr.status == ProbeRunStatus.COMPLETED.value,
            pr.completed_at >= since,
            pr.completed_at < until,
            pr.info_yield_bits.is_not(None),
        )
        .order_by(pr.completed_at, pr.id)
    )
    return [CompletedRun(r.probe_key, r.completed_at, r.info_yield_bits) for r in rows]
