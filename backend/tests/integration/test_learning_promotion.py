"""Promoting a learning run's CANDIDATE straight to ACTIVE (docs/12 §2, docs/07 §1, #120): the
held-out log-loss guard, its override reason, the stale-parent rule, and other CANDIDATEs still
going through shadow."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from delphi.api.security import Permission, Principal, current_principal
from delphi.kb.store import (
    KbStatus,
    active_version,
    get_version,
    insert_version,
    kb_versions,
)
from delphi.platform.tables import audit_log

from .test_cases import BROWSER, Env, env, writer  # noqa: F401 - fixtures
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
