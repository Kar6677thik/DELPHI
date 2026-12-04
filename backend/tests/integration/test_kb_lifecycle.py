"""The typology shadow and promotion lifecycle on a real database (docs/07 §1, docs/11 §5–6,
docs/16 §2, FR-SCT-05/06/07, #119): a BACKTESTED draft enters shadow as a SHADOW KB version,
a second engineer promotes it once it has enough shadow evaluations (four-eyes, the shadow
minimum, the stale-parent rule), and a RETIRED version can be rolled back."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from delphi.api.security import Permission, Principal, current_principal
from delphi.kb.lifecycle import promote
from delphi.kb.store import KbStatus, active_version, get_version, insert_version
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.tables import audit_log
from delphi.scout.api import typology_drafts

from .test_cases import BROWSER, Env, _investigator, env, writer  # noqa: F401 - fixtures
from .test_scout_drafts import DRAFTS, VALID, _patch, candidate  # noqa: F401 - fixtures

KB = "/api/v1/kb/versions"
MINIMUM = 200  # kb/engine.yaml scout.shadow_min_sessions (not DEMO)


@pytest.fixture
def as_user(env: Env, writer: tuple[TestClient, Principal]) -> Callable[[], TestClient]:  # noqa: F811
    """A function that switches the client to a new real user with every permission."""
    client, _ = writer

    def switch() -> TestClient:
        user = _investigator(env)
        client.app.dependency_overrides[current_principal] = lambda: Principal(  # type: ignore[attr-defined]
            user.user_id, frozenset(Permission)
        )
        return client

    return switch


def _backtested(env: Env, client: TestClient, draft: UUID) -> None:  # noqa: F811
    """Edit the candidate into a valid DRAFT, then mark its revision backtested (the backtest
    job itself is #118's, tested there)."""
    saved = _patch(client, draft, VALID, '"1"')
    assert saved.status_code == 200, saved.text
    with env.owner.begin() as conn:
        conn.execute(
            text(
                "UPDATE delphi.typology_drafts SET status = 'BACKTESTED',"
                " backtested_revision = revision, backtest_report = '{}' WHERE id = :d"
            ),
            {"d": draft},
        )


def _evaluations(env: Env, version_id: int, n: int) -> None:  # noqa: F811
    with env.owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO delphi.shadow_evaluations (kb_version_id, subject_type, subject_id,"
                " posterior, decision, agrees, at)"
                " SELECT :v, 'GUARDIAN_SESSION', gen_random_uuid(), '{}', 'RELEASE', true, now()"
                " FROM generate_series(1, :n)"
            ),
            {"v": version_id, "n": n},
        )


def _post(client: TestClient, path: str, body: dict[str, Any] | None = None) -> Any:
    return client.post(path, json=body, headers=BROWSER)


