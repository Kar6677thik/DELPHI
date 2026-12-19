"""Off-policy evaluation on a real database (docs/12 §3, FR-LRN-03, #521): ``RUN_LEARNING`` builds
the table from the labelled sessions' first active probes, reading the exploration set a run
stored since migration 0036 and rebuilding it only for older runs, and ``GET /learning/ope``
serves the newest table without running the bootstrap itself."""

from __future__ import annotations

import math
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from delphi.api.security import Principal
from delphi.guardian.store import ProbeMode, ProbeRunStatus, SelectedBy, add_probe_run
from delphi.guardian.tables import guardian_sessions
from delphi.learning import ope_report
from delphi.learning.dirichlet import LearningParams
from delphi.learning.ope import OpeConfig
from delphi.learning.run import run_learning

from .test_cases import Env, env, writer  # noqa: F401 - fixtures
from .test_scout_queue import _decided

CONFIG = OpeConfig(bootstrap_resamples=200, min_ess=30.0, min_support_coverage=0.5)
EPS = 0.05  # kb/engine.yaml exploration_epsilon
GREEDY, OTHER, OTP = "PURPOSE_QUESTION", "BIOMETRIC_STEP_UP", "OTP_STEP_UP"  # all LOW tier
E = sorted([GREEDY, OTHER, OTP])
# KB v1's other active probes: eligible too, but with a negative net, so they are not in E.
REST = ("SPELL_BREAKER_DIGITAL_ARREST", "SPELL_BREAKER_INVESTMENT", "COOLING_OFF",
        "COLLECT_INTENT_CHECK")  # fmt: skip
FRAUD = ("ATO", "APP_DIGITAL_ARREST", "APP_INVESTMENT", "MULE", "UNEXPLAINED")
# A belief over every KB v1 hypothesis, so a learning run's candidate KB can re-plan it (#521).
BEFORE = {"GENUINE": 0.5, **dict.fromkeys(FRAUD, 0.1)}
AFTER = {"GENUINE": 0.8, **dict.fromkeys(FRAUD, 0.04)}
GAIN = math.log2(0.8 / 0.5)  # every round's reward: its label is GENUINE


def _candidates() -> list[dict[str, Any]]:
    """a* is the purpose question; the myopic choice (VoI − cost) is too."""
    return [
        {"source_key": GREEDY, "eligible": True, "cost_paise": 100,
         "voi_myopic_paise": 1_000, "net_value_paise": 900},
        {"source_key": OTHER, "eligible": True, "cost_paise": 100,
         "voi_myopic_paise": 600, "net_value_paise": 500},
        {"source_key": OTP, "eligible": True, "cost_paise": 100,
         "voi_myopic_paise": 200, "net_value_paise": 100},
        *({"source_key": key, "eligible": True, "cost_paise": 100,
           "voi_myopic_paise": 0, "net_value_paise": -100} for key in REST),
        {"source_key": "CALL_STATUS", "eligible": False, "ineligible_reason": "ALREADY_OBSERVED",
         "cost_paise": 0, "voi_myopic_paise": None, "net_value_paise": None},
    ]  # fmt: skip


def _session(
    env: Env,  # noqa: F811
    minutes: int,
    action: str,
    *,
    propensity: float | None,
    stored: bool = True,
    status: ProbeRunStatus = ProbeRunStatus.COMPLETED,
    label: str | None = "GENUINE",
) -> UUID:
    """A decided session whose first active probe is ``action``, after a passive one."""
    session_id = _decided(env, unexplained=False, minutes=minutes)
    explored = action != GREEDY
    with env.sessions.begin() as s:
        add_probe_run(s, env.clock, session_id, probe_key="CALL_STATUS", mode=ProbeMode.PASSIVE)
        add_probe_run(
            s,
            env.clock,
            session_id,
            probe_key=action,
            mode=ProbeMode.ACTIVE,
            status=status,
            selected_by=SelectedBy.EXPLORE if explored else SelectedBy.GREEDY,
            propensity=propensity,
            details={
                "candidates": _candidates(),
                "posterior_before": BEFORE,
                "posterior_after": AFTER,
                **({"outcome": "ANSWERED"} if status is ProbeRunStatus.COMPLETED else {}),
                **({"exploration_set": E} if stored and propensity is not None else {}),
            },
        )
    if label is not None:
        with env.owner.begin() as conn:
            payment = conn.execute(
                select(guardian_sessions.c.payment_id).where(guardian_sessions.c.id == session_id)
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO delphi.labels (id, subject_type, subject_id, hypothesis_key,"
                    " label_source, known_at) VALUES (gen_random_uuid(), 'PAYMENT', :p, :h,"
                    " 'INVESTIGATOR_DISPOSITION', :t)"
                ),
                {"p": payment, "h": label, "t": env.clock.now()},
            )
    return session_id


def _run(env: Env) -> dict[str, Any]:  # noqa: F811
    with env.sessions.begin() as s:
        return run_learning(
            s,
            env.clock,
            job_id=None,
            params=LearningParams(holdout_share=0.2),
            max_subjects=1_000,
            ope=CONFIG,
        )


GREEDY_P = 1 - EPS + EPS / len(E)


