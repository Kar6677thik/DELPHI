"""The shadow evaluation of a decided session (docs/11 §5, #119, #360)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from delphi.engine import compile_profile, with_sources
from delphi.engine.planner import SessionFacts
from delphi.guardian.shadow import evaluate_shadow
from delphi.guardian.store import ProbeMode, ProbeRunRecord, ProbeRunStatus
from delphi.kb.loader import load_and_validate
from delphi.probes.registry import CLASSIFIER_NAMES
from tests.conftest import KB_DIR

PROFILE = compile_profile(load_and_validate(KB_DIR, CLASSIFIER_NAMES), "GUARDIAN_PAYMENT")
P_MODEL = {"GENUINE": 0.6, "ATO": 0.1, "APP_DIGITAL_ARREST": 0.2, "APP_INVESTMENT": 0.1}
AT = datetime(2026, 12, 1, tzinfo=UTC)


def _passive(seq: int, key: str, outcome: str) -> ProbeRunRecord:
    return ProbeRunRecord(
        id=uuid4(),
        session_id=uuid4(),
        seq=seq,
        probe_key=key,
        mode=ProbeMode.PASSIVE,
        status=ProbeRunStatus.COMPLETED,
        outcome=outcome,
        started_at=AT,
        completed_at=AT,
    )


def _evaluate(profile, runs):  # type: ignore[no-untyped-def]
    return evaluate_shadow(
        profile,
        p_model=P_MODEL,
        anomaly_percentile=0.5,
        runs=runs,
        amount_paise=4_800_000,
        vulnerable=False,
        facts=SessionFacts(consents=frozenset({"call_status"})),
        rng_seed=7,
    )


def test_a_passive_source_the_shadow_dropped_is_skipped_not_an_error() -> None:
    """#360: the session ran CALL_STATUS, which the shadow lacks. Its outcome teaches the shadow
    nothing, and the plan after the passive phase counts only the shadow's own sources."""
    dropped = with_sources(
        PROFILE, {k: v for k, v in PROFILE.sources.items() if k != "CALL_STATUS"}
    )
    outcome = PROFILE.sources["CALL_STATUS"].outcomes[0]
    ran = _evaluate(dropped, [_passive(1, "CALL_STATUS", outcome)])
    never_ran = _evaluate(dropped, [])
    assert ran.posterior == pytest.approx(never_ran.posterior)
    assert (ran.decision, ran.would_select_first) == (
        never_ran.decision,
        never_ran.would_select_first,
    )
    assert ran.decision in PROFILE.decisions