def test_a_draft_goes_through_shadow_to_active_with_four_eyes(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    editor = as_user()
    _backtested(env, editor, candidate)
    shadowed = _post(editor, f"{DRAFTS}/{candidate}/shadow")
    assert shadowed.status_code == 200, shadowed.text
    draft = shadowed.json()
    assert draft["status"] == "IN_SHADOW" and draft["issues"] == []
    version_id = draft["shadow_kb_version_id"]
    shadow = editor.get(f"{KB}/{version_id}").json()
    assert shadow["status"] == "SHADOW" and shadow["parent_id"] == env.kb_version_id
    assert "APP_COLLECT_REFUND" in shadow["content"]["hypotheses"]

    # The editor may not approve their own change, even with every permission.
    own = _post(editor, f"{DRAFTS}/{candidate}/promote")
    assert own.status_code == 409 and own.json()["code"] == "FOUR_EYES_REQUIRED"
    approver = as_user()
    early = _post(approver, f"{DRAFTS}/{candidate}/promote")
    assert early.status_code == 409 and early.json()["code"] == "SHADOW_INSUFFICIENT"
    _evaluations(env, version_id, MINIMUM - 1)
    assert _post(approver, f"{DRAFTS}/{candidate}/promote").json()["code"] == "SHADOW_INSUFFICIENT"
    _evaluations(env, version_id, 1)

    promoted = _post(approver, f"{DRAFTS}/{candidate}/promote")
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["status"] == "PROMOTED"
    with env.sessions() as s:
        active = active_version(s)
        old = get_version(s, env.kb_version_id)
        actions = set(s.execute(select(audit_log.c.action)).scalars())
    assert active is not None and active.id == version_id
    assert active.approved_by is not None and old is not None
    assert old.status is KbStatus.RETIRED and old.retired_at is not None
    assert {"scout.draft.shadowed", "kb.version.promoted", "scout.draft.promoted"} <= actions
    again = _post(approver, f"{DRAFTS}/{candidate}/promote")
    assert again.status_code == 409 and again.json()["code"] == "INVALID_STATE_TRANSITION"

    # Rollback: KB v1 is ACTIVE again, with the reason; the promoted version is retired.
    assert _post(approver, f"{KB}/{env.kb_version_id}/rollback", {"reason": ""}).status_code == 422
    back = _post(approver, f"{KB}/{env.kb_version_id}/rollback", {"reason": "misattributions"})
    assert back.status_code == 200, back.text
    assert back.json()["status"] == "ACTIVE" and back.json()["rollback_reason"] == "misattributions"
    assert approver.get(f"{KB}/{version_id}").json()["status"] == "RETIRED"


def test_only_a_backtested_draft_enters_shadow_and_one_at_a_time(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    editor = as_user()
    early = _post(editor, f"{DRAFTS}/{candidate}/shadow")
    assert early.status_code == 409  # still a CANDIDATE
    _backtested(env, editor, candidate)
    with env.sessions.begin() as s:  # another version already in shadow
        active = active_version(s)
        assert active is not None
        insert_version(
            s, env.clock, active.kb, status=KbStatus.SHADOW, change_summary="x", parent_id=active.id
        )
    busy = _post(editor, f"{DRAFTS}/{candidate}/shadow")
    assert busy.status_code == 409 and "in shadow" in busy.json()["detail"]


def test_rejecting_a_draft_in_shadow_rejects_its_version(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    editor = as_user()
    _backtested(env, editor, candidate)
    version_id = _post(editor, f"{DRAFTS}/{candidate}/shadow").json()["shadow_kb_version_id"]
    # The version goes with its draft, not on its own.
    alone = _post(editor, f"{KB}/{version_id}/reject", {"reason": "no"})
    assert alone.status_code == 409
    rejected = _post(editor, f"{DRAFTS}/{candidate}/reject", {"reason": "too broad"})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "REJECTED"
    assert rejected.json()["rejected_reason"] == "too broad"
    assert editor.get(f"{KB}/{version_id}").json()["status"] == "REJECTED"
    with env.owner.connect() as conn:
        assert conn.execute(select(typology_drafts.c.status)).scalar_one() == "REJECTED"


def test_a_version_built_on_an_older_active_is_stale(env: Env) -> None:  # noqa: F811
    """docs/07 §1: promotion needs the version's parent to be the current ACTIVE."""
    approver = _investigator(env)
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        older = insert_version(
            s, env.clock, active.kb, status=KbStatus.RETIRED, change_summary="older"
        )
        stale = insert_version(
            s, env.clock, active.kb, status=KbStatus.SHADOW, change_summary="x", parent_id=older
        )
    _evaluations(env, stale, MINIMUM)
    with pytest.raises(DelphiError) as raised, env.sessions.begin() as s:
        promote(s, env.clock, stale, by=approver.user_id, demo=False)
    assert raised.value.code is ProblemCode.KB_STALE_PARENT


def test_a_candidate_is_not_promoted_directly_and_a_viewer_cannot_promote(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        cand = insert_version(
            s,
            env.clock,
            active.kb,
            status=KbStatus.CANDIDATE,
            change_summary="x",
            parent_id=active.id,
        )
    refused = _post(client, f"{KB}/{cand}/promote")  # an investigator: no `fde`
    assert refused.status_code == 403
    approver = _investigator(env)
    client.app.dependency_overrides[current_principal] = lambda: Principal(  # type: ignore[attr-defined]
        approver.user_id, frozenset(Permission)
    )
    direct = _post(client, f"{KB}/{cand}/promote")
    assert direct.status_code == 409 and direct.json()["code"] == "INVALID_STATE_TRANSITION"


def test_the_shadow_report_compares_the_shadow_with_active(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """docs/11 §5: agreement with ACTIVE, the disagreements, and what the new typology explains."""
    editor = as_user()
    assert editor.get(f"{DRAFTS}/{candidate}/shadow-report").status_code == 409  # not in shadow
    _backtested(env, editor, candidate)
    version_id = _post(editor, f"{DRAFTS}/{candidate}/shadow").json()["shadow_kb_version_id"]
    new = {"APP_COLLECT_REFUND": 0.7, "GENUINE": 0.3}
    old = {"APP_COLLECT_REFUND": 0.1, "GENUINE": 0.9}
    with env.owner.begin() as conn:
        for posterior, decision, agrees in (
            (new, "HOLD_FOR_REVIEW", False),
            (old, "RELEASE", True),
            (old, "RELEASE", True),
            (new, "PROTECTIVE_HOLD", True),
        ):
            conn.execute(
                text(
                    "INSERT INTO delphi.shadow_evaluations (kb_version_id, subject_type,"
                    " subject_id, posterior, decision, agrees, at)"
                    " VALUES (:v, 'GUARDIAN_SESSION', gen_random_uuid(), CAST(:p AS jsonb), :d,"
                    " :a, now())"
                ),
                {"v": version_id, "p": json.dumps(posterior), "d": decision, "a": agrees},
            )
    report = editor.get(f"{DRAFTS}/{candidate}/shadow-report")
    assert report.status_code == 200, report.text
    body = report.json()
    assert (body["evaluations"], body["agreeing"], body["agreement_rate"]) == (4, 3, 0.75)
    assert body["new_hypotheses"] == ["APP_COLLECT_REFUND"] and body["attributed_to_new"] == 2
    [disagreement] = body["disagreements"]
    assert disagreement["shadow_decision"] == "HOLD_FOR_REVIEW"
