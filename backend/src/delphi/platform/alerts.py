"""The Overview's alert banner (docs/20 §4, #126): conditions an operator should act on.

Computed on request from the jobs, the LLM call log, the backup job's runs and the event
outbox. `PROBE_YIELD_DEGRADED` (#356) is computed by `delphi.learning`, which platform does not
import: the metrics route adds it. The outbox lag is measured against the api process's event
hub, so the route reports it as not tracked when the process has no hub (tests, contract
generation), rather than as quiet.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from delphi.platform.tables import jobs, llm_calls, ops_backup_runs, outbox_events

# docs/20 §4's thresholds: they define the alerts, so they live with them.
FAILURE_WINDOW = timedelta(hours=1)
QUEUED_TOO_LONG = timedelta(minutes=10)
LLM_RECENT_CALLS = 20
LLM_FALLBACK_SHARE = 0.5
TEMPLATE = "template"  # the provider name of TemplateLlm's rows in llm_calls
BACKUP_AGE = "BACKUP_AGE"
SSE_OUTBOX_LAG = "SSE_OUTBOX_LAG"


@dataclass(frozen=True, slots=True)
class Alert:
    code: str
    message: str
    count: int


def active_alerts(session: Session, *, now: datetime) -> list[Alert]:
    out: list[Alert] = []
    j = jobs.c
    failed = session.execute(
        select(func.count()).where(j.status == "FAILED", j.finished_at >= now - FAILURE_WINDOW)
    ).scalar_one()
    if failed:
        out.append(Alert("JOB_FAILURES", f"{failed} job(s) failed in the last hour.", failed))
    stuck = session.execute(
        select(func.count()).where(j.status == "QUEUED", j.run_after < now - QUEUED_TOO_LONG)
    ).scalar_one()
    if stuck:
        out.append(
            Alert("JOBS_QUEUED", f"{stuck} job(s) have waited over 10 minutes to start.", stuck)
        )
    # The last 20 calls: a fallback is a template row written after the model was tried, so
    # the share is the template rows among calls made while a model provider was in use.
    recent = (
        select(llm_calls.c.provider)
        .order_by(llm_calls.c.created_at.desc())
        .limit(LLM_RECENT_CALLS)
        .subquery()
    )
    total, templated = session.execute(
        select(func.count(), func.count().filter(recent.c.provider == TEMPLATE))
    ).one()
    model_calls = int(total) - int(templated)
    if model_calls and int(templated) / int(total) > LLM_FALLBACK_SHARE:
        out.append(
            Alert(
                "LLM_FALLBACK",
                f"{templated} of the last {total} narratives fell back to the template.",
                int(templated),
            )
        )
    return out


def backup_alert(session: Session, *, now: datetime, max_age: timedelta) -> Alert | None:
    """BACKUP_AGE (#528): the last SUCCEEDED run in `ops_backup_runs` finished more than
    ``max_age`` ago, or none has. A failed run does not reset the age."""
    last: datetime | None = session.execute(
        select(func.max(ops_backup_runs.c.finished_at)).where(
            ops_backup_runs.c.status == "SUCCEEDED"
        )
    ).scalar_one()
    if last is None:
        return Alert(BACKUP_AGE, "No successful backup has been recorded.", 1)
    age = now - last
    if age <= max_age:
        return None
    hours = int(age / timedelta(hours=1))
    return Alert(BACKUP_AGE, f"The last successful backup is {hours} hours old.", 1)


def outbox_lag_alert(
    session: Session, *, now: datetime, delivered_id: int, max_lag: timedelta
) -> Alert | None:
    """SSE_OUTBOX_LAG (#528): the oldest outbox event after ``delivered_id``, the last one the
    event hub has read, was published more than ``max_lag`` ago."""
    o = outbox_events.c
    waiting, oldest = session.execute(
        select(func.count(), func.min(o.at)).where(o.id > delivered_id)
    ).one()
    if oldest is None or now - oldest <= max_lag:
        return None
    seconds = int((now - oldest).total_seconds())
    return Alert(
        SSE_OUTBOX_LAG,
        f"Live updates are {seconds} s behind: {waiting} event(s) not yet sent.",
        int(waiting),
    )
