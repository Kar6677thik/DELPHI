"""Promoting a learning run's CANDIDATE straight to ACTIVE (docs/12 §2, docs/07 §1, #120, #366):
the held-out log-loss guard, its override reason, the stale-parent rule (checked first), the
open-mass check, races, and other CANDIDATEs still going through shadow."""

from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update

from delphi.api.security import Permission, Principal, current_principal
from delphi.kb.lifecycle import activate_candidate
from delphi.kb.store import (
    KbStatus,
    active_version,
    get_version,
    insert_version,
    kb_versions,
)
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.locks import KB_LIFECYCLE_LOCK_KEY
from delphi.platform.tables import audit_log

from ._db import OWN_DATABASE
from .test_cases import BROWSER, Env, _investigator, env, writer  # noqa: F401 - fixtures
from .test_learning_run import _labelled, _run

KB = "/api/v1/kb/versions"


@pytest.fixture
def client(writer: tuple[TestClient, Principal]) -> TestClient:  # noqa: F811
    """The writer's client as an engineer (`fde`: promotion, docs/19 §3)."""
    test_client, principal = writer
    test_client.app.dependency_overrides[current_principal] = lambda: Principal(  # type: ignore[attr-defined]
        principal.user_id, frozenset(Permission)
    )
    return test_client


def _promote(client: TestClient, version_id: int, reason: str | None = None) -> Any:
    body = None if reason is None else {"override_reason": reason}
    return client.post(f"{KB}/{version_id}/promote", json=body, headers=BROWSER)


def _promotion_audit(env: Env, version_id: int) -> dict[str, Any]:  # noqa: F811
    a = audit_log.c
    with env.owner.connect() as conn:
        payload: dict[str, Any] = conn.execute(
            select(a.payload).where(
                a.action == "kb.version.promoted", a.entity_id == str(version_id)
            )
        ).scalar_one()
    return payload


def _status(env: Env, version_id: int) -> KbStatus:  # noqa: F811
    with env.sessions() as s:
        version = get_version(s, version_id)
    assert version is not None
    return version.status


