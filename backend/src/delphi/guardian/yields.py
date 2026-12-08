"""Guardian's completed probe runs, as the probe-yield drift detector reads them (docs/12 §5,
#356): per source and UTC day, how many runs completed and their mean ``info_yield_bits``.

The aggregate is computed in SQL, so the read returns at most one row per source and day of the
range, however many runs a backlog holds."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import Date, cast, func, select
from sqlalchemy.orm import Session

from delphi.guardian.store import ProbeRunStatus
from delphi.guardian.tables import probe_runs


@dataclass(frozen=True, slots=True)
class DailyRunYield:
    probe_key: str
    day: date  # the UTC date of ``completed_at``, which the platform clock stamps (ADR-0014)
    n: int
    mean_info_yield_bits: float


def daily_run_yields(session: Session, *, since: datetime, until: datetime) -> list[DailyRunYield]:
    """The COMPLETED runs with a yield whose ``completed_at`` is in [since, until), grouped by
    source and UTC day, ordered by both."""
    pr = probe_runs.c
    day = cast(func.timezone("UTC", pr.completed_at), Date).label("day")
    rows = session.execute(
        select(pr.probe_key, day, func.count().label("n"), func.avg(pr.info_yield_bits))
        .where(
            pr.status == ProbeRunStatus.COMPLETED.value,
            pr.completed_at >= since,
            pr.completed_at < until,
            pr.info_yield_bits.is_not(None),
        )
        .group_by(pr.probe_key, day)
        .order_by(pr.probe_key, day)
    )
    return [DailyRunYield(key, d, int(n), float(mean)) for key, d, n, mean in rows]
