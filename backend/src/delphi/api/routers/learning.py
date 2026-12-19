"""The Learning page's data (docs/16 "Learning, evaluation, metrics", docs/18 §2 ``/learning``,
docs/12).

Learning runs (docs/12 §2, #120): an engineer starts ``RUN_LEARNING``; anyone lists the runs
(#520) and reads a run's report.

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
read-only REPEATABLE READ transaction), so its figures always agree with each other. A waiting
request takes the view another refresh cached for its window as soon as there is one (#358).

A refresh that fails (a statement cut off, the database away) serves the window's last view,
with its own ``as_of``, and keeps it for another ``trace_analytics_cache_s``: the next attempt
waits that long. With no view yet, the error is the reply. A window is any of 1 to 365 days, so
a viewer cycling them refreshes on each request; one refresh at a time per process, each of its
statements cut off, bounds what that costs the database (#358).

``GET /learning/probe-yield`` (#356): docs/12 §5's daily yields and drift alerts. The OPE table
arrives with its own endpoint.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from delphi.api.idempotency import IdempotencyKey, RawBody, job_key, run_idempotent
from delphi.api.parsing import (
    CURSOR_ERRORS,
    decode_keyset,
    invalid_cursor,
    keyset_id,
    keyset_time,
)
from delphi.api.routers import API_PREFIX
from delphi.api.routers.jobs import JobView
from delphi.api.security import Permission, Principal, require
from delphi.kb.store import KbStatus
from delphi.learning.api import (
    DriftConfig,
    LearningRunSummary,
    get_learning_run,
    latest_ope,
    list_learning_runs,
    probe_yield,
    request_learning_run,
    utc_day,
)
from delphi.navigator.api import TraceAnalytics, trace_analytics
from delphi.platform.errors import DelphiError, NotFoundError, ProblemCode
from delphi.platform.jobs import get_job
from delphi.platform.logging import get_logger
from delphi.platform.wiring import Platform

router = APIRouter(prefix=API_PREFIX, tags=["learning"])
log = get_logger(__name__)
Engineer = Annotated[Principal, Depends(require(Permission.FDE))]
Viewer = Annotated[Principal, Depends(require(Permission.VIEW))]
DEFAULT_LIMIT = 50
MAX_LIMIT = 200  # docs/16 §1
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


class HeldOutLogLossView(BaseModel):
    """docs/12 §2, in nats, lower is better; null when no held-out subject could be scored."""

    parent: float | None
    candidate: float | None


class LearningRunSummaryView(BaseModel):
    """One run in the list. `GET /learning/runs/{id}` adds its report, with every changed row."""

    id: UUID
    job_id: UUID | None
    parent_kb_version_id: int
    base_kb_version_id: int
    candidate_kb_version_id: int | None
    candidate_status: KbStatus | None = Field(
        description="the candidate's status now; null when the run had nothing new to learn"
    )
    subjects: int
    observations: int
    held_out: int
    rows_changed: int
    held_out_log_loss: HeldOutLogLossView
    created_at: datetime

    @staticmethod
    def of(run: LearningRunSummary) -> LearningRunSummaryView:
        return LearningRunSummaryView(
            id=run.id,
            job_id=run.job_id,
            parent_kb_version_id=run.parent_kb_version_id,
            base_kb_version_id=run.base_kb_version_id,
            candidate_kb_version_id=run.candidate_kb_version_id,
            candidate_status=run.candidate_status,
            subjects=run.subjects,
            observations=run.observations,
            held_out=run.held_out,
            rows_changed=run.rows_changed,
            held_out_log_loss=HeldOutLogLossView(
                parent=run.parent_log_loss, candidate=run.candidate_log_loss
            ),
            created_at=run.created_at,
        )


class LearningRunPage(BaseModel):
    items: list[LearningRunSummaryView]
    next_cursor: str | None


def _encode_cursor(last: LearningRunSummary) -> str:
    raw = json.dumps({"at": last.created_at.isoformat(), "id": str(last.id)})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = decode_keyset(cursor)
        return keyset_time(raw["at"]), keyset_id(raw)
    except CURSOR_ERRORS:
        raise invalid_cursor() from None


@router.get("/learning/runs")
def read_learning_runs(
    request: Request,
    _viewer: Viewer,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[str | None, Query()] = None,
) -> LearningRunPage:
    """The learning runs, newest first, without their reports' rows (docs/16, #520)."""
    after = _decode_cursor(cursor) if cursor else None
    with _platform(request).sessions() as session:
        found = list_learning_runs(session, limit=limit + 1, after=after)
    page, more = found[:limit], len(found) > limit
    return LearningRunPage(
        items=[LearningRunSummaryView.of(r) for r in page],
        next_cursor=_encode_cursor(page[-1]) if more and page else None,
    )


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
    """``x`` to ``DECIMALS``; null when it is not a finite number (a source whose
    ``expected_minutes`` is near zero gives inf, which JSON can't carry, #358)."""
    return None if x is None or not math.isfinite(x) else round(x, DECIMALS)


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


