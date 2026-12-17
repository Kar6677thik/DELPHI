"""``POST /cases`` on a real database (docs/09 §1, docs/16, FR-NAV-01, #518): an investigator
opens an ACCOUNT_REVIEW by hand, with a reason."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from delphi.api.security import Principal, current_principal
from delphi.engine.prior import build_prior
from delphi.kb.loader import load_and_validate
from delphi.navigator.api import CaseType, case_profile
from delphi.navigator.reviews import complaint_candidates
from delphi.navigator.tables import cases, review_sweep_failures, trace_events
from delphi.platform.jobs import JobType, enqueue
from delphi.platform.tables import audit_log, outbox_events
from delphi.probes.registry import CLASSIFIER_NAMES

from .test_cases import BROWSER, KB_DIR, VIEWER, Env, env, writer  # noqa: F401 - fixtures
from .test_chase_liens import _account
from .test_complaint_reviews import _complaint, _expected_posterior, _score

REASON = "Three customers named this account at the branch today."


def _open(client: TestClient, account: UUID, reason: str = REASON, key: UUID | None = None) -> Any:
    return client.post(
        "/api/v1/cases",
        json={"account_id": str(account), "reason": reason},
        headers={"Idempotency-Key": str(key or uuid4()), **BROWSER},
    )


def _count(e: Env) -> int:
    with e.owner.connect() as conn:
        return int(conn.execute(select(func.count()).select_from(cases)).scalar_one())


def test_an_investigator_opens_a_review_with_a_reason(
    env: Env,  # noqa: F811 - the imported fixture
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, principal = writer
    account = _account(env, "DLPH", 0)
    _score(env, account, 0.4)  # type: ignore[arg-type]  # both Envs have an ``owner``
    with env.owner.begin() as conn:
        conn.execute(  # a sweep failed on it before (#290): settled by this open
            review_sweep_failures.insert().values(
                account_id=account,
                attempts=2,
                last_error="x",
                next_attempt_at=env.clock.now(),
                created_at=env.clock.now(),
                updated_at=env.clock.now(),
            )
        )
    key = uuid4()
    opened = _open(client, account, f"  {REASON} ", key)
    assert opened.status_code == 201, opened.text
    body = opened.json()
    assert opened.headers["ETag"] == f'"{body["version"]}"'
    assert (body["type"], body["protocol"], body["status"]) == (
        "ACCOUNT_REVIEW",
        "STANDARD",
        "OPEN",
    )
    assert body["subject_account_id"] == str(account) and body["evidence_records"] == []
    kb = load_and_validate(KB_DIR, CLASSIFIER_NAMES)
    profile = case_profile(kb, CaseType.ACCOUNT_REVIEW.value)
    prior = build_prior(profile, {"MULE": 0.4, "GENUINE": 0.6}, 0.0)
    for hypothesis, p in zip(profile.hypotheses, prior, strict=True):
        assert body["posterior"][hypothesis] == pytest.approx(float(p), abs=1e-6)
    assert body["prior_components"]["p_mule_source"] == "account_scores"
    with env.owner.connect() as conn:
        audit = conn.execute(select(audit_log).where(audit_log.c.action == "case.opened")).one()
        event = conn.execute(
            select(outbox_events).where(outbox_events.c.type == "case.opened")
        ).one()
        trace = conn.execute(
            select(trace_events).where(trace_events.c.case_id == UUID(body["id"]))
        ).one()
        assert conn.execute(select(review_sweep_failures)).all() == []
    assert (audit.actor_type, audit.actor_id) == ("USER", str(principal.user_id))
    assert audit.payload["reason"] == REASON
    assert "reason" not in event.payload
    assert (trace.type, trace.user_id) == ("CASE_OPENED", principal.user_id)

    replay = _open(client, account, f"  {REASON} ", key)
    assert replay.status_code == 201 and replay.json()["id"] == body["id"]
    assert _count(env) == 1


def test_an_unscored_account_gets_the_fallback_prior(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    body = _open(client, _account(env, "DLPH", 0)).json()
    components = body["prior_components"]
    assert (components["p_mule_source"], components["p_model"]["MULE"]) == ("fallback", 0.1)


def test_a_waiting_complaint_is_taken_over_with_its_evidence(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """A complaint the sweep has yet to open: it opens nothing for it once this review exists, so
    the review starts with the complaint's evidence, as the sweep's would (docs/09 §1)."""
    client, _ = writer
    named, older, later = (_account(env, "DLPH", i) for i in range(3))
    _complaint(env, named, minutes_ago=1)  # type: ignore[arg-type]  # as ``_score``
    _complaint(env, older, minutes_ago=31 * 24 * 60)  # type: ignore[arg-type]
    _complaint(env, later, minutes_ago=-5)  # type: ignore[arg-type]
    now = env.clock.now()

    def waiting() -> list[UUID]:
        with env.sessions() as s:
            found = complaint_candidates(s, now, since=now - timedelta(days=30), limit=10)
        return [account for account, _reported_at in found]

    assert waiting() == [named]
    opened = _open(client, named)
    assert opened.status_code == 201, opened.text
    body = opened.json()
    [record] = body["evidence_records"]
    assert (record["source_key"], record["outcome"]) == ("LINKED_COMPLAINTS", "ONE_OR_MORE")
    assert body["posterior"] == pytest.approx(_expected_posterior(0.1), abs=1e-6)
    assert body["status"] == "OPEN"  # the trigger's evidence is no investigator action
    assert opened.headers["ETag"] == f'"{body["version"]}"'
    assert waiting() == []
    for account in (older, later):  # past the lookback, and not reported yet
        assert _open(client, account).json()["evidence_records"] == []


def test_a_review_waits_for_a_demo_reset_to_end(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """The reset may delete the KB version the review is opened under; the failed insert would
    then claim that a review is already open."""
    client, _ = writer
    account = _account(env, "DLPH", 0)
    with env.sessions.begin() as session:
        enqueue(session, env.clock, JobType.DEMO_RESET, idempotency_key=f"reset-{uuid4()}")
    refused = _open(client, account)
    assert (refused.status_code, refused.json()["code"]) == (409, "INVALID_STATE_TRANSITION")
    assert "demo reset is in progress" in refused.json()["detail"]
    assert _count(env) == 0


def test_a_review_that_cannot_open_says_why(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    account = _account(env, "DLPH", 0)
    unknown = _open(client, uuid4())
    assert (unknown.status_code, unknown.json()["code"]) == (404, "NOT_FOUND")
    other_bank = _open(client, _account(env, "XBK1", 0))
    assert (other_bank.status_code, other_bank.json()["code"]) == (422, "VALIDATION_FAILED")
    assert "XBK1" in other_bank.json()["detail"]
    for reason in ("", "   "):
        assert _open(client, account, reason).status_code == 422
    assert _count(env) == 0
    assert _open(client, account).status_code == 201
    again = _open(client, account)
    assert (again.status_code, again.json()["code"]) == (409, "INVALID_STATE_TRANSITION")
    assert "already has an open review" in again.json()["detail"]
    assert _count(env) == 1


def test_a_viewer_cannot_open_a_review(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    client.app.dependency_overrides[current_principal] = lambda: VIEWER  # type: ignore[attr-defined]
    assert _open(client, _account(env, "DLPH", 0)).status_code == 403
    assert _count(env) == 0
