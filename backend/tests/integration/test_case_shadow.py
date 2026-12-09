"""A KB version in shadow evaluated on case updates (docs/11 §5, #119), on a real database: the
case starts from its session's shadow evaluation, every evidence record and the disposition
store a CASE row, and the promotion minimum still counts sessions only (docs/11 §6)."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text

import delphi.navigator.shadow as shadow_module
from delphi.kb.lifecycle import count_shadow_evaluations, shadow_report
from delphi.kb.store import KbStatus, active_version, insert_version
from delphi.navigator.api import CaseRecord, Disposition, dispose, get_case, request_evidence

from .test_cases import POSTERIOR, Env, _held, _held_case, _investigator, _open, env  # noqa: F401

OUTREACH = "CUSTOMER_OUTREACH_CALL"


def _shadow_of_active(env: Env) -> int:  # noqa: F811
    """A SHADOW version identical to ACTIVE: it must agree with ACTIVE on everything."""
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        return insert_version(
            s,
            env.clock,
            active.kb,
            status=KbStatus.SHADOW,
            change_summary="ACTIVE in shadow",
            parent_id=active.id,
        )


def _session_evaluated(env: Env, version_id: int, session_id: UUID) -> None:  # noqa: F811
    """The session side's row for the case's session: the shadow's posterior at the hold."""
    with env.owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO delphi.shadow_evaluations (kb_version_id, subject_type, subject_id,"
                " posterior, decision, agrees, at)"
                " VALUES (:v, 'GUARDIAN_SESSION', :s, CAST(:p AS jsonb), 'PROTECTIVE_HOLD',"
                " true, now())"
            ),
            {"v": version_id, "s": session_id, "p": json.dumps(POSTERIOR)},
        )


def _case_evaluated(env: Env, version_id: int, case_id: UUID) -> None:  # noqa: F811
    """A CASE row for the version, committed on its own connection."""
    with env.owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO delphi.shadow_evaluations (kb_version_id, subject_type, subject_id,"
                " posterior, decision, agrees, at)"
                " VALUES (:v, 'CASE', :s, CAST(:p AS jsonb), 'PROTECTIVE_HOLD', true, now())"
            ),
            {"v": version_id, "s": case_id, "p": json.dumps(POSTERIOR)},
        )


def _case_rows(env: Env) -> list[Any]:  # noqa: F811
    with env.owner.connect() as conn:
        return list(
            conn.execute(
                text(
                    "SELECT * FROM delphi.shadow_evaluations WHERE subject_type = 'CASE'"
                    " ORDER BY id"
                )
            )
        )


def _record_call(env: Env, case: CaseRecord) -> CaseRecord:  # noqa: F811
    with env.sessions.begin() as s:
        request_evidence(
            s,
            env.clock,
            case.id,
            OUTREACH,
            requested_by=None,
            recorded_outcome="CONFIRMS_COERCION",
        )
        updated = get_case(s, case.id)
    assert updated is not None
    return updated


def test_a_shadow_like_active_agrees_on_every_case_update(env: Env) -> None:  # noqa: F811
    """Evidence and the disposition each store a CASE row: the shadow's posterior is the
    case's, its decision ACTIVE's recommendation. Only the session counts for promotion."""
    version_id = _shadow_of_active(env)
    case = _held_case(env)  # the bank holds the payment, so the disposition can cancel it
    assert case.guardian_session_id is not None
    _session_evaluated(env, version_id, case.guardian_session_id)

    updated = _record_call(env, case)
    [row] = _case_rows(env)
    assert (row.kb_version_id, row.subject_id) == (version_id, case.id)
    assert row.posterior == pytest.approx(updated.posterior)
    assert row.decision == updated.recommended_decision
    assert row.agrees is True
    assert row.would_select_first != OUTREACH  # observed, so never fetched again

    user = _investigator(env)
    with env.sessions.begin() as s:
        disposed = dispose(
            s,
            env.clock,
            case.id,
            Disposition("CONFIRM_FRAUD", 5, typology="APP_DIGITAL_ARREST"),
            expected_version=updated.version,
            user_id=user.user_id,
        )
    assert disposed.recommended_decision == "CONFIRM_FRAUD"
    rows = _case_rows(env)
    assert len(rows) == 2
    assert (rows[-1].decision, rows[-1].agrees) == ("CONFIRM_FRAUD", True)

    with env.sessions() as s:
        assert count_shadow_evaluations(s, version_id) == 1  # the session, not the case
        report = shadow_report(s, version_id)
    assert report["evaluations_by_subject"] == {"GUARDIAN_SESSION": 1, "CASE": 1}
    assert (report["evaluations"], report["agreeing"]) == (2, 2)


def test_a_session_decided_before_the_shadow_gives_its_case_no_evaluation(
    env: Env,  # noqa: F811
) -> None:
    """No session row for this version: the case has no shadow posterior to start from."""
    _shadow_of_active(env)
    case = _open(env, _held(env), "PROTECTIVE_HOLD")
    _record_call(env, case)
    assert _case_rows(env) == []


def test_without_a_shadow_a_case_update_records_nothing(env: Env) -> None:  # noqa: F811
    case = _open(env, _held(env), "PROTECTIVE_HOLD")
    _record_call(env, case)
    assert _case_rows(env) == []


def test_a_failing_case_shadow_never_blocks_the_update(
    env: Env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Like the session side: a failure is logged, stores nothing, and the evidence is kept."""
    version_id = _shadow_of_active(env)
    held = _held(env)
    _session_evaluated(env, version_id, held.session_id)
    case = _open(env, held, "PROTECTIVE_HOLD")

    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("the shadow profile is broken")

    monkeypatch.setattr(shadow_module, "console", broken)
    updated = _record_call(env, case)
    assert updated.version == case.version + 1  # the evidence was recorded
    assert _case_rows(env) == []


def test_the_shadow_report_totals_agree_with_a_commit_racing_it(env: Env) -> None:  # noqa: F811
    """A case update committing while the report is read can't make the total and the
    per-subject counts disagree (#119): they come from one statement."""
    version_id = _shadow_of_active(env)
    _session_evaluated(env, version_id, uuid4())
    _case_evaluated(env, version_id, uuid4())
    raced = False

    def commit_a_case_update(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        """Right after the report's first read of the evaluations, before any other."""
        nonlocal raced
        if not raced and "shadow_evaluations" in statement:
            raced = True
            _case_evaluated(env, version_id, uuid4())

    with env.sessions() as s:
        event.listen(s.connection(), "after_cursor_execute", commit_a_case_update)
        report = shadow_report(s, version_id)
    assert raced
    assert sum(report["evaluations_by_subject"].values()) == report["evaluations"]
    assert report["agreeing"] == report["evaluations"]
