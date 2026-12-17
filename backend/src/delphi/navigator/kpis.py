"""The Navigator's live KPIs for the Overview (docs/22 §7, docs/18 §2 "queues summary", #126):
the open case queue by protocol, SLA breaches, and how long holds took to resolve."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from delphi.navigator.store import CaseProtocol, CaseStatus, CaseType
from delphi.navigator.tables import cases
from delphi.platform.metrics import CASE_SLA_BREACHED, CASES_OPEN

_SECONDS_PER_MINUTE = 60.0


@dataclass(frozen=True, slots=True)
class CaseKpis:
    open_cases: int
    open_by_protocol: Mapping[str, int]
    sla_breaches: int  # open cases past their SLA now
    disposed: int  # in [since, until)
    median_hold_resolution_minutes: float | None


def case_kpis(session: Session, *, now: datetime, since: datetime, until: datetime) -> CaseKpis:
    c = cases.c
    is_open = c.status != CaseStatus.DISPOSED.value
    by_protocol = {
        str(p): int(n)
        for p, n in session.execute(
            select(c.protocol, func.count()).where(is_open).group_by(c.protocol)
        )
    }
    breaches = session.execute(select(func.count()).where(is_open, c.sla_due_at < now)).scalar_one()
    in_window = and_(
        c.status == CaseStatus.DISPOSED.value, c.disposed_at >= since, c.disposed_at < until
    )
    disposed, median = session.execute(
        select(
            func.count(),
            func.percentile_cont(0.5).within_group(
                func.extract("epoch", c.disposed_at - c.opened_at)
            ),
        ).where(in_window)
    ).one()
    return CaseKpis(
        open_cases=sum(by_protocol.values()),
        open_by_protocol=dict(sorted(by_protocol.items())),
        sla_breaches=int(breaches),
        disposed=int(disposed),
        median_hold_resolution_minutes=(
            None if median is None else float(median) / _SECONDS_PER_MINUTE
        ),
    )


def sample_case_gauges(session: Session, now: datetime) -> Callable[[], None]:
    """Read ``delphi_cases_open`` and ``delphi_case_sla_breached`` (docs/20 §2) in one read of the
    open cases, on ``cases_status_sla_due_at_idx``. The result sets them, 0 where there is none:
    the caller runs it once its whole sample has been read."""
    c = cases.c
    still_open = [s.value for s in CaseStatus if s is not CaseStatus.DISPOSED]
    counts = {
        (kind, protocol): (int(n), int(late))
        for kind, protocol, n, late in session.execute(
            select(c.type, c.protocol, func.count(), func.count().filter(c.sla_due_at <= now))
            .where(c.status.in_(still_open))
            .group_by(c.type, c.protocol)
        )
    }

    def publish() -> None:
        for kind in CaseType:
            late = 0
            for protocol in CaseProtocol:
                n, breached = counts.get((kind.value, protocol.value), (0, 0))
                CASES_OPEN.labels(kind.value, protocol.value).set(n)
                late += breached
            CASE_SLA_BREACHED.labels(kind.value).set(late)

    return publish
