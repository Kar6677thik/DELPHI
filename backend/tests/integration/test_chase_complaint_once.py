"""A complaint has at most one OPEN chase (#408, docs/10 §1): a second start, from any client or
key, is refused until the first is closed, and two starts at once can't both get through. A
start waits behind another for at most ``chase_start_lock_timeout_ms``, then answers 409."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from delphi.api.security import Principal
from delphi.chase.api import chase_operations
from delphi.platform.locks import COMPLAINT_CHASE_LOCK_CLASS

from ._db import OWN_DATABASE
from .test_cases import T0, Env, env, writer  # noqa: F401 - pytest fixtures
from .test_chase_liens import _account, _pay, _post


def _complaint(e: Env) -> UUID:
    """A victim's complaint about one executed payment to a mule."""
    victim = _account(e, "DLPH", 300_000, customer=True)
    mule = _account(e, "DLPH", 0)
    payment = _pay(e, victim, mule, 200_000, minutes=40)
    complaint = uuid4()
    with e.owner.begin() as conn:
        customer = conn.execute(
            text("SELECT customer_id FROM bank.accounts WHERE id = :a"), {"a": victim}
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO bank.complaints (id, reported_at, victim_customer_id, channel,"
                " category, payment_ids, counterparty_account_ids)"
                " VALUES (:i, :t, :v, 'BRANCH', 'INVESTMENT_SCAM', ARRAY[:p]::uuid[],"
                " ARRAY[:m]::uuid[])"
            ),
            {
                "i": complaint,
                "t": T0 - timedelta(minutes=30),
                "v": customer,
                "p": payment,
                "m": mule,
            },
        )
    return complaint


def _lock_timeout(client: TestClient, ms: int) -> None:
    """The api's ``chase_start_lock_timeout_ms``, for this test's app."""
    state = client.app.state  # type: ignore[attr-defined]
    settings = state.platform.settings.model_copy(update={"chase_start_lock_timeout_ms": ms})
    state.platform = replace(state.platform, settings=settings)


def _hold(conn: Any, complaint: UUID) -> None:
    """Take the complaint's lock, as a start in progress holds it."""
    conn.execute(
        select(
            func.pg_advisory_xact_lock(COMPLAINT_CHASE_LOCK_CLASS, func.hashtext(str(complaint)))
        )
    )


def _waiting(conn: Any) -> int:
    """Starts queued on a complaint's lock."""
    return int(
        conn.execute(
            text(
                f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE}"
                " AND locktype = 'advisory' AND NOT granted"
                " AND classid = :k"
            ),
            {"k": COMPLAINT_CHASE_LOCK_CLASS},
        ).scalar_one()
    )


def _operations(e: Env) -> int:
    with e.owner.connect() as conn:
        return int(conn.execute(select(func.count()).select_from(chase_operations)).scalar_one())


def test_a_complaint_has_one_open_chase(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    complaint = _complaint(env)
    first = _post(client, "/chase/operations", {"complaint_id": str(complaint)})
    assert first.status_code == 201, first.text
    again = _post(client, "/chase/operations", {"complaint_id": str(complaint)})  # a new key
    assert again.status_code == 409, again.text
    assert again.json()["code"] == "INVALID_STATE_TRANSITION"
    assert first.json()["id"] in again.json()["detail"]
    assert _operations(env) == 1
    closed = _post(client, f"/chase/operations/{first.json()['id']}/close", {})
    assert closed.status_code == 200, closed.text
    # Once it is closed, the complaint can be chased again.
    assert _post(client, "/chase/operations", {"complaint_id": str(complaint)}).status_code == 201


def test_two_starts_at_once_make_one_chase(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """Both starts wait on the complaint's lock; once it is free, one makes the chase and the
    other finds it and is refused."""
    client, _ = writer
    _lock_timeout(client, 60_000)  # longer than the holder takes: here both starts must wait
    complaint = _complaint(env)
    replies: list[Any] = []

    def start() -> None:
        replies.append(_post(client, "/chase/operations", {"complaint_id": str(complaint)}))

    with env.owner.connect() as holder, holder.begin():
        holder.execute(
            select(
                func.pg_advisory_xact_lock(
                    COMPLAINT_CHASE_LOCK_CLASS, func.hashtext(str(complaint))
                )
            )
        )
        starts = [threading.Thread(target=start) for _ in range(2)]
        for thread in starts:
            thread.start()
        waiting = 0
        for _ in range(200):
            waiting = holder.execute(
                text(
                    f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE}"
                    " AND locktype = 'advisory' AND NOT granted"
                    " AND classid = :k"
                ),
                {"k": COMPLAINT_CHASE_LOCK_CLASS},
            ).scalar_one()
            if waiting == 2:
                break
            threading.Event().wait(0.05)
        assert waiting == 2  # both wait for the complaint's lock
    for thread in starts:
        thread.join(timeout=60)
    assert sorted(r.status_code for r in replies) == [201, 409]
    assert _operations(env) == 1


def test_a_start_behind_another_gives_up_after_its_lock_timeout(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """#408 (#442 review): starts waiting behind one that traces would hold the pool's
    connections. A start queues on the complaint's lock for at most its lock timeout, then
    answers a retryable 409 and lets go of its connection, while the other still holds it."""
    client, _ = writer
    _lock_timeout(client, 1_500)
    complaint = _complaint(env)
    replies: list[Any] = []
    with env.owner.connect() as holder, holder.begin():
        _hold(holder, complaint)
        start = threading.Thread(
            target=lambda: replies.append(
                _post(client, "/chase/operations", {"complaint_id": str(complaint)})
            )
        )
        start.start()
        deadline = time.monotonic() + 10
        while not _waiting(holder) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _waiting(holder) == 1  # queued on the lock itself, not merely slow to start
        start.join(timeout=10)
        assert not start.is_alive()  # it answered while the lock is still held
        assert _waiting(holder) == 0  # and nothing is left waiting on it
    reply = replies[0]
    assert reply.status_code == 409, reply.text
    assert reply.json()["code"] == "INVALID_STATE_TRANSITION"
    assert reply.headers["Retry-After"] == "2"
    assert _operations(env) == 0
