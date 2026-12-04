"""The Learning page's data (docs/18 §2 ``/learning``, docs/12).

``GET /learning/trace-analytics`` (#122): docs/09 §5's investigator trace analytics over the
last ``days``. docs/12 §6 computes them on page load and caches them for 60 s
(``trace_analytics_cache_s``), here per api process and per window. The learning runs (#120),
the OPE table and the probe-yield chart arrive with their own endpoints.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from delphi.api.routers import API_PREFIX
from delphi.api.security import Permission, Principal, require
from delphi.navigator.api import TraceAnalytics, trace_analytics
from delphi.platform.wiring import Platform

router = APIRouter(prefix=API_PREFIX, tags=["learning"])
DEFAULT_DAYS = 30
MAX_DAYS = 365
DECIMALS = 6  # docs/16 §1: probabilities and rates


def _round(x: float | None) -> float | None:
    return None if x is None else round(x, DECIMALS)


class AgreementView(BaseModel):
    requests: int
    top_ranked: int
    rate: float | None


class HeatmapCellView(BaseModel):
    source_key: str
    position: int
    requests: int


class StalledCaseView(BaseModel):
    case_id: UUID
    longest_gap_minutes: float


class StallsView(BaseModel):
    stall_minutes: float
    cases: int
    stalled: int
    share: float | None
    longest: list[StalledCaseView]


class DispositionTimeView(BaseModel):
    case_type: str
    disposed: int
    median_minutes: float


class UncertaintyView(BaseModel):
    records: int
    entropy_reduced_bits: float
    evidence_minutes: float
    bits_per_minute: float | None


class TraceAnalyticsView(BaseModel):
    window_days: int
    since: datetime
    as_of: datetime
    agreement: AgreementView
    # Positions 1…heatmap_positions; the last one pools every later request.
    heatmap_positions: int
    order_heatmap: list[HeatmapCellView]
    stalls: StallsView
    time_to_disposition: list[DispositionTimeView]
    uncertainty: UncertaintyView


def _view(a: TraceAnalytics, *, days: int, since: datetime, as_of: datetime) -> TraceAnalyticsView:
    u = a.uncertainty
    return TraceAnalyticsView(
        window_days=days,
        since=since,
        as_of=as_of,
        agreement=AgreementView(
            requests=a.agreement.requests,
            top_ranked=a.agreement.top_ranked,
            rate=_round(a.agreement.rate),
        ),
        heatmap_positions=a.heatmap_positions,
        order_heatmap=[
            HeatmapCellView(source_key=c.source_key, position=c.position, requests=c.requests)
            for c in a.order_heatmap
        ],
        stalls=StallsView(
            stall_minutes=a.stall_minutes,
            cases=a.stalls.cases,
            stalled=a.stalls.stalled,
            share=_round(a.stalls.share),
            longest=[
                StalledCaseView(
                    case_id=s.case_id, longest_gap_minutes=round(s.longest_gap_minutes, DECIMALS)
                )
                for s in a.stalls.longest
            ],
        ),
        time_to_disposition=[
            DispositionTimeView(
                case_type=d.case_type,
                disposed=d.disposed,
                median_minutes=round(d.median_minutes, DECIMALS),
            )
            for d in a.time_to_disposition
        ],
        uncertainty=UncertaintyView(
            records=u.records,
            entropy_reduced_bits=round(u.entropy_reduced_bits, DECIMALS),
            evidence_minutes=round(u.evidence_minutes, DECIMALS),
            bits_per_minute=_round(u.bits_per_minute),
        ),
    )


@dataclass(frozen=True, slots=True)
class _Cached:
    expires_at: datetime
    view: TraceAnalyticsView


def _cache(request: Request) -> dict[int, _Cached]:
    cache: dict[int, _Cached] | None = getattr(request.app.state, "trace_analytics_cache", None)
    if cache is None:
        cache = {}
        request.app.state.trace_analytics_cache = cache
    return cache


@router.get("/learning/trace-analytics")
def read_trace_analytics(
    request: Request,
    _principal: Annotated[Principal, Depends(require(Permission.VIEW))],
    days: Annotated[int, Query(ge=1, le=MAX_DAYS)] = DEFAULT_DAYS,
) -> TraceAnalyticsView:
    platform: Platform = request.app.state.platform
    settings = platform.settings
    now = platform.clock.now()
    cache = _cache(request)
    hit = cache.get(days)
    if hit is not None and now < hit.expires_at:
        return hit.view
    since = now - timedelta(days=days)
    with platform.sessions() as session:
        analytics = trace_analytics(
            session,
            since=since,
            until=now,
            stall_minutes=settings.trace_stall_minutes,
            heatmap_positions=settings.trace_heatmap_positions,
            stall_list_limit=settings.trace_stall_list_limit,
        )
    view = _view(analytics, days=days, since=since, as_of=now)
    cache[days] = _Cached(now + timedelta(seconds=settings.trace_analytics_cache_s), view)
    return view
