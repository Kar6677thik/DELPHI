"""A chase started by hand from a case (docs/10 §1 "Manual", #519): only a disposed RELEASE case
whose payment was executed starts one; the server refuses any other case with a 409."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from delphi.api.security import Principal
from delphi.navigator.api import CaseRecord

from .test_cases import (
    BROWSER,
    RATIONALE,
    _dispose,
    _held_case,
    env,  # noqa: F401 - pytest fixture
    writer,  # noqa: F401 - pytest fixture
)
from .test_guardian_store import Env


def _start(client: TestClient, body: dict[str, Any]) -> Any:
    headers = {"Idempotency-Key": str(uuid4()), **BROWSER}
    return client.post("/api/v1/chase/operations", json=body, headers=headers)


def _funded_case(env: Env) -> CaseRecord:  # noqa: F811
    case = _held_case(env)
    with env.owner.begin() as conn:  # the payer can fund a release
        conn.execute(
            text(
                "UPDATE bank.accounts SET balance_paise = 100000000 WHERE id ="
                " (SELECT payer_account_id FROM bank.payments WHERE id = :p)"
            ),
            {"p": case.subject_payment_id},
        )
    return case


def test_a_released_case_whose_payment_executed_starts_a_chase(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    case = _funded_case(env)
    held = client.get(f"/api/v1/cases/{case.id}").json()
    assert held["subject_payment_status"] == "HELD"
    early = _start(client, {"case_id": str(case.id)})  # not disposed yet
    assert (early.status_code, early.json()["code"]) == (409, "INVALID_STATE_TRANSITION")

    body = {"decision": "RELEASE", "confidence": 4, "override_rationale": RATIONALE}
    assert _dispose(client, case, body).status_code == 200
    released = client.get(f"/api/v1/cases/{case.id}").json()
    assert released["subject_payment_status"] == "EXECUTED"
    # docs/10 §1–2: right after the release the payment is not visible to Chase yet, so a start
    # is a 422 for now, though the button shows (#554 review).
    now = _start(client, {"case_id": str(case.id)})
    assert (now.status_code, now.json()["code"]) == (422, "VALIDATION_FAILED")
    env.clock.advance(timedelta(minutes=1))  # docs/10 §2: Chase sees what executed before now

    started = _start(client, {"case_id": str(case.id)})
    assert started.status_code == 201, started.json()
    chase = started.json()
    assert chase["source_payment_ids"] == [str(case.subject_payment_id)]
    assert chase["complaint_id"] is None and chase["status"] == "OPEN"
    with env.owner.begin() as conn:  # the audit entry names the case it came from
        payload = conn.execute(
            text(
                "SELECT payload FROM delphi.audit_log"
                " WHERE action = 'chase.operation.created' AND entity_id = :id"
            ),
            {"id": chase["id"]},
        ).scalar_one()
    assert payload == {"complaint_id": None, "case_id": str(case.id)}


def test_a_confirmed_case_cannot_start_a_chase(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """Its payment was cancelled when it was confirmed (docs/05 §3): no money left."""
    client, _ = writer
    case = _funded_case(env)
    body = {
        "decision": "CONFIRM_FRAUD",
        "confidence": 4,
        "typology": "APP_DIGITAL_ARREST",
        "override_rationale": RATIONALE,
    }
    assert _dispose(client, case, body).status_code == 200, "disposed"
    detail = client.get(f"/api/v1/cases/{case.id}").json()
    assert detail["subject_payment_status"] == "CANCELLED"
    refused = _start(client, {"case_id": str(case.id)})
    assert (refused.status_code, refused.json()["code"]) == (409, "INVALID_STATE_TRANSITION")
    assert "only a disposed RELEASE case" in refused.json()["detail"]


def test_a_released_case_whose_payment_did_not_execute_cannot_start_a_chase(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    case = _funded_case(env)
    body = {"decision": "RELEASE", "confidence": 4, "override_rationale": RATIONALE}
    assert _dispose(client, case, body).status_code == 200
    with env.owner.begin() as conn:  # released, but not executed (yet)
        conn.execute(
            text("UPDATE bank.payments SET status = 'RELEASED' WHERE id = :p"),
            {"p": case.subject_payment_id},
        )
    refused = _start(client, {"case_id": str(case.id)})
    assert (refused.status_code, refused.json()["code"]) == (409, "INVALID_STATE_TRANSITION")


@pytest.mark.parametrize("extra", [{"payment_ids": [str(uuid4())]}, {"complaint_id": str(uuid4())}])
def test_a_case_id_comes_alone_and_names_a_case(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
    extra: dict[str, Any],
) -> None:
    client, _ = writer
    missing = _start(client, {"case_id": str(uuid4())})
    assert (missing.status_code, missing.json()["code"]) == (404, "NOT_FOUND")
    both = _start(client, {"case_id": str(uuid4()), **extra})
    assert (both.status_code, both.json()["code"]) == (422, "VALIDATION_FAILED")
