""" "Greedy under candidate KB" (docs/12 §3, FR-LRN-03, #521): each logged context is re-planned
with the KB a learning run learned, within the eligible set the run logged."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from uuid import uuid4

import numpy as np
import pytest

from delphi.engine import CompiledProfile, compile_profile
from delphi.guardian.api import FirstActiveProbe
from delphi.kb.model import KnowledgeBase
from delphi.learning import ope_report
from delphi.learning.ope import STOP_ACTION, LoggedProbe, chosen
from delphi.learning.ope_report import _Replanner

PURPOSE, BIOMETRIC = "PURPOSE_QUESTION", "BIOMETRIC_STEP_UP"
AMOUNT = 5_000_000  # ₹50,000: KB v1's planner asks the purpose question here


@pytest.fixture(scope="module")
def profile(kb: KnowledgeBase) -> CompiledProfile:
    return compile_profile(kb, "GUARDIAN_PAYMENT")


def _active(profile: CompiledProfile) -> tuple[str, ...]:
    return tuple(k for k, s in profile.sources.items() if s.is_active)


def _belief(profile: CompiledProfile, genuine: float = 0.5) -> dict[str, float]:
    rest = (1 - genuine) / (len(profile.hypotheses) - 1)
    return {h: genuine if h == "GENUINE" else rest for h in profile.hypotheses}


def _probe(
    profile: CompiledProfile,
    eligible: tuple[str, ...],
    *,
    before: dict[str, float] | None = None,
    amount_paise: int | None = AMOUNT,
    vulnerable: bool | None = False,
) -> FirstActiveProbe:
    """A logged first active probe whose candidates table makes ``eligible`` the eligible set;
    every other source was already observed or couldn't run then."""
    candidates: list[dict[str, Any]] = [
        {
            "source_key": key,
            "eligible": key in eligible,
            "ineligible_reason": None if key in eligible else "ALREADY_OBSERVED",
        }
        for key in profile.sources
    ]
    run = {"posterior_before": before or _belief(profile), "candidates": candidates}
    return FirstActiveProbe(
        uuid4(), 1, uuid4(), run, amount_paise=amount_paise, vulnerable=vulnerable
    )


def _silent(profile: CompiledProfile, key: str) -> CompiledProfile:
    """``profile`` with ``key``'s likelihood the same under every hypothesis: it tells nothing."""
    src = profile.sources[key]
    flat = np.full_like(src.likelihood, 1.0 / len(src.outcomes))
    return replace(profile, sources={**profile.sources, key: replace(src, likelihood=flat)})


def test_the_candidate_kb_chooses_within_the_logged_eligible_set(
    profile: CompiledProfile,
) -> None:
    """KB v1 asks the purpose question, but a session that couldn't ask it gets another probe."""
    active = _active(profile)
    assert _Replanner(profile)(_probe(profile, active)) == PURPOSE
    without = tuple(k for k in active if k != PURPOSE)
    assert _Replanner(profile)(_probe(profile, without)) in set(without)


def test_the_choice_is_the_candidate_kbs_not_the_logged_one(profile: CompiledProfile) -> None:
    """A candidate that learned the purpose question tells nothing no longer asks it."""
    active = _active(profile)
    choice = _Replanner(_silent(profile, PURPOSE))(_probe(profile, active))
    assert choice in set(active) - {PURPOSE}


def test_a_candidate_with_nothing_worth_asking_stops(profile: CompiledProfile) -> None:
    active = _active(profile)
    silent = profile
    for key in active:
        silent = _silent(silent, key)
    assert _Replanner(silent)(_probe(profile, active)) is None


@pytest.mark.parametrize(
    "change",
    [
        {"amount_paise": None},  # no payment found
        {"vulnerable": None},  # no payer customer
        {"before": {"GENUINE": 0.5, "APP_INVESTMENT": 0.5}},  # other hypotheses
    ],
)
def test_a_context_that_cant_be_replanned_has_no_choice(
    profile: CompiledProfile, change: dict[str, Any]
) -> None:
    active = _active(profile)
    assert _Replanner(profile)(_probe(profile, active)) == PURPOSE  # as logged, it re-plans
    assert _Replanner(profile)(_probe(profile, active, **change)) is None


def test_a_belief_without_mass_has_no_choice(profile: CompiledProfile) -> None:
    before = dict.fromkeys(profile.hypotheses, 0.0)
    assert _Replanner(profile)(_probe(profile, _active(profile), before=before)) is None


def test_identical_contexts_are_planned_once(
    profile: CompiledProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real = ope_report.plan_next

    def counting(*args: Any, **kwargs: Any) -> Any:
        calls.append("plan")
        return real(*args, **kwargs)

    monkeypatch.setattr(ope_report, "plan_next", counting)
    replan = _Replanner(profile)
    same = [_probe(profile, _active(profile)) for _ in range(3)]
    other = _probe(profile, _active(profile), vulnerable=True)
    assert len({replan(p) for p in same}) == 1
    replan(other)
    assert len(calls) == 2


def _logged(session_id: Any, action: str) -> LoggedProbe:
    return LoggedProbe(
        session_id=session_id,
        action=action,
        propensity=0.5,
        exploration_set=(BIOMETRIC, PURPOSE),
        candidates=(),
        reward=0.0,
    )


def test_a_target_that_stops_or_has_no_choice_picks_stop() -> None:
    """docs/12 §3: STOP is never in E, so the session counts as unsupported."""
    known, stopped, missing = uuid4(), uuid4(), uuid4()
    policy = chosen({known: PURPOSE, stopped: None})
    assert policy(_logged(known, BIOMETRIC)) == {PURPOSE: 1.0}
    assert policy(_logged(stopped, PURPOSE)) == {STOP_ACTION: 1.0}
    assert policy(_logged(missing, PURPOSE)) == {STOP_ACTION: 1.0}
