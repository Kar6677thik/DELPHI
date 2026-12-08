"""The Learning page's data (docs/16 "Learning, evaluation, metrics", docs/18 §2 ``/learning``,
docs/12).

Learning runs (docs/12 §2, #120): an engineer starts ``RUN_LEARNING``; anyone reads a run's
report.

``GET /learning/trace-analytics`` (#122): docs/09 §5's investigator trace analytics over the
last ``days``. docs/12 §6 computes them on page load and caches them for 60 s
(``trace_analytics_cache_s``), here per api process and per window.

One refresh runs at a time per api process, whatever its window, on a thread of its own (apart
from the threads other routes use). A request that finds no fresh view waits for the refresh in
progress in the event loop, holding neither a thread nor a database connection, then takes the
view it cached or runs the next refresh. A request that waits longer than
``trace_analytics_wait_s`` gets 429 ``RATE_LIMITED`` with ``Retry-After``, and each statement of a
refresh is cut off after ``trace_analytics_statement_timeout_ms``. So the analytics can't tie up
the threads or the database that sign-in and cases need. A refresh reads one snapshot (a
read-only REPEATABLE READ transaction), so its figures always agree with each other.

``GET /learning/probe-yield`` (#356): docs/12 §5's daily yields and drift alerts. The OPE table
arrives with its own endpoint.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from delphi.api.idempotency import IdempotencyKey, RawBody, job_key, run_idempotent
from delphi.api.routers import API_PREFIX
from delphi.api.routers.jobs import JobView
from delphi.api.security import Permission, Principal, require
from delphi.learning.api import (
    DriftConfig,
    get_learning_run,
    probe_yield,
    request_learning_run,
    utc_day,
)
from delphi.navigator.api import TraceAnalytics, trace_analytics
from delphi.platform.errors import DelphiError, NotFoundError, ProblemCode
from delphi.platform.jobs import get_job
from delphi.platform.wiring import Platform

router = APIRouter(prefix=API_PREFIX, tags=["learning"])
Engineer = Annotated[Principal, Depends(require(Permission.FDE))]
Viewer = Annotated[Principal, Depends(require(Permission.VIEW))]
DEFAULT_DAYS = 30
MAX_DAYS = 365
DECIMALS = 6  # docs/16 §1: probabilities and rates
LOCK_POLL_S = 0.05  # how often a waiting request tries the refresh lock again
# The refreshes' own thread: one, as only one refresh runs at a time.
_REFRESHER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="trace-analytics")


# ------------------------------------------------------------------------------ learning runs


class LearningRunView(BaseModel):
    id: UUID
    job_id: UUID | None
    parent_kb_version_id: int
    base_kb_version_id: int  # ACTIVE, or the newest pending learning candidate it built on
    candidate_kb_version_id: int | None  # None: the run had nothing new to learn
    report: dict[str, Any]
    created_at: datetime


def _platform(request: Request) -> Platform:
    platform: Platform = request.app.state.platform
    return platform


@router.post("/learning/runs", status_code=202, response_model=JobView)
def start_learning_run(
    engineer: Engineer, raw: RawBody, key: IdempotencyKey, request: Request
) -> JSONResponse:
    """Queue `RUN_LEARNING` (202 with the job): a CANDIDATE KB version and its diff report from
    the labelled sessions and cases not yet learned from (docs/12 §2). 409
    `JOB_ALREADY_RUNNING` while one is queued or running."""
    platform = _platform(request)

    def start(session: Session) -> tuple[int, Any]:
        queued = request_learning_run(
            session,
            platform.clock,
            idempotency_key=job_key("RUN_LEARNING", engineer.user_id, key),
            created_by=engineer.user_id,
        )
        record = get_job(session, queued.job_id)
        assert record is not None
        return 202, JobView.of(record)

    return run_idempotent(request, raw, engineer, key, start)


@router.get("/learning/runs/{run_id}")
def read_learning_run(run_id: UUID, request: Request, _viewer: Viewer) -> LearningRunView:
    """A run with its diff report: rows changed (old and new mean, KL, observations), the
    held-out log loss under the parent and the candidate, and the selection-bias note."""
    with _platform(request).sessions() as session:
        run = get_learning_run(session, run_id)
    if run is None:
        raise NotFoundError("No learning run with this id.")
    return LearningRunView(
        id=run.id,
        job_id=run.job_id,
        parent_kb_version_id=run.parent_kb_version_id,
        base_kb_version_id=run.base_kb_version_id,
        candidate_kb_version_id=run.candidate_kb_version_id,
        report=run.report,
        created_at=run.created_at,
    )


# ------------------------------------------------------------------------ trace analytics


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


@dataclass(slots=True)
class _Analytics:
    """This api process's views by window, and the lock one refresh at a time holds."""

    refreshing: threading.Lock = field(default_factory=threading.Lock)
    cache: dict[int, _Cached] = field(default_factory=dict)


_STATE_LOCK = threading.Lock()  # guards creating the per-app state


def _analytics(request: Request) -> _Analytics:
    with _STATE_LOCK:
        state: _Analytics | None = getattr(request.app.state, "trace_analytics", None)
        if state is None:
            state = _Analytics()
            request.app.state.trace_analytics = state
        return state


def _fresh(state: _Analytics, days: int, now: datetime) -> TraceAnalyticsView | None:
    hit = state.cache.get(days)
    return hit.view if hit is not None and now < hit.expires_at else None


