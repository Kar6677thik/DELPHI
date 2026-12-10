"""How the chase routes read the graph (#380, #384, #397): never in a write's transaction, and in
one snapshot with the rest of the view. And the chase writes stay out of a demo reset's way
(#393)."""

from __future__ import annotations

import threading
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update

from delphi.api.security import Principal
from delphi.chase.api import chase_operations, operation_graph
from delphi.platform.jobs import JobType, enqueue
from delphi.platform.locks import CHASE_WRITE_LOCK_KEY
from delphi.platform.tables import idempotency_keys

from ._db import pending_on_advisory_lock
from .test_cases import BROWSER, Env, env, writer  # noqa: F401 - pytest fixtures
from .test_chase_liens import _post, _scam

PATH = "/api/v1/chase/operations"


def _status(e: Env, operation_id: str) -> str:
    with e.owner.connect() as conn:
        found = conn.execute(
            select(chase_operations.c.status).where(chase_operations.c.id == UUID(operation_id))
        )
        return str(found.scalar_one())


def test_a_close_commits_before_the_graph_is_read(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#397: the graph is read after the write commits, so drawing it never holds the write's
    transaction open, and a failure to draw it can't roll the close back."""
    client, _ = writer
    source, _internal, _external = _scam(env)
    op = _post(client, "/chase/operations", {"payment_ids": [str(source)]}).json()
    seen: list[str] = []

    def spy(session: Any, operation_id: UUID, payments: list[UUID]) -> Any:
        seen.append(_status(env, str(operation_id)))  # what another connection sees
        return operation_graph(session, operation_id, payments)

    monkeypatch.setattr("delphi.api.routers.chase.operation_graph", spy)
    closed = _post(client, f"/chase/operations/{op['id']}/close", {})
    assert closed.status_code == 200, closed.text
    assert seen == ["CLOSED"]
    assert closed.json()["graph"]["nodes"]  # the reply still carries the graph
    assert closed.headers["ETag"] == f'"{closed.json()["version"]}"'


def test_a_write_stores_its_reply_without_the_graph(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """#397: the idempotent reply is stored without the graph; a replay reads it afresh."""
    client, _ = writer
    source, _internal, _external = _scam(env)
    key = str(uuid4())
    body = {"payment_ids": [str(source)]}
    headers = {"Idempotency-Key": key, **BROWSER}
    first = client.post(PATH, json=body, headers=headers)
    assert first.status_code == 201, first.text
    with env.owner.connect() as conn:
        stored = conn.execute(
            select(idempotency_keys.c.response_body).where(idempotency_keys.c.key == UUID(key))
        ).scalar_one()
    assert "graph" not in stored
    replay = client.post(PATH, json=body, headers=headers)
    assert replay.status_code == 201
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert replay.json() == first.json()


def test_a_replay_of_a_reply_stored_before_the_graph_gets_it(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """#384: a reply stored before #377 has no graph and no candidate bank. A retry across the
    upgrade gets both, as a fresh reply would."""
    client, _ = writer
    source, _internal, _external = _scam(env)
    key = str(uuid4())
    body = {"payment_ids": [str(source)]}
    headers = {"Idempotency-Key": key, **BROWSER}
    first = client.post(PATH, json=body, headers=headers).json()
    where = idempotency_keys.c.key == UUID(key)
    with env.owner.begin() as conn:
        stored = conn.execute(select(idempotency_keys.c.response_body).where(where)).scalar_one()
        for candidate in stored["candidates"]:
            del candidate["bank_code"]
        conn.execute(update(idempotency_keys).where(where).values(response_body=stored))
    replay = client.post(PATH, json=body, headers=headers)
    assert replay.status_code == 201
    assert replay.json() == first


def test_a_read_sees_the_graph_and_the_candidates_in_one_snapshot(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#380: a re-trace that commits between the view's reads can't give nodes whose taint
    disagrees with the candidates'. Here it commits after the candidates are read."""
    client, _ = writer
    source, internal, _external = _scam(env)
    op = _post(client, "/chase/operations", {"payment_ids": [str(source)]}).json()

    def retrace_meanwhile(session: Any, operation_id: UUID, payments: list[UUID]) -> Any:
        with env.owner.begin() as conn:
            conn.execute(
                text(
                    "UPDATE delphi.chase_candidates SET taint_paise = 1"
                    " WHERE operation_id = :o AND account_id = :a"
                ),
                {"o": operation_id, "a": internal},
            )
        return operation_graph(session, operation_id, payments)

    monkeypatch.setattr("delphi.api.routers.chase.operation_graph", retrace_meanwhile)
    view = client.get(f"{PATH}/{op['id']}", headers=BROWSER).json()
    taint = {c["account_id"]: c["taint_paise"] for c in view["candidates"]}
    drawn = {n["account_id"]: n["taint_now_paise"] for n in view["graph"]["nodes"]}
    assert drawn[str(internal)] == taint[str(internal)] != 1


def test_a_chase_write_waits_for_no_demo_reset(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """#393: a reset holds its table locks (here `chase_candidates`, as it takes them in name
    order) while a create writes `chase_operations` first: the two would deadlock. With a reset
    queued or running, the create answers 409 before it writes anything."""
    client, _ = writer
    source, _internal, _external = _scam(env)
    with env.sessions.begin() as session:
        enqueue(session, env.clock, JobType.DEMO_RESET, idempotency_key=f"reset-{uuid4()}")
    replies: list[Any] = []
    with env.owner.connect() as reset, reset.begin():
        reset.execute(text("LOCK TABLE delphi.chase_candidates IN EXCLUSIVE MODE"))
        create = threading.Thread(
            target=lambda: replies.append(
                _post(client, "/chase/operations", {"payment_ids": [str(source)]})
            )
        )
        create.start()
        create.join(timeout=10)
        answered = bool(replies)  # before the reset let go of its locks
    create.join()
    assert answered
    assert replies[0].status_code == 409, replies[0].text
    assert replies[0].json()["code"] == "INVALID_STATE_TRANSITION"
    with env.owner.connect() as conn:
        assert conn.execute(select(func.count()).select_from(chase_operations)).scalar_one() == 0


def test_a_chase_write_waits_for_a_reset_that_holds_its_lock(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """#393 (#437 review): the reset takes lock 66 before its table locks. A create that starts
    meanwhile waits for it, before writing anything, and runs once the reset has committed."""
    client, _ = writer
    source, _internal, _external = _scam(env)
    replies: list[Any] = []
    with env.owner.connect() as reset, reset.begin():
        reset.execute(select(func.pg_advisory_xact_lock(CHASE_WRITE_LOCK_KEY)))
        create = threading.Thread(
            target=lambda: replies.append(
                _post(client, "/chase/operations", {"payment_ids": [str(source)]})
            )
        )
        create.start()
        # Waiting on lock 66 itself, not merely not done yet.
        waited = pending_on_advisory_lock(env.owner, CHASE_WRITE_LOCK_KEY, "ShareLock")
        waited = waited and not replies
    create.join(timeout=30)
    assert waited
    assert replies[0].status_code == 201, replies[0].text