@pytest.fixture
def rounds(env: Env) -> None:  # noqa: F811
    """36 greedy rounds and 4 explored ones (OTP), all with the stored E; then the rows docs/12
    §3 leaves out, and an older run whose rebuilt a* disagrees with its log."""
    minute = 0
    for _ in range(36):
        _session(env, minute := minute + 1, GREEDY, propensity=GREEDY_P)
    for _ in range(4):
        _session(env, minute := minute + 1, OTP, propensity=EPS / len(E))
    _session(env, minute := minute + 1, GREEDY, propensity=None)  # no exploration configured
    _session(env, minute := minute + 1, GREEDY, propensity=GREEDY_P, status=ProbeRunStatus.ERROR)
    _session(env, minute := minute + 1, GREEDY, propensity=GREEDY_P, label=None)  # unlabelled
    # Before 0036: E is rebuilt, and the rebuilt a* (the purpose question) is not its greedy.
    _session(env, minute := minute + 1, OTHER, propensity=GREEDY_P, stored=False)
    with env.owner.begin() as conn:
        conn.execute(
            text(
                "UPDATE delphi.probe_runs SET selected_by = 'GREEDY' WHERE probe_key = :k"
                " AND mode = 'ACTIVE'"
            ),
            {"k": OTHER},
        )


def _by_policy(table: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["policy"]: e for e in table["estimates"]}


@pytest.mark.usefixtures("rounds")
def test_a_learning_run_builds_the_ope_table(env: Env) -> None:  # noqa: F811
    table = _run(env)["ope"]
    assert table["sessions"] == 43  # the labelled ones with an active probe, the unlabelled not
    assert (table["rounds"], table["left_out"], table["rebuild_mismatch"]) == (40, 2, 1)
    assert table["pending_targets"] == []
    found = _by_policy(table)
    assert list(found) == [
        "logged",
        "greedy under candidate KB",
        "myopic VoI greedy",
        "OTP-first (if eligible) else greedy",
        "uniform over E",
    ]
    logged = found["logged"]
    assert logged["status"] == "OK" and logged["value"] == pytest.approx(GAIN)
    assert logged["ci_low"] == pytest.approx(GAIN) and logged["ess"] == pytest.approx(40)
    # The learned KB, re-planning each context (₹4,80,000, not vulnerable), asks the purpose
    # question too: the 36 greedy rounds carry it.
    candidate = found["greedy under candidate KB"]
    assert candidate["status"] == "OK" and candidate["ess"] == pytest.approx(36)
    assert candidate["value"] == pytest.approx(GAIN) and candidate["support_coverage"] == 1.0
    myopic = found["myopic VoI greedy"]  # the purpose question: the 36 greedy rounds
    assert myopic["status"] == "OK" and myopic["ess"] == pytest.approx(36)
    assert myopic["value"] == pytest.approx(GAIN) and myopic["support_coverage"] == 1.0
    otp = found["OTP-first (if eligible) else greedy"]  # only the 4 explored rounds chose OTP
    assert otp["status"] == "INSUFFICIENT_DATA" and otp["value"] is None
    assert otp["ess"] == pytest.approx(4)
    # Uniform weighs the 4 explored rounds up (1/3 over ε/3) and the greedy ones down.
    w = [1 / 3 / GREEDY_P] * 36 + [1 / 3 / (EPS / len(E))] * 4
    uniform = found["uniform over E"]
    assert uniform["status"] == "INSUFFICIENT_DATA"
    assert uniform["ess"] == pytest.approx(sum(w) ** 2 / sum(x * x for x in w))


@pytest.mark.usefixtures("rounds")
def test_a_target_with_too_little_support_is_unsupported(env: Env) -> None:  # noqa: F811
    """docs/12 §3: a deterministic target choosing outside E_i has no support there."""
    with env.owner.begin() as conn:  # OTP is not in the stored E of the greedy rounds
        conn.execute(
            text(
                "UPDATE delphi.probe_runs SET exploration_set = CAST(:e AS jsonb), propensity = :p"
                " WHERE mode = 'ACTIVE' AND probe_key = :k AND exploration_set IS NOT NULL"
            ),
            {"e": f'["{OTHER}", "{GREEDY}"]', "p": 1 - EPS + EPS / 2, "k": GREEDY},
        )
    otp = _by_policy(_run(env)["ope"])["OTP-first (if eligible) else greedy"]
    assert otp["status"] == "UNSUPPORTED" and otp["value"] is None
    assert otp["support_gap"] == 36 and otp["support_coverage"] == pytest.approx(4 / 40)


@pytest.mark.usefixtures("rounds")
def test_the_api_serves_the_newest_table_and_runs_no_bootstrap(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = writer
    empty = client.get("/api/v1/learning/ope")
    assert empty.status_code == 200
    assert empty.json()["learning_run_id"] is None and empty.json()["estimates"] == []
    stored = _run(env)

    def no_bootstrap(*_args: Any, **_kw: Any) -> None:
        raise AssertionError("the request ran the bootstrap")

    monkeypatch.setattr(ope_report, "evaluate", no_bootstrap)
    served = client.get("/api/v1/learning/ope")
    assert served.status_code == 200
    body = served.json()
    assert body["learning_run_id"] == stored["learning_run_id"]
    assert body["rounds"] == 40 and body["config"]["min_ess"] == CONFIG.min_ess
    assert [e["policy"] for e in body["estimates"]] == [
        e["policy"] for e in stored["ope"]["estimates"]
    ]