async def _wait_to_refresh(lock: threading.Lock, wait_s: float) -> None:
    """Take the refresh lock, waiting in the event loop: no worker thread, no connection."""
    deadline = time.monotonic() + wait_s
    while not lock.acquire(blocking=False):
        if time.monotonic() >= deadline:
            raise DelphiError(
                "The trace analytics are being computed. Try again shortly.",
                code=ProblemCode.RATE_LIMITED,
                headers={"Retry-After": str(math.ceil(wait_s))},
            )
        await asyncio.sleep(LOCK_POLL_S)


def _refresh(platform: Platform, state: _Analytics, days: int) -> TraceAnalyticsView:
    """Under the refresh lock, in its thread: the view of the refresh it waited on, or a new
    one."""
    now = platform.clock.now()
    cached = _fresh(state, days, now)
    if cached is not None:
        return cached
    settings = platform.settings
    since = now - timedelta(days=days)
    with platform.sessions() as session:
        # One snapshot for every query of the refresh: under READ COMMITTED a trace event that
        # commits between the stall queries could give a count and a list that disagree, and
        # the cache would keep them for 60 s. The first statement, as ``replay_snapshot`` does.
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        analytics = trace_analytics(
            session,
            since=since,
            until=now,
            stall_minutes=settings.trace_stall_minutes,
            heatmap_positions=settings.trace_heatmap_positions,
            stall_list_limit=settings.trace_stall_list_limit,
            statement_timeout_ms=settings.trace_analytics_statement_timeout_ms,
        )
    view = _view(analytics, days=days, since=since, as_of=now)
    expires_at = now + timedelta(seconds=settings.trace_analytics_cache_s)
    state.cache[days] = _Cached(expires_at, view)
    return view


class _Ticket:
    """Who releases the refresh lock a request took: its refresh, if that starts, or else the
    request. Each side tries to take the ticket, and only the one that gets it releases."""

    __slots__ = ("_guard", "_taken")

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._taken = False

    def take(self) -> bool:
        with self._guard:
            if self._taken:
                return False
            self._taken = True
            return True


class _Abandoned(Exception):
    """A refresh whose request gave up before it started. Nobody waits for its result."""


def _refresh_holding(
    ticket: _Ticket, platform: Platform, state: _Analytics, days: int
) -> TraceAnalyticsView:
    """The refresh's thread. It releases the lock when the refresh ends, even if the client
    has gone away. If the request has already given the lock up, it does nothing at all."""
    if not ticket.take():
        raise _Abandoned
    try:
        return _refresh(platform, state, days)
    finally:
        state.refreshing.release()


async def _run_refresh(platform: Platform, state: _Analytics, days: int) -> TraceAnalyticsView:
    """Hand the refresh, holding the lock, to its thread. The lock is released exactly once: by
    the refresh, or here if the refresh hasn't started when the request fails or is cancelled.
    That covers a refresh queued but whose thread couldn't start: if it runs later, it finds
    the ticket taken, so it can't release a lock a newer refresh holds."""
    ticket = _Ticket()
    try:
        return await asyncio.wrap_future(
            _REFRESHER.submit(_refresh_holding, ticket, platform, state, days)
        )
    except BaseException:
        if ticket.take():  # the refresh never started, and now never will
            state.refreshing.release()
        raise


@router.get("/learning/trace-analytics")
async def read_trace_analytics(
    request: Request,
    _viewer: Viewer,
    days: Annotated[int, Query(ge=1, le=MAX_DAYS)] = DEFAULT_DAYS,
) -> TraceAnalyticsView:
    platform: Platform = request.app.state.platform
    state = _analytics(request)
    cached = _fresh(state, days, platform.clock.now())
    if cached is not None:
        return cached
    await _wait_to_refresh(state.refreshing, platform.settings.trace_analytics_wait_s)
    return await _run_refresh(platform, state, days)


# ------------------------------------------------------------------------- probe yield


class DailyYieldView(BaseModel):
    source_key: str
    day: date
    n: int = Field(description="Guardian's COMPLETED probe runs of this source that UTC day")
    mean_info_yield_bits: float


class YieldAlertView(BaseModel):
    alert: str
    source_key: str
    day: date
    recent_mean: float = Field(
        description="observation-weighted mean over the recent days (7) ending on day"
    )
    baseline_mean: float = Field(
        description="observation-weighted mean over the baseline days (28) before those"
    )
    recent_count: int


class ProbeYieldView(BaseModel):
    as_of: datetime
    first_day: date
    today: date = Field(description="the UTC day of the platform clock (the sim clock in DEMO)")
    days: list[DailyYieldView]
    alerts: list[YieldAlertView]


@router.get("/learning/probe-yield")
def read_probe_yield(request: Request, _viewer: Viewer) -> ProbeYieldView:
    """docs/12 §5's daily yields and ``PROBE_YIELD_DEGRADED`` alerts, over the window the drift
    detector reads for today: ``recent_days + baseline_days`` UTC days, oldest first. The rows
    are as the last ``PROBE_YIELD_DAILY`` job wrote them; the alerts are computed from them on
    each request, one per source and day it was degraded."""
    platform = _platform(request)
    now = platform.clock.now()
    with platform.sessions() as session:
        found = probe_yield(session, utc_day(now), DriftConfig.of(platform.settings))
    return ProbeYieldView(
        as_of=now,
        first_day=found.first_day,
        today=found.today,
        days=[
            DailyYieldView(
                source_key=r.source_key,
                day=r.day,
                n=r.n,
                mean_info_yield_bits=r.mean_info_yield_bits,
            )
            for r in found.days
        ],
        alerts=[
            YieldAlertView(
                alert=a.alert,
                source_key=a.source_key,
                day=a.day,
                recent_mean=a.recent_mean,
                baseline_mean=a.baseline_mean,
                recent_count=a.recent_count,
            )
            for a in found.alerts
        ],
    )
