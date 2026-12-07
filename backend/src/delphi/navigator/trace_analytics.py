"""Investigator trace analytics for the Learning page (docs/09 §5, docs/12 §6, FR-NAV-08, #122).

docs/09 §5's four figures, over the investigators' own events in ``[since, until)``. The
engine's events (``user_id`` null: ``CASE_OPENED``, or an evidence fetch no one asked for) are
not an investigator's choice, so they are left out everywhere:

- **Agreement rate**: of the evidence requests, the share where the investigator asked for the
  source the console ranked first (``rank_shown`` 1). A request for a source the console did not
  rank (``rank_shown`` null) counts as not the top. A refresh is a request like any other.
- **Order heatmap**: how often each source was requested at each position in its case (1 for
  the case's first investigator request, all time), positions from ``heatmap_positions`` on
  pooled into the last column.
- **Stalls**: a case stalls when two of its consecutive investigator events in the window are
  more than ``stall_minutes`` apart. The server stamps its own events with the wall clock; the
  console's view events carry the browser's time, kept between the case's opening and now. The
  wait before anyone opens the case is queue time, and a read after its disposition (an auditor
  opening the DD pack the next day) is not work on it, so neither counts: a case's events stop
  at its ``disposed_at``, the time of its ``DISPOSITION`` event. And the median time to
  disposition by case type, from the ``DISPOSITION`` events.
- **Uncertainty reduced per investigator minute** (docs/22 §4's definition, as the evaluation
  computes it): Σ (H(before) − H(after)) over the evidence records investigators requested,
  divided by Σ of each source's ``expected_minutes`` in the case's pinned KB. Superseded records
  count: a refresh was work done.

Every figure but the last is one aggregate query. The last streams the requested records once:
they are made by people, a handful per case.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import numpy as np
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session

from delphi.engine import entropy_bits
from delphi.kb.model import KnowledgeBase
from delphi.kb.store import get_version
from delphi.navigator.tables import cases, evidence_records, trace_events
from delphi.navigator.traces import TraceType

_SECONDS_PER_MINUTE = 60.0
_STREAM_ROWS = 500
# A refresh's sorts and hashes (the window functions), with its statement timeout (docs/23:
# postgres runs in 1 GiB), as the review sweep's and LABEL_DELIVERY's.
WORK_MEM = "16MB"


@dataclass(frozen=True, slots=True)
class Agreement:
    requests: int
    top_ranked: int
    rate: float | None  # None with no requests


@dataclass(frozen=True, slots=True)
class HeatmapCell:
    source_key: str
    position: int  # 1-based; the last position pools every later one
    requests: int


@dataclass(frozen=True, slots=True)
class StalledCase:
    case_id: UUID
    longest_gap_minutes: float


@dataclass(frozen=True, slots=True)
class Stalls:
    cases: int  # cases with an investigator event in the window
    stalled: int
    share: float | None
    longest: Sequence[StalledCase]  # the longest gaps first, at most ``stall_list_limit``


@dataclass(frozen=True, slots=True)
class DispositionTime:
    case_type: str
    disposed: int
    median_minutes: float


@dataclass(frozen=True, slots=True)
class UncertaintyPerMinute:
    records: int
    entropy_reduced_bits: float
    evidence_minutes: float
    bits_per_minute: float | None  # None when no evidence minutes were spent


@dataclass(frozen=True, slots=True)
class TraceAnalytics:
    agreement: Agreement
    heatmap_positions: int
    order_heatmap: Sequence[HeatmapCell]
    stall_minutes: float
    stalls: Stalls
    time_to_disposition: Sequence[DispositionTime]
    uncertainty: UncertaintyPerMinute


def _ratio(num: float, den: float) -> float | None:
    return None if den == 0 else num / den


def trace_analytics(
    session: Session,
    *,
    since: datetime,
    until: datetime,
    stall_minutes: float,
    heatmap_positions: int,
    stall_list_limit: int,
    statement_timeout_ms: int | None = None,
) -> TraceAnalytics:
    """The analytics over ``[since, until)``. With ``statement_timeout_ms`` the session's
    transaction is bounded (``SET LOCAL``): each statement is cut off after that long, so a slow
    one fails the caller instead of loading the database others use, and sorts and hashes in at
    most ``WORK_MEM``."""
    if statement_timeout_ms is not None:
        session.execute(
            text(
                "SELECT set_config('statement_timeout', :t, true),"
                " set_config('work_mem', :m, true)"
            ),
            {"t": str(statement_timeout_ms), "m": WORK_MEM},
        )
    t = trace_events.c
    investigator = and_(t.user_id.is_not(None), t.at >= since, t.at < until)
    requested = t.type == TraceType.EVIDENCE_REQUESTED.value

    # Agreement rate.
    n_requests, n_top = session.execute(
        select(func.count(), func.count().filter(t.payload["rank_shown"].as_integer() == 1)).where(
            investigator, requested
        )
    ).one()

    # Order heatmap: the position counts the case's earlier requests too, outside the window.
    ordered = (
        select(
            t.at,
            t.payload["source_key"].as_string().label("source_key"),
            func.row_number().over(partition_by=t.case_id, order_by=(t.at, t.id)).label("position"),
        )
        .where(
            requested,
            t.user_id.is_not(None),
            t.case_id.in_(select(t.case_id).where(investigator, requested)),
        )
        .subquery()
    )
    position = func.least(ordered.c.position, heatmap_positions)
    heatmap = [
        HeatmapCell(source_key=str(source), position=int(pos), requests=int(n))
        for source, pos, n in session.execute(
            select(ordered.c.source_key, position, func.count())
            .where(ordered.c.at >= since, ordered.c.at < until)
            .group_by(ordered.c.source_key, position)
            .order_by(ordered.c.source_key, position)
        )
    ]

    # Stalls: the longest gap between consecutive investigator events of each case, up to its
    # disposition. ``dispose`` writes ``disposed_at`` and the DISPOSITION event at one time.
    c = cases.c
    gaps = (
        select(
            t.case_id,
            func.extract(
                "epoch", t.at - func.lag(t.at).over(partition_by=t.case_id, order_by=(t.at, t.id))
            ).label("gap_s"),
        )
        .select_from(trace_events.join(cases, c.id == t.case_id))
        .where(investigator, or_(c.disposed_at.is_(None), t.at <= c.disposed_at))
        .subquery()
    )
    per_case = (
        select(gaps.c.case_id, func.coalesce(func.max(gaps.c.gap_s), 0).label("longest_s"))
        .group_by(gaps.c.case_id)
        .subquery()
    )
    threshold_s = stall_minutes * _SECONDS_PER_MINUTE
    n_cases, n_stalled = session.execute(
        select(func.count(), func.count().filter(per_case.c.longest_s > threshold_s))
    ).one()
    longest = [
        StalledCase(case_id=case_id, longest_gap_minutes=float(s) / _SECONDS_PER_MINUTE)
        for case_id, s in session.execute(
            select(per_case.c.case_id, per_case.c.longest_s)
            .where(per_case.c.longest_s > threshold_s)
            .order_by(per_case.c.longest_s.desc(), per_case.c.case_id)
            .limit(stall_list_limit)
        )
    ]

    # Median time to disposition by case type.
    seconds = t.payload["seconds_since_opened"].as_float()
    to_disposition = [
        DispositionTime(
            case_type=str(case_type),
            disposed=int(n),
            median_minutes=float(median) / _SECONDS_PER_MINUTE,
        )
        for case_type, n, median in session.execute(
            select(c.type, func.count(), func.percentile_cont(0.5).within_group(seconds))
            .select_from(trace_events.join(cases, c.id == t.case_id))
            .where(investigator, t.type == TraceType.DISPOSITION.value)
            .group_by(c.type)
            .order_by(c.type)
        )
    ]

    return TraceAnalytics(
        agreement=Agreement(
            requests=int(n_requests), top_ranked=int(n_top), rate=_ratio(n_top, n_requests)
        ),
        heatmap_positions=heatmap_positions,
        order_heatmap=heatmap,
        stall_minutes=stall_minutes,
        stalls=Stalls(
            cases=int(n_cases),
            stalled=int(n_stalled),
            share=_ratio(n_stalled, n_cases),
            longest=longest,
        ),
        time_to_disposition=to_disposition,
        uncertainty=_uncertainty(session, since=since, until=until),
    )


def _entropy(posterior: Mapping[str, float]) -> float:
    return entropy_bits(np.fromiter(posterior.values(), dtype=np.float64))


def _uncertainty(session: Session, *, since: datetime, until: datetime) -> UncertaintyPerMinute:
    e, c = evidence_records.c, cases.c
    joined = evidence_records.join(cases, c.id == e.case_id)
    in_window = and_(e.requested_by.is_not(None), e.requested_at >= since, e.requested_at < until)
    # The pinned KB versions first (a few), so nothing else runs while the records stream.
    kbs: dict[int, KnowledgeBase] = {}
    for (version_id,) in session.execute(
        select(c.kb_version_id).select_from(joined).where(in_window).distinct()
    ):
        stored = get_version(session, version_id)
        if stored is not None:
            kbs[version_id] = stored.kb
    records, bits, minutes = 0, 0.0, 0.0
    rows = session.execute(
        select(c.kb_version_id, e.source_key, e.posterior_before, e.posterior_after)
        .select_from(joined)
        .where(in_window)
        .execution_options(yield_per=_STREAM_ROWS)
    )
    for version_id, source_key, before, after in rows:
        kb = kbs.get(version_id)
        source = None if kb is None else kb.sources.get(source_key)
        records += 1
        bits += _entropy(before) - _entropy(after)
        if source is not None and source.expected_minutes is not None:
            minutes += source.expected_minutes
    return UncertaintyPerMinute(
        records=records,
        entropy_reduced_bits=bits,
        evidence_minutes=minutes,
        bits_per_minute=None if minutes == 0 else bits / minutes,
    )
