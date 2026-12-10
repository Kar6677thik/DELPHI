"""``probe_yield_daily`` and ``PROBE_YIELD_DEGRADED`` (docs/12 §5, FR-LRN-05, #356).

The ``PROBE_YIELD_DAILY`` job rebuilds the daily rows of its range from Guardian's COMPLETED
probe runs, aggregated by source and UTC day in SQL. The range is what the endpoint reads: two
``recent_days + baseline_days`` windows up to today, the window ``drift_alerts`` reads for today
and one more before it, so an earlier day's alert has its whole baseline. The job replaces those
rows in one transaction, so a re-run changes nothing, and runs that were deleted (the demo
reset) leave no row behind. Rows older than the range are deleted with them: nothing reads them,
so the table holds at most one row per source and day of the range, and the reads by ``day``
stay small without an index (#406). One refresh runs at a time (``PROBE_YIELD_LOCK_KEY``, tried,
not waited for); its statements are bounded like the other recurring jobs' (#263).

Alerts are not stored: ``drift_alerts`` recomputes them from the rows whenever they are read
(owner decision on #356). A day is the UTC calendar day of a run's ``completed_at``, which the
platform clock stamps (the sim clock in DEMO time mode), and "today" comes from the same clock.
"""

from __future__ import annotations

from collections.abc import Sequence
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
    func,
    insert,
    select,
    text,
)
from sqlalchemy.orm import Session

from delphi.guardian.api import daily_run_yields
from delphi.learning.drift import (
    ALERT,
    DailyYield,
    DriftAlert,
    DriftConfig,
    drift_alerts,
)
from delphi.platform.alerts import Alert
from delphi.platform.locks import PROBE_YIELD_LOCK_KEY

# The refresh's statements are bounded the way the recurring jobs' are (#263). Its read returns
# at most one row per source and day of the range, so these are generous.
STATEMENT_TIMEOUT = "30s"
WORK_MEM = "16MB"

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


def range_start(today: date, config: DriftConfig) -> date:
    """The first day the endpoint reads, and the job rebuilds: the baseline of the window's
    first day, so every alert day in the window has its whole baseline."""
    return window_start(window_start(today, config) - timedelta(days=1), config)


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time(), tzinfo=UTC)


def try_lock(session: Session) -> bool:
    """Take ``PROBE_YIELD_LOCK_KEY`` for the transaction, without waiting."""
    got = session.execute(select(func.pg_try_advisory_xact_lock(PROBE_YIELD_LOCK_KEY)))
    return bool(got.scalar_one())


def refresh(session: Session, today: date, config: DriftConfig) -> list[DailyYield] | None:
    """Rebuild the range's rows from the completed runs, delete the older ones, and return the
    range's. ``None`` when another refresh holds the lock: that one rebuilds the same rows, so
    this one has nothing to add."""
    if not try_lock(session):
        return None
    # After the lock: the timeout bounds the refresh's statements.
    session.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
    session.execute(text(f"SET LOCAL work_mem = '{WORK_MEM}'"))
    first = range_start(today, config)
    found = daily_run_yields(
        session, since=_midnight(first), until=_midnight(today + timedelta(days=1))
    )
    rows = [DailyYield(r.probe_key, r.day, r.n, r.mean_info_yield_bits) for r in found]
    t = probe_yield_daily.c
    # The range's rows and every older one (#406): nothing reads a day before the range.
    session.execute(delete(probe_yield_daily).where(t.day <= today))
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


def window_rows(session: Session, today: date, config: DriftConfig) -> list[DailyYield]:
    """The rows ``drift_alerts`` reads for today."""
    return _rows(session, window_start(today, config), today)


def degraded(session: Session, today: date, config: DriftConfig) -> list[DriftAlert]:
    """The sources whose yield is degraded today, by source key."""
    return drift_alerts(window_rows(session, today, config), config, on=today)


def gauge_values(rows: Sequence[DailyYield], today: date, config: DriftConfig) -> dict[str, int]:
    """``PROBE_YIELD_DEGRADED`` per source with rows in today's window: 1 if the source is
    degraded today, else 0. A source with no rows in the window has no series."""
    first = window_start(today, config)
    window = [r for r in rows if first <= r.day <= today]
    down = {a.source_key for a in drift_alerts(window, config, on=today)}
    return {source: int(source in down) for source in sorted({r.source_key for r in window})}


def probe_yield(session: Session, today: date, config: DriftConfig) -> ProbeYield:
    """The window's rows, and every alert day in it: each calendar day is evaluated, a day with
    no completed runs too, since its 7 days may still hold enough. An earlier day's alert needs
    that day's own baseline, so the rows read go back to ``range_start``."""
    first = window_start(today, config)
    rows = _rows(session, range_start(today, config), today)
    alerts = [
        alert
        for k in range((today - first).days + 1)
        for alert in drift_alerts(rows, config, on=first + timedelta(days=k))
    ]
    alerts.sort(key=lambda a: (a.source_key, a.day))  # as drift_alerts orders them
    return ProbeYield(first, today, [r for r in rows if r.day >= first], alerts)


def degraded_alert(session: Session, today: date, config: DriftConfig) -> Alert | None:
    """The Overview's ``PROBE_YIELD_DEGRADED`` (docs/20 §4): one alert naming the sources."""
    found = degraded(session, today, config)
    if not found:
        return None
    keys = ", ".join(a.source_key for a in found)
    return Alert(ALERT, f"Probe yield fell below its baseline for {keys}.", len(found))
