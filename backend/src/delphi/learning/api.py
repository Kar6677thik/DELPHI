"""The learning module's facade for the api and the other feature modules (docs/04 §4.1 rule 3)."""

from __future__ import annotations

from delphi.learning.drift import DailyYield, DriftAlert, DriftConfig
from delphi.learning.ope import (
    LoggedCandidate,
    LoggedProbe,
    OpeConfig,
    OpeEstimate,
    OpeInputError,
    OpeStatus,
    Policy,
    evaluate,
    first_choice,
    logged_probe,
    myopic_greedy,
    uniform,
)
from delphi.learning.probe_yield import ProbeYield, degraded_alert, probe_yield, utc_day
from delphi.learning.promotion import promote_learning_candidate
from delphi.learning.run import (
    LearningRunSummary,
    OpeTable,
    StoredLearningRun,
    get_learning_run,
    latest_ope,
    list_learning_runs,
    request_learning_run,
)
from delphi.platform.settings import Settings

__all__ = [
    "DailyYield",
    "DriftAlert",
    "DriftConfig",
    "LearningRunSummary",
    "LoggedCandidate",
    "LoggedProbe",
    "OpeConfig",
    "OpeEstimate",
    "OpeInputError",
    "OpeStatus",
    "OpeTable",
    "Policy",
    "ProbeYield",
    "StoredLearningRun",
    "degraded_alert",
    "evaluate",
    "first_choice",
    "get_learning_run",
    "latest_ope",
    "list_learning_runs",
    "logged_probe",
    "myopic_greedy",
    "ope_config",
    "probe_yield",
    "promote_learning_candidate",
    "request_learning_run",
    "uniform",
    "utc_day",
]


def ope_config(settings: Settings) -> OpeConfig:
    return OpeConfig(
        bootstrap_resamples=settings.ope_bootstrap_resamples,
        min_ess=settings.ope_min_ess,
        min_support_coverage=settings.ope_min_support_coverage,
    )