async def _wait_to_refresh(
    lock: threading.Lock, wait_s: float, cached: Callable[[], TraceAnalyticsView | None]
) -> TraceAnalyticsView | None:
    """Take the refresh lock, waiting in the event loop: no worker thread, no connection. None
    once it holds the lock; or, without it, the view another refresh cached meanwhile (#358)."""
    deadline = time.monotonic() + wait_s
    while not lock.acquire(blocking=False):
        view = cached()
        if view is not None:
            return view
        if time.monotonic() >= deadline:
            raise DelphiError(
                "The trace analytics are being computed. Try again shortly.",
                code=ProblemCode.RATE_LIMITED,
                headers={"Retry-After": str(math.ceil(wait_s))},
            )
        await asyncio.sleep(LOCK_POLL_S)
    return None


def _refresh(platform: Platform, state: _Analytics, days: int) -> TraceAnalyticsView:
    """Under the refresh lock, in its thread: the view of the refresh it waited on, or a new
    one."""
    now = platform.clock.now()
    cached = _fresh(state, days, now)
    if cached is not None:
        return cached
    settings = platform.settings
    since = now - timedelta(days=days)
    try:
        view = _compute(platform, days, since=since, now=now)
    except Exception:
        stale = state.cache.get(days)
        if stale is None:
            raise
        # The last view, kept for another period counted from the failure, not from the start
        # of the refresh, so a slow failure still gets its full pause (#358, #440 review). The
        # view keeps its own as_of.
        log.warning("learning.trace_analytics_stale", days=days, as_of=stale.view.as_of)
        state.cache[days] = _Cached(
            platform.clock.now() + timedelta(seconds=settings.trace_analytics_cache_s),
            stale.view,
        )
        return stale.view
    expires_at = now + timedelta(seconds=settings.trace_analytics_cache_s)
    state.cache[days] = _Cached(expires_at, view)
    return view


def _compute(
    platform: Platform, days: int, *, since: datetime, now: datetime
) -> TraceAnalyticsView:
    settings = platform.settings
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
    return _view(analytics, days=days, since=since, as_of=now)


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

    def fresh() -> TraceAnalyticsView | None:
        return _fresh(state, days, platform.clock.now())

    cached = fresh()
    if cached is not None:
        return cached
    waited = await _wait_to_refresh(
        state.refreshing, platform.settings.trace_analytics_wait_s, fresh
    )
    if waited is not None:
        return waited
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


class OpeEstimateView(BaseModel):
    """One policy's row (docs/12 §3). ``value`` and its CI are null unless ``status`` is OK:
    UNSUPPORTED reads "Unsupported by logged data" (support coverage below the minimum, or
    Σw = 0), INSUFFICIENT_DATA "insufficient data" (ESS below the minimum)."""

    policy: str
    status: Literal["OK", "INSUFFICIENT_DATA", "UNSUPPORTED"]
    value: float | None
    ci_low: float | None
    ci_high: float | None
    ess: float
    n: int
    support_gap: int
    support_coverage: float


class OpeConfigView(BaseModel):
    bootstrap_resamples: int
    min_ess: float
    min_support_coverage: float


class OpeView(BaseModel):
    """docs/16 ``GET /learning/ope``: the newest learning run's table. Before any run built one,
    ``learning_run_id`` is null and there are no estimates."""

    learning_run_id: UUID | None
    computed_at: datetime | None
    sessions: int = Field(description="labelled sessions read, newest first")
    rounds: int = Field(description="first active probes evaluated")
    left_out: int = Field(description="no propensity, not ended, or a label the posterior lacks")
    rebuild_mismatch: int
    estimates: list[OpeEstimateView]
    pending_targets: list[str] = Field(description="targets this table does not have yet")
    config: OpeConfigView | None


@router.get("/learning/ope")
def read_ope(request: Request, _viewer: Viewer) -> OpeView:
    """docs/12 §3 (FR-LRN-03, #521): off-policy evaluation of the first active probe, for the
    logged policy and each target, as the newest ``RUN_LEARNING`` computed it. The worker runs the
    bootstrap; this only reads the stored table."""
    with _platform(request).sessions() as session:
        found = latest_ope(session)
    if found is None:
        return OpeView(
            learning_run_id=None,
            computed_at=None,
            sessions=0,
            rounds=0,
            left_out=0,
            rebuild_mismatch=0,
            estimates=[],
            pending_targets=[],
            config=None,
        )
    return OpeView(
        learning_run_id=found.learning_run_id, computed_at=found.created_at, **found.table
    )
