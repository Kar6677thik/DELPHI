"""RUN_LEARNING on a real database (docs/12 §2, FR-LRN-01/02, #120): labelled sessions of ACTIVE's
lineage update its likelihood rows into a CANDIDATE version with a diff report, and a second run
learns nothing new (idempotent)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import func, select, text, update

from delphi.guardian.tables import guardian_sessions
from delphi.kb.store import KbStatus, active_version, get_version
from delphi.learning.dirichlet import LearningParams
from delphi.learning.run import learning_contributions, learning_runs, run_learning

from .test_cases import T0, Env, env  # noqa: F401 - fixtures
from .test_scout_queue import _decided
from .test_scout_run import _with_outcomes

P_MODEL = {"GENUINE": 0.7, "ATO": 0.1, "APP_DIGITAL_ARREST": 0.1, "APP_INVESTMENT": 0.1}
PARAMS = LearningParams(holdout_share=0.2)


def _labelled(env: Env, minutes: int, outcome: str, hypothesis: str = "GENUINE") -> UUID:  # noqa: F811
    session_id = _decided(env, unexplained=False, minutes=minutes)
    _with_outcomes(env, session_id, {"CALL_STATUS": outcome})
    with env.owner.begin() as conn:
        conn.execute(
            update(guardian_sessions)
            .where(guardian_sessions.c.id == session_id)
            .values(p_model=P_MODEL, anomaly_percentile=0.5)
        )
        payment = conn.execute(
            select(guardian_sessions.c.payment_id).where(guardian_sessions.c.id == session_id)
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO delphi.labels (id, subject_type, subject_id, hypothesis_key,"
                " label_source, known_at) VALUES (gen_random_uuid(), 'PAYMENT', :p, :h,"
                " 'INVESTIGATOR_DISPOSITION', :t)"
            ),
            {"p": payment, "h": hypothesis, "t": T0 + timedelta(minutes=minutes + 1)},
        )
    return session_id


def _run(env: Env) -> dict[str, Any]:  # noqa: F811
    with env.sessions.begin() as s:
        return run_learning(s, env.clock, job_id=None, params=PARAMS, max_subjects=1_000)


def test_a_run_learns_a_candidate_and_a_second_run_nothing_new(env: Env) -> None:  # noqa: F811
    # Genuine customers here are on a call with a known contact, rare for GENUINE in KB v1.
    sessions = [_labelled(env, m, "ON_CALL_KNOWN_CONTACT") for m in range(10)]
    first = _run(env)
    assert first["candidate_kb_version_id"] is not None
    assert (first["subjects"], first["observations"], first["held_out"]) == (8, 8, 2)
    [row] = first["top_rows"]
    assert (row["source"], row["hypothesis"], row["observations_added"]) == (
        "CALL_STATUS",
        "GENUINE",
        8,
    )
    losses = first["held_out_log_loss"]
    assert losses["candidate"] < losses["parent"]  # the held-out two are better explained
    with env.sessions() as s:
        candidate = get_version(s, first["candidate_kb_version_id"])
        active = active_version(s)
    assert candidate is not None and active is not None
    assert candidate.status is KbStatus.CANDIDATE and candidate.parent_id == active.id
    assert "8 labelled subjects, 8 observations" in candidate.change_summary
    row_after = candidate.kb.hypotheses["GENUINE"].likelihoods["CALL_STATUS"]
    assert row_after.ess == pytest.approx(28.0)  # KB v1's 20 + 8
    with env.owner.connect() as conn:
        counted = {r.subject_id for r in conn.execute(select(learning_contributions))}
    assert counted == set(sessions[:8])  # the held-out two are not counted

    # The two held out were never counted: the next run learns from them (too few to hold
    # any out), and a third has nothing new. Counted observations are never counted again.
    second = _run(env)
    assert (second["subjects"], second["observations"], second["held_out"]) == (2, 2, 0)
    assert second["candidate_kb_version_id"] is not None
    third = _run(env)
    assert third["rows_changed"] == 0 and third["candidate_kb_version_id"] is None
    with env.owner.connect() as conn:
        counted = {r.subject_id for r in conn.execute(select(learning_contributions))}
        runs = conn.execute(select(func.count()).select_from(learning_runs)).scalar_one()
    assert counted == set(sessions) and runs == 3


def test_unlabelled_and_unexplained_subjects_teach_nothing(env: Env) -> None:  # noqa: F811
    _decided(env, unexplained=False, minutes=0)  # no label, no outcome
    for m in range(5):
        _labelled(env, m + 1, "ON_CALL_KNOWN_CONTACT", hypothesis="UNEXPLAINED")
    done = _run(env)
    assert done["rows_changed"] == 0 and done["candidate_kb_version_id"] is None
