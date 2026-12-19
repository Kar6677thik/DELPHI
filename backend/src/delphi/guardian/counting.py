"""An ended Guardian session in the metrics (docs/20 §2, #526, #550).

Each ended session is counted once, in the process that ended it: the runner for the sessions it
drives (its steps may run in a pool process that nobody scrapes, ADR-0016), and the worker's
``SESSION_TIMEOUT_SWEEP`` for those it ends because nobody drives them any more.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from delphi.guardian.store import GuardianSessionRecord, TerminalReason
from delphi.guardian.tables import probe_runs
from delphi.platform.logging import get_logger
from delphi.platform.metrics import GUARDIAN_SESSIONS, PROBE_RUNS

log = get_logger(__name__)

NO_DECISION = "NONE"  # the metric's label for a session the customer cancelled

# What the sweep ends a session with (``GuardianService.expire``). A runner that finds its session
# ended so, without a step of its own having ended it, leaves the count to the sweep.
SWEPT = frozenset({TerminalReason.SESSION_TIMEOUT, TerminalReason.ENGINE_ERROR})


def count_ended(sessions: sessionmaker[Session], record: GuardianSessionRecord) -> None:
    """The ended session and its probe runs, by their final status. A failed read loses only the
    runs' count."""
    reason = record.terminal_reason
    GUARDIAN_SESSIONS.labels(
        record.decision or NO_DECISION, reason.value if reason else NO_DECISION
    ).inc()
    if reason is TerminalReason.FAST_PATH:
        return  # it ran no probe: the payment's POST does not wait for a read
    r = probe_runs.c
    try:
        with sessions() as s:
            rows = s.execute(
                select(r.probe_key, r.status, func.count())
                .where(r.session_id == record.id)
                .group_by(r.probe_key, r.status)
            ).all()
    except Exception as exc:
        log.warning("guardian.probe_runs_not_counted", session=str(record.id), exc_info=exc)
        return
    for probe_key, status, runs in rows:
        PROBE_RUNS.labels(probe_key, status).inc(int(runs))
