"""The Guardian's facade for the api and the other feature modules (docs/04 §4.1 rule 3)."""

from __future__ import annotations

from delphi.guardian.active import ClientSignals
from delphi.guardian.autoplay import WorkerGuardian, worker_guardian
from delphi.guardian.ddpack import DdPack, case_trail
from delphi.guardian.ddpack import build as build_dd_pack
from delphi.guardian.ddpack import render_html as render_dd_pack_html
from delphi.guardian.kpis import GuardianKpis, guardian_kpis
from delphi.guardian.phone import (
    PHONE_EVENT_TYPES,
    LiveGuardian,
    PhoneEvent,
    PhoneHub,
    PhoneSubscription,
    live_guardian,
)
from delphi.guardian.procedure import (
    ProbeStep,
    SessionPrior,
    SessionResult,
    final_decision,
    observe,
    plan_step,
    run_session,
    session_prior,
    stop_reason,
    takes_fast_path,
)
from delphi.guardian.service import FAIRNESS_WINDOW, PriorPort
from delphi.guardian.store import SessionMode, SessionStatus, TerminalReason
from delphi.guardian.sweep import SweepConfig, register_guardian_jobs
from delphi.guardian.views import (
    DecidedSession,
    FirstActiveProbe,
    SessionCursor,
    SessionFilter,
    SessionRow,
    attributed_sessions_query,
    decided_sessions_with_prior,
    first_active_probes,
    get_session_row,
    learnable_sessions,
    list_sessions,
    observed_outcomes,
    outcomes_by_session,
    probe_run_rows,
    unexplained_sessions_query,
)
from delphi.guardian.yields import DailyRunYield, daily_run_yields
from delphi.sensing.api import PriorInputs

__all__ = [
    "FAIRNESS_WINDOW",
    "PHONE_EVENT_TYPES",
    "ClientSignals",
    "DailyRunYield",
    "DdPack",
    "DecidedSession",
    "FirstActiveProbe",
    "GuardianKpis",
    "LiveGuardian",
    "PhoneEvent",
    "PhoneHub",
    "PhoneSubscription",
    "PriorInputs",
    "PriorPort",
    "ProbeStep",
    "SessionCursor",
    "SessionFilter",
    "SessionMode",
    "SessionPrior",
    "SessionResult",
    "SessionRow",
    "SessionStatus",
    "SweepConfig",
    "TerminalReason",
    "WorkerGuardian",
    "attributed_sessions_query",
    "build_dd_pack",
    "case_trail",
    "daily_run_yields",
    "decided_sessions_with_prior",
    "final_decision",
    "first_active_probes",
    "get_session_row",
    "guardian_kpis",
    "learnable_sessions",
    "list_sessions",
    "live_guardian",
    "observe",
    "observed_outcomes",
    "outcomes_by_session",
    "plan_step",
    "probe_run_rows",
    "register_guardian_jobs",
    "render_dd_pack_html",
    "run_session",
    "session_prior",
    "stop_reason",
    "takes_fast_path",
    "unexplained_sessions_query",
    "worker_guardian",
]
