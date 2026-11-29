"""Bad request input is a 422, never a 500 (docs/16 §1, #321): an `If-Match` that `isdigit()`
accepts but `int()` does not, and hand-made keyset cursors, on every route that reads them."""

from __future__ import annotations

import base64
import json
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from delphi.platform.accounts import Role

from .test_rbac import clients  # noqa: F401 - the signed-in clients, one per role

LIST_ROUTES = [
    "/api/v1/cases",
    "/api/v1/guardian/sessions",
    "/api/v1/campaigns",
    "/api/v1/scout/queue",
    "/api/v1/scout/clusters",
    "/api/v1/kb/versions",
    "/api/v1/jobs",
    "/api/v1/question-bank/variants",
]


def _cursor(value: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


BAD_CURSORS = {
    "an integer id": _cursor(
        {"s": "sla_due_at", "at": "2026-11-29T06:00:00+00:00", "r": 1, "id": 1}
    ),
    "a huge rank": _cursor({"s": "expected_loss", "at": 10**400, "r": 10**400, "id": str(uuid4())}),
    "not an object": _cursor([1, 2, 3]),
    "deep nesting": base64.urlsafe_b64encode(b"[" * 900).decode(),
    "too long": "A" * 5000,
    "not base64": "~~~",
}


@pytest.mark.parametrize("route", LIST_ROUTES)
@pytest.mark.parametrize("why", sorted(BAD_CURSORS))
def test_a_hand_made_cursor_is_a_422(
    clients: dict[Role | None, TestClient],  # noqa: F811 - the imported fixture
    route: str,
    why: str,
) -> None:
    response = clients[Role.ADMIN].get(route, params={"cursor": BAD_CURSORS[why]})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


def test_the_expected_loss_order_refuses_a_huge_number(
    clients: dict[Role | None, TestClient],  # noqa: F811
) -> None:
    cursor = _cursor({"s": "expected_loss", "at": 10**400, "id": str(uuid4())})
    response = clients[Role.ADMIN].get(
        "/api/v1/cases", params={"cursor": cursor, "sort": "expected_loss"}
    )
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("suffix", ["!!!!", "!" * 1024])
def test_jobs_rejects_a_valid_cursor_with_invalid_characters(
    clients: dict[Role | None, TestClient],  # noqa: F811
    suffix: str,
) -> None:
    cursor = base64.urlsafe_b64encode(uuid4().bytes).decode().rstrip("=")
    response = clients[Role.ADMIN].get("/api/v1/jobs", params={"cursor": cursor + suffix})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


# Each edit with its smallest valid body: the If-Match is what fails.
EDITS = [
    ("PATCH", "/api/v1/admin/users/{id}", {"display_name": "Someone"}),
    ("POST", "/api/v1/cases/{id}/disposition", {"decision": "RELEASE", "confidence": 3}),
    ("PATCH", "/api/v1/typology-drafts/{id}", {}),
]
BAD_ETAGS = {
    "superscript two": "²".encode("latin-1"),
    "5000 digits": ('"' + "9" * 5000 + '"').encode(),
    "past a bigint": ('"' + "9" * 19 + '"').encode(),
}


@pytest.mark.parametrize(("method", "path", "body"), EDITS)
@pytest.mark.parametrize("why", sorted(BAD_ETAGS))
def test_a_malformed_if_match_is_a_422(
    clients: dict[Role | None, TestClient],  # noqa: F811
    method: str,
    path: str,
    body: dict[str, Any],
    why: str,
) -> None:
    response = clients[Role.ADMIN].request(
        method,
        path.replace("{id}", str(uuid4())),
        json=body,
        headers={"If-Match": BAD_ETAGS[why], "Idempotency-Key": str(uuid4())},  # type: ignore[dict-item]
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
