"""The database holds "one OPEN chase per complaint" too (#449, docs/10 §1, migration 0033): a
second OPEN row fails its partial unique, a start that loses the race to a pod without #442's
lock gets the api's own 409, and the migration first closes the duplicates a database holds."""

from __future__ import annotations

import threading
import time
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError

from delphi.api.security import Principal
from delphi.chase.operations import ONE_OPEN_CHASE_INDEX

from ._db import LOCK_WAIT_S, OWN_DATABASE, downgrade, upgrade
from .test_cases import Env, env, writer  # noqa: F401 - pytest fixtures
from .test_chase_complaint_once import _complaint
from .test_chase_liens import _post

COPY = """
INSERT INTO delphi.chase_operations (id, complaint_id, source_payment_ids, status, reported_at,
  reported_loss_paise, kb_version_id, golden_hour_ends_at, last_traced_at, metrics, created_by,
  created_at, version)
SELECT :new, complaint_id, source_payment_ids, :status, reported_at, reported_loss_paise,
  kb_version_id, golden_hour_ends_at, last_traced_at, metrics, created_by,
  created_at + make_interval(mins => :shift), 1
FROM delphi.chase_operations WHERE id = :of
"""


def _copy(conn: Connection, of: UUID, *, status: str = "OPEN", shift_min: int = 1) -> UUID:
    """Another chase of the same complaint, as a pod without #442's check would commit it."""
    new = uuid4()
    conn.execute(text(COPY), {"new": new, "status": status, "shift": shift_min, "of": of})
    return new


def _start(client: TestClient, complaint: UUID) -> UUID:
    reply = _post(client, "/chase/operations", {"complaint_id": str(complaint)})
    assert reply.status_code == 201, reply.text
    return UUID(reply.json()["id"])


def _status(env: Env, op: UUID) -> tuple[str, int]:  # noqa: F811
    with env.owner.connect() as conn:
        row = conn.execute(
            text("SELECT status, version FROM delphi.chase_operations WHERE id = :i"), {"i": op}
        ).one()
    return row.status, row.version


def test_the_database_refuses_a_second_open_chase(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    first = _start(client, _complaint(env))
    with pytest.raises(IntegrityError, match=ONE_OPEN_CHASE_INDEX), env.owner.begin() as conn:
        _copy(conn, first)
    with env.owner.begin() as conn:  # a CLOSED one is not limited
        _copy(conn, first, status="CLOSED")


def test_a_start_that_loses_to_a_pod_without_the_lock_gets_the_same_409(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """An old pod (before #442) inserts an OPEN chase without the complaint's lock. A current
    start doesn't see it uncommitted, traces, and its insert waits on the index; once the old
    pod commits, the insert fails and the start answers 409 naming that chase."""
    client, _ = writer
    complaint = _complaint(env)
    first = _start(client, complaint)
    assert _post(client, f"/chase/operations/{first}/close", {}).status_code == 200
    replies: list[Any] = []
    with env.owner.connect() as old_pod, old_pod.begin():
        theirs = _copy(old_pod, first)
        start = threading.Thread(
            target=lambda: replies.append(
                _post(client, "/chase/operations", {"complaint_id": str(complaint)})
            )
        )
        start.start()
        waiting = 0
        deadline = time.monotonic() + LOCK_WAIT_S
        while not waiting and time.monotonic() < deadline:
            with env.owner.connect() as probe:
                waiting = probe.execute(
                    text(
                        f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE}"
                        " AND locktype = 'transactionid' AND NOT granted"
                    )
                ).scalar_one()
            time.sleep(0.02)
        assert waiting  # the start's insert waits for the old pod's row
    start.join(timeout=30)
    reply = replies[0]
    assert reply.status_code == 409, reply.text
    assert reply.json()["code"] == "INVALID_STATE_TRANSITION"
    assert str(theirs) in reply.json()["detail"]


def test_the_migration_closes_all_but_the_oldest_open_chase(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    url = env.owner.url.render_as_string(hide_password=False)
    started = _start(client, _complaint(env))
    single = _start(client, _complaint(env))  # another complaint's only chase
    downgrade(url, "0032")
    with env.owner.begin() as conn:
        oldest = _copy(conn, started, shift_min=-1)
        newest = _copy(conn, started, shift_min=1)
    upgrade(url)
    assert _status(env, oldest) == ("OPEN", 1)
    assert _status(env, single) == ("OPEN", 1)
    for closed in (started, newest):
        assert _status(env, closed)[0] == "CLOSED"
    with env.owner.connect() as conn:
        audited = conn.execute(
            text(
                "SELECT entity_id FROM delphi.audit_log WHERE action = 'chase.operation.closed'"
                " AND payload->>'reason' = 'DUPLICATE_OPEN'"
            )
        ).scalars()
        assert set(audited) == {str(started), str(newest)}
        published = conn.execute(
            text(
                "SELECT entity_id FROM delphi.outbox_events WHERE type = 'chase.updated'"
                " AND entity_id IN (:a, :b)"
            ),
            {"a": str(started), "b": str(newest)},
        ).scalars()
        assert set(published) == {str(started), str(newest)}
        valid = conn.execute(
            text(
                "SELECT indisvalid AND indisunique FROM pg_index"
                " WHERE indexrelid = 'delphi.chase_operations_one_open_idx'::regclass"
            )
        ).scalar_one()
        assert valid
    with pytest.raises(IntegrityError, match=ONE_OPEN_CHASE_INDEX), env.owner.begin() as conn:
        _copy(conn, oldest)
