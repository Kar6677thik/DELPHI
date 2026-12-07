"""``probe_yield_daily`` and ``PROBE_YIELD_DEGRADED`` (docs/12 §5, FR-LRN-05, #356).

The ``PROBE_YIELD_DAILY`` job rebuilds the daily rows of its window from Guardian's COMPLETED
probe runs, with ``drift.daily_yields``. The window is the ``recent_days + baseline_days`` UTC
days up to today, which is all ``drift_alerts`` reads for today. The job replaces those rows in
one transaction, so a re-run changes nothing, and runs that were deleted (the demo reset) leave
no row behind. Older rows stay as the last run left them.

Alerts are not stored: ``drift_alerts`` recomputes them from the rows whenever they are read
(owner decision on #356). A day is the UTC calendar day of a run's ``completed_at``, which the
platform clock stamps (the sim clock in DEMO time mode), and "today" comes from the same clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import (
    Column,
    Date,
    Float,
    Integer,
    MetaData,
    Table,
    Text,
    delete,
    insert,
    select,
    text,
)
from sqlalchemy.orm import Session

from delphi.guardian.api import completed_runs
from delphi.learning.drift import (
    ALERT,
    DailyYield,
    DriftAlert,
    DriftConfig,
    Observation,
    daily_yields,
    drift_alerts,
)
from delphi.platform.alerts import Alert

_meta = MetaData(schema="delphi")
probe_yield_daily = Table(
    "probe_yield_daily",
    _meta,
    Column("source_key", Text, primary_key=True),
    Column("day", Date, primary_key=True),
    Column("n", Integer, nullable=False),
    Column("mean_info_yield_bits", Float, nullable=False),
)


@dataclass(frozen=True, slots=True)
class ProbeYield:
    """What ``GET /learning/probe-yield`` shows: the window's rows and its alert days."""

    first_day: date
    today: date
    days: list[DailyYield]
    alerts: list[DriftAlert]


def utc_day(at: datetime) -> date:
    return at.astimezone(UTC).date()


def window_start(today: date, config: DriftConfig) -> date:
    """The first day ``drift_alerts`` reads for ``today``: its baseline's first day."""
    return today - timedelta(days=config.recent_days + config.baseline_days - 1)


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time(), tzinfo=UTC)


def refresh(session: Session, today: date, config: DriftConfig) -> list[DailyYield]:
    """Rebuild the window's rows from the completed runs; returns them."""
    first = window_start(today, config)
    # One refresh at a time: two would both delete, then both insert the same keys. Reads go on.
    session.execute(text("LOCK TABLE delphi.probe_yield_daily IN SHARE ROW EXCLUSIVE MODE"))
    runs = completed_runs(session, since=_midnight(first), until=_midnight(today + timedelta(1)))
    rows = daily_yields(
        Observation(r.probe_key, utc_day(r.completed_at), r.info_yield_bits) for r in runs
    )
    t = probe_yield_daily.c
    session.execute(delete(probe_yield_daily).where(t.day >= first, t.day <= today))
    if rows:
        session.execute(
            insert(probe_yield_daily),
            [
                {
                    "source_key": r.source_key,
                    "day": r.day,
                    "n": r.n,
                    "mean_info_yield_bits": r.mean_info_yield_bits,
                }
                for r in rows
            ],
        )
    return rows


def _rows(session: Session, first: date, last: date) -> list[DailyYield]:
    t = probe_yield_daily.c
    found = session.execute(
        select(t.source_key, t.day, t.n, t.mean_info_yield_bits)
        .where(t.day >= first, t.day <= last)
        .order_by(t.source_key, t.day)
    )
    return [DailyYield(r.source_key, r.day, r.n, r.mean_info_yield_bits) for r in found]


def degraded(session: Session, today: date, config: DriftConfig) -> list[DriftAlert]:
    """The sources whose yield is degraded today, by source key."""
    return drift_alerts(_rows(session, window_start(today, config), today), config, on=today)


def probe_yield(session: Session, today: date, config: DriftConfig) -> ProbeYield:
    """The window's rows, and every alert day in it. An earlier day's alert needs that day's
    own baseline, so the rows read go back one more window."""
    first = window_start(today, config)
    rows = _rows(session, window_start(first - timedelta(1), config), today)
    alerts = [a for a in drift_alerts(rows, config) if a.day >= first]
    return ProbeYield(first, today, [r for r in rows if r.day >= first], alerts)


def degraded_alert(session: Session, today: date, config: DriftConfig) -> Alert | None:
    """The Overview's ``PROBE_YIELD_DEGRADED`` (docs/20 §4): one alert naming the sources."""
    found = degraded(session, today, config)
    if not found:
        return None
    keys = ", ".join(a.source_key for a in found)
    return Alert(ALERT, f"Probe yield fell below its baseline for {keys}.", len(found))
