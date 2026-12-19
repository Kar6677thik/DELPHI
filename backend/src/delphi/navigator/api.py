"""The Navigator's facade for the api and the other feature modules (docs/04 §4.1 rule 3).

Guardian calls ``open_case`` when it holds a payment (#94); the api reads cases, builds the
console view and records dispositions (docs/16, #103), and stores the console's view events
(docs/09 §5, #108), and computes the Learning page's trace analytics from them (docs/12 §6,
#122).
"""

from __future__ import annotations

from delphi.navigator.campaign_store import (
    MEMBER_CASES_LIMIT,
    get_campaign,
    list_campaigns,
    member_cases,
    shared_entities,
)
from delphi.navigator.console import (
    ConsoleView,
    EvidenceRow,
    Recommendation,
    belief_vector,
    case_profile,
    console,
    recommend,
)
from delphi.navigator.ddpack import GuardianTrail, InheritedTrail, refresh_chased_cases
from delphi.navigator.ddpack import build as build_case_dd_pack
from delphi.navigator.ddpack import refresh_complete as refresh_dd_pack_complete
from delphi.navigator.disposition import (
    Disposition,
    chase_source,
    chaseable,
    dispose,
    payment_status,
    vulnerable_payer,
)
from delphi.navigator.evidence import (
    OUTREACH,
    EvidenceRecord,
    current_outcomes_by_case,
    current_records,
    learnable_cases,
    observed_sources,
    request_evidence,
    request_simulated_outreach,
)
from delphi.navigator.kpis import CaseKpis, case_kpis, sample_case_gauges
from delphi.navigator.police_alert import (
    AlertAction,
    AlertStatus,
    PoliceAlert,
    act_on_alert,
    get_alert,
)
from delphi.navigator.reviews import open_manual_review
from delphi.navigator.store import (
    HOLD_DECISIONS,
    CaseCursor,
    CaseExistsError,
    CaseProtocol,
    CaseRecord,
    CaseSort,
    CaseStatus,
    CaseType,
    CaseWithPrior,
    cases_with_prior,
    get_case,
    list_cases,
    open_case,
    open_case_for_payment,
    sort_value,
    unexplained_reviews_query,
)
from delphi.navigator.summary import with_summary as with_case_summary
from delphi.navigator.trace_analytics import TraceAnalytics, trace_analytics
from delphi.navigator.traces import (
    CLIENT_TYPES,
    MAX_TRACE_BATCH,
    ClientTrace,
    TraceType,
    list_traces,
    record_client_traces,
    record_trace,
)

__all__ = [
    "CLIENT_TYPES",
    "HOLD_DECISIONS",
    "MAX_TRACE_BATCH",
    "MEMBER_CASES_LIMIT",
    "OUTREACH",
    "AlertAction",
    "AlertStatus",
    "CaseCursor",
    "CaseExistsError",
    "CaseKpis",
    "CaseProtocol",
    "CaseRecord",
    "CaseSort",
    "CaseStatus",
    "CaseType",
    "CaseWithPrior",
    "ClientTrace",
    "ConsoleView",
    "Disposition",
    "EvidenceRecord",
    "EvidenceRow",
    "GuardianTrail",
    "InheritedTrail",
    "PoliceAlert",
    "Recommendation",
    "TraceAnalytics",
    "TraceType",
    "act_on_alert",
    "belief_vector",
    "build_case_dd_pack",
    "case_kpis",
    "case_profile",
    "cases_with_prior",
    "chase_source",
    "chaseable",
    "console",
    "current_outcomes_by_case",
    "current_records",
    "dispose",
    "get_alert",
    "get_campaign",
    "get_case",
    "learnable_cases",
    "list_campaigns",
    "list_cases",
    "list_traces",
    "member_cases",
    "observed_sources",
    "open_case",
    "open_case_for_payment",
    "open_manual_review",
    "payment_status",
    "recommend",
    "record_client_traces",
    "record_trace",
    "refresh_chased_cases",
    "refresh_dd_pack_complete",
    "request_evidence",
    "request_simulated_outreach",
    "sample_case_gauges",
    "shared_entities",
    "sort_value",
    "trace_analytics",
    "unexplained_reviews_query",
    "vulnerable_payer",
    "with_case_summary",
]
