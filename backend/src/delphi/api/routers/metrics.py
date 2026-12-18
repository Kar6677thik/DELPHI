"""The live KPIs and the Overview's alerts (docs/16 "Metrics", docs/22 §7, docs/20 §4, #126).

``GET /metrics/summary`` computes docs/22 §7's figures over the live demo data in the last
``hours`` (24 by default): what the bank knows, never ground truth. The open queue, the alerts
and the last chase's golden-hour ratio are as of now.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from delphi.api.routers import API_PREFIX
from delphi.api.security import Permission, Principal, require
from delphi.chase.api import last_golden_hour
from delphi.guardian.api import guardian_kpis
from delphi.learning.api import DriftConfig, degraded_alert, utc_day
from delphi.navigator.api import case_kpis
from delphi.platform.alerts import (
    SSE_OUTBOX_LAG,
    Alert,
    active_alerts,
    backup_alert,
    outbox_lag_alert,
)
from delphi.platform.events import EventHub
from delphi.platform.wiring import Platform

router = APIRouter(prefix=API_PREFIX, tags=["metrics"])
DEFAULT_HOURS = 24
MAX_HOURS = 24 * 30


class GuardianSummary(BaseModel):
    decided: int
    decisions: dict[str, int]
    median_session_seconds: float | None
    active_probes_per_session: float | None
    info_yield_bits: dict[str, float]
    held: int
    label_coverage_held: float | None
    dd_pack_completeness: float | None


class CaseSummary(BaseModel):
    open_cases: int
    open_by_protocol: dict[str, int]
    sla_breaches: int
    disposed: int
    median_hold_resolution_minutes: float | None


class AlertView(BaseModel):
    code: str
    message: str
    count: int


class MetricsSummary(BaseModel):
    window_hours: int
    as_of: str
    guardian: GuardianSummary
    cases: CaseSummary
    # docs/22 §7: the golden-hour ratio of the chase started last, whatever the window; null
    # when there is no chase. While its golden hour is running, the ratio is the one so far.
    golden_hour_ratio: float | None
    golden_hour_running: bool
    alerts: list[AlertView]
    # docs/20 §4 alerts this process cannot measure, so a quiet banner is not read as "all
    # clear". Empty in a served api; the outbox lag needs its event hub (#528).
    alerts_not_tracked: list[str]


@router.get("/metrics/summary")
def read_summary(
    request: Request,
    _principal: Annotated[Principal, Depends(require(Permission.VIEW))],
    hours: Annotated[int, Query(ge=1, le=MAX_HOURS)] = DEFAULT_HOURS,
) -> MetricsSummary:
    platform: Platform = request.app.state.platform
    settings = platform.settings
    hub: EventHub | None = request.app.state.event_hub
    now = platform.clock.now()
    since = now - timedelta(hours=hours)
    not_tracked: list[str] = []
    with platform.sessions() as session:
        g = guardian_kpis(session, since=since, until=now)
        c = case_kpis(session, now=now, since=since, until=now)
        golden_hour = last_golden_hour(session, now)
        alerts = active_alerts(session, now=now)
        extra: list[Alert | None] = [
            degraded_alert(session, utc_day(now), DriftConfig.of(settings)),
            backup_alert(session, now=now, max_age=settings.alert_backup_max_age),
        ]
        if hub is None:
            not_tracked.append(SSE_OUTBOX_LAG)
        elif hub.position is not None:  # None: the listener has not read the outbox yet
            extra.append(
                outbox_lag_alert(
                    session, now=now, delivered_id=hub.position, max_lag=settings.alert_outbox_lag
                )
            )
    alerts.extend(a for a in extra if a is not None)
    return MetricsSummary(
        window_hours=hours,
        as_of=now.isoformat(),
        guardian=GuardianSummary(
            decided=g.decided,
            decisions=dict(g.decisions),
            median_session_seconds=g.median_session_seconds,
            active_probes_per_session=g.active_probes_per_session,
            info_yield_bits=dict(g.info_yield_bits),
            held=g.held,
            label_coverage_held=g.label_coverage_held,
            dd_pack_completeness=g.dd_pack_completeness,
        ),
        cases=CaseSummary(
            open_cases=c.open_cases,
            open_by_protocol=dict(c.open_by_protocol),
            sla_breaches=c.sla_breaches,
            disposed=c.disposed,
            median_hold_resolution_minutes=c.median_hold_resolution_minutes,
        ),
        golden_hour_ratio=golden_hour.recovery_ratio if golden_hour else None,
        golden_hour_running=golden_hour.running if golden_hour else False,
        alerts=[AlertView(code=a.code, message=a.message, count=a.count) for a in alerts],
        alerts_not_tracked=not_tracked,
    )