def test_a_better_candidate_is_promoted_straight_to_active(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    for m in range(10):
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    run = _run(env)
    losses = run["held_out_log_loss"]
    assert losses["candidate"] < losses["parent"]
    with env.sessions() as s:
        parent = active_version(s)
    assert parent is not None
    answer = _promote(client, run["candidate_kb_version_id"])
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "ACTIVE"
    assert _status(env, parent.id) is KbStatus.RETIRED
    audit = _promotion_audit(env, run["candidate_kb_version_id"])
    assert audit["from"] == "CANDIDATE" and audit["retired"] == parent.id
    assert audit["learning_run_id"] == run["learning_run_id"]
    assert audit["override_reason"] is None


def test_a_worse_candidate_needs_an_override_reason(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    """Eight genuine customers on a call with a known contact teach the candidate that; the two
    held out were not on a call, so the candidate explains them worse than ACTIVE does."""
    for m in range(8):
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    for m in (8, 9):
        _labelled(env, m, "NOT_ON_CALL")
    run = _run(env)
    losses = run["held_out_log_loss"]
    assert losses["candidate"] - losses["parent"] > 0.02
    version_id = run["candidate_kb_version_id"]
    refused = _promote(client, version_id)
    assert refused.status_code == 409 and refused.json()["code"] == "LEARNING_GUARD"
    assert "nats worse" in refused.json()["detail"]
    assert _promote(client, version_id, "   ").json()["code"] == "LEARNING_GUARD"
    assert _status(env, version_id) is KbStatus.CANDIDATE

    answer = _promote(client, version_id, "Investigator labels on these two are disputed.")
    assert answer.status_code == 200, answer.text
    audit = _promotion_audit(env, version_id)
    assert audit["override_reason"] == "Investigator labels on these two are disputed."
    assert audit["held_out_log_loss"] == losses


def test_a_candidate_with_nothing_held_out_needs_a_reason(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    for m in range(2):  # 20% of 2 holds nothing out
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    run = _run(env)
    assert run["held_out"] == 0
    refused = _promote(client, run["candidate_kb_version_id"])
    assert refused.status_code == 409 and refused.json()["code"] == "LEARNING_GUARD"
    assert "held nothing out" in refused.json()["detail"]
    assert _promote(client, run["candidate_kb_version_id"], "A small first run.").status_code == 200


def test_a_candidate_left_behind_by_a_promotion_is_stale(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    for m in range(10):
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    first = _run(env)["candidate_kb_version_id"]
    second = _run(env)["candidate_kb_version_id"]  # built on the first, parent ACTIVE
    assert _promote(client, second, "It carries the first run's learning.").status_code == 200
    stale = _promote(client, first, "Any reason.")
    assert stale.status_code == 409 and stale.json()["code"] == "KB_STALE_PARENT"


def test_any_other_candidate_still_goes_through_shadow(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        manual = insert_version(
            s,
            env.clock,
            active.kb,
            status=KbStatus.CANDIDATE,
            change_summary="a manual edit",
            parent_id=active.id,
        )
    answer = _promote(client, manual, "Please.")
    assert answer.status_code == 409 and answer.json()["code"] == "INVALID_STATE_TRANSITION"


def test_a_learning_candidate_in_shadow_is_promoted_on_its_shadow_evidence(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    """Once in shadow, the log-loss guard no longer applies: the shadow minimum does."""
    for m in range(10):
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    version_id = _run(env)["candidate_kb_version_id"]
    with env.sessions.begin() as s:
        s.execute(
            update(kb_versions)
            .where(kb_versions.c.id == version_id)
            .values(status=KbStatus.SHADOW.value)
        )
    answer = _promote(client, version_id, "Any reason.")
    assert answer.status_code == 409 and answer.json()["code"] == "SHADOW_INSUFFICIENT"
    assert _status(env, version_id) is KbStatus.SHADOW


def _set_losses(env: Env, version_id: int, parent: float | None, candidate: float | None) -> None:  # noqa: F811
    """Set the run's held-out losses, keeping how many subjects it held out."""
    with env.owner.begin() as conn:
        conn.execute(
            text(
                "UPDATE delphi.learning_runs SET report = jsonb_set(report,"
                " '{held_out_log_loss}', CAST(:losses AS jsonb))"
                " WHERE candidate_kb_version_id = :v"
            ),
            {"v": version_id, "losses": json.dumps({"parent": parent, "candidate": candidate})},
        )


def _candidates(env: Env, runs: int = 1) -> list[int]:  # noqa: F811
    for m in range(10):
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    return [_run(env)["candidate_kb_version_id"] for _ in range(runs)]


def test_exactly_the_limit_passes_and_a_reason_given_anyway_is_recorded(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    [version_id] = _candidates(env)
    _set_losses(env, version_id, 0.5, 0.52)  # worse by exactly 0.02 nats
    answer = _promote(client, version_id, "  Reviewed the diff with the team.  ")
    assert answer.status_code == 200, answer.text
    audit = _promotion_audit(env, version_id)
    assert audit["override_reason"] == "Reviewed the diff with the team."
    assert audit["held_out_log_loss"] == {"parent": 0.5, "candidate": 0.52}


@pytest.mark.parametrize(("parent", "candidate"), [(None, None), (0.4, None), (None, 0.4)])
def test_an_unscored_hold_out_needs_a_reason_even_with_subjects_held_out(
    env: Env,  # noqa: F811
    client: TestClient,
    parent: float | None,
    candidate: float | None,
) -> None:
    """Held-out payment cases are not scored: a run can hold subjects out and score none."""
    for m in range(10):
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    run = _run(env)
    assert run["held_out"] > 0
    version_id = run["candidate_kb_version_id"]
    _set_losses(env, version_id, parent, candidate)
    refused = _promote(client, version_id)
    assert refused.status_code == 409 and refused.json()["code"] == "LEARNING_GUARD"
    assert "scored no held-out subject" in refused.json()["detail"]
    assert _promote(client, version_id, "Only payment cases were held out.").status_code == 200


def test_an_engineer_permission_is_needed(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    [version_id] = _candidates(env)
    investigator, _ = writer  # the writer fixture's principal: an investigator, no `fde`
    refused = _promote(investigator, version_id, "Any reason.")
    assert refused.status_code == 403
    assert _status(env, version_id) is KbStatus.CANDIDATE


def test_a_stale_candidate_is_refused_as_stale_before_the_guard(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    """#366: a stale candidate that also scores worse is told it is stale, not asked for a
    reason it could never use."""
    first, second = _candidates(env, runs=2)
    _set_losses(env, first, 0.3, 0.9)
    assert _promote(client, second, "It carries the first run's learning.").status_code == 200
    stale = _promote(client, first)
    assert stale.status_code == 409 and stale.json()["code"] == "KB_STALE_PARENT"


def test_promoting_the_older_candidate_leaves_the_newer_one_stale(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    older, newer = _candidates(env, runs=2)  # both built with KB v1 ACTIVE
    answer = _promote(client, older, "Promote the first run only.")
    assert answer.status_code == 200, answer.text
    assert _status(env, older) is KbStatus.ACTIVE
    stale = _promote(client, newer, "Any reason.")
    assert stale.status_code == 409 and stale.json()["code"] == "KB_STALE_PARENT"
    assert _status(env, newer) is KbStatus.CANDIDATE


def _lifecycle_waiters(env: Env) -> int:  # noqa: F811
    with env.owner.connect() as conn:
        waiting: int = conn.execute(
            text(
                f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE} AND locktype = 'advisory'"
                " AND objid = :k AND NOT granted"
            ),
            {"k": KB_LIFECYCLE_LOCK_KEY},
        ).scalar_one()
    return waiting


def test_two_promotions_at_once_promote_once(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    """Both wait on the lifecycle lock; the first promotes, the second finds it ACTIVE."""
    [version_id] = _candidates(env)
    results: list[Any] = []
    racers = [
        threading.Thread(target=lambda c=c: results.append(_promote(c, version_id, "Promote it.")))
        for c in (client, TestClient(client.app))
    ]
    with env.owner.begin() as conn:
        conn.execute(select(func.pg_advisory_xact_lock(KB_LIFECYCLE_LOCK_KEY)))
        for racer in racers:
            racer.start()
        deadline = time.monotonic() + 10
        while _lifecycle_waiters(env) < len(racers) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _lifecycle_waiters(env) == len(racers), "the promotions did not both wait"
    for racer in racers:
        racer.join(10)
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409], [r.text for r in results]
    [refused] = [r for r in results if r.status_code == 409]
    assert refused.json()["code"] == "INVALID_STATE_TRANSITION"
    a = audit_log.c
    with env.owner.connect() as conn:
        promoted = conn.execute(
            select(func.count()).where(
                a.action == "kb.version.promoted", a.entity_id == str(version_id)
            )
        ).scalar_one()
    assert promoted == 1


def test_activate_candidate_refuses_an_open_mass_sum_over_the_limit(
    env: Env,  # noqa: F811
) -> None:
    """The check every promotion runs (docs/06 §11, #366): under sensing models that cover only
    GENUINE, all four typologies are KB-only (0.5 each). ACTIVE is not retired."""
    [version_id] = _candidates(env)
    approver = _investigator(env)
    with pytest.raises(DelphiError) as raised, env.sessions.begin() as s:
        activate_candidate(
            s,
            env.clock,
            version_id,
            by=approver.user_id,
            audit={},
            model_hypotheses={"GUARDIAN_PAYMENT": {"GENUINE"}},
        )
    assert raised.value.code is ProblemCode.KB_VALIDATION_FAILED
    assert "GUARDIAN_PAYMENT" in raised.value.detail
    assert _status(env, version_id) is KbStatus.CANDIDATE
    assert _status(env, env.kb_version_id) is KbStatus.ACTIVE


def test_the_runs_are_listed_newest_first(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    """`GET /learning/runs` (docs/16, #520): a page of summaries, without the reports' rows."""
    path = "/api/v1/learning/runs"
    assert client.get(path).json() == {"items": [], "next_cursor": None}
    empty = _run(env)  # nothing to learn: no candidate, no losses
    env.clock.advance(timedelta(minutes=1))
    for m in range(10):
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    learned = _run(env)
    env.clock.advance(timedelta(minutes=1))
    last = _run(env)  # learns from the two subjects the run before held out

    first = client.get(path, params={"limit": 2})
    assert first.status_code == 200, first.text
    page = first.json()
    assert [i["id"] for i in page["items"]] == [last["learning_run_id"], learned["learning_run_id"]]
    rest = client.get(path, params={"limit": 2, "cursor": page["next_cursor"]}).json()
    assert [i["id"] for i in rest["items"]] == [empty["learning_run_id"]]
    assert rest["next_cursor"] is None

    item = page["items"][1]
    assert "report" not in item and "rows" not in item
    for key in ("subjects", "observations", "held_out", "rows_changed", "held_out_log_loss"):
        assert item[key] == learned[key]
    assert item["candidate_kb_version_id"] == learned["candidate_kb_version_id"]
    assert item["candidate_status"] == "CANDIDATE"
    nothing = rest["items"][0]
    assert nothing["candidate_kb_version_id"] is None and nothing["candidate_status"] is None
    assert nothing["held_out_log_loss"] == {"parent": None, "candidate": None}

    # The status is the candidate's now, not as the run left it.
    assert _promote(client, learned["candidate_kb_version_id"]).status_code == 200
    assert client.get(path).json()["items"][1]["candidate_status"] == "ACTIVE"
    bad = client.get(path, params={"cursor": "nonsense"})
    assert (bad.status_code, bad.json()["code"]) == (422, "VALIDATION_FAILED")
