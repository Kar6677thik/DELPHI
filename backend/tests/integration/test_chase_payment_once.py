"""A payment is in at most one OPEN chase (#559, docs/10 §1): a start from payment ids, a case or
a complaint is refused while any payment it would chase is in one, the whole start when only
some are, until that chase is closed; two starts at once over one payment make one chase."""

from __future__ import annotations

import threading
import time
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from delphi.api.security import Principal
from delphi.platform.locks import PAYMENT_CHASE_LOCK_CLASS

from ._db import LOCK_WAIT_S, OWN_DATABASE
from .test_cases import RATIONALE, T0, Env, _dispose, env, writer  # noqa: F401 - pytest fixtures
from .test_chase_complaint_once import _lock_timeout, _operations
from .test_chase_from_case import _funded_case
from .test_chase_liens import _account, _pay, _post


def _payment(e: Env) -> UUID:
    """A victim's executed payment to a mule."""
    victim = _account(e, "DLPH", 300_000, customer=True)
    return _pay(e, victim, _account(e, "DLPH", 0), 100_000, minutes=40)


def _complaint_about(e: Env, payment: UUID) -> UUID:
    """The payer's complaint naming ``payment``."""
    complaint = uuid4()
    with e.owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO bank.complaints (id, reported_at, victim_customer_id, channel,"
                " category, payment_ids, counterparty_account_ids)"
                " SELECT :i, :t, a.customer_id, 'BRANCH', 'INVESTMENT_SCAM', ARRAY[p.id],"
                " ARRAY[p.payee_account_id] FROM bank.payments p"
                " JOIN bank.accounts a ON a.id = p.payer_account_id WHERE p.id = :p"
            ),
            {"i": complaint, "t": T0 - timedelta(minutes=30), "p": payment},
        )
    return complaint


def _refused(reply: Any, *named: object) -> None:
    assert reply.status_code == 409, reply.text
    assert reply.json()["code"] == "INVALID_STATE_TRANSITION"
    for thing in named:
        assert str(thing) in reply.json()["detail"]


def _hold(conn: Any, payment: UUID) -> None:
    """Take the payment's lock, as a start in progress holds it."""
    conn.execute(
        select(func.pg_advisory_xact_lock(PAYMENT_CHASE_LOCK_CLASS, func.hashtext(str(payment))))
    )


def _waiting(conn: Any) -> int:
    """Starts queued on a payment's lock."""
    return int(
        conn.execute(
            text(
                f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE}"
                " AND locktype = 'advisory' AND NOT granted AND classid = :k"
            ),
            {"k": PAYMENT_CHASE_LOCK_CLASS},
        ).scalar_one()
    )


def test_a_payment_has_one_open_chase(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """Refused from payment ids and from a complaint over the payment, with any new key; once the
    chase is closed, the payment can be chased again."""
    client, _ = writer
    payment = _payment(env)
    first = _post(client, "/chase/operations", {"payment_ids": [str(payment)]})
    assert first.status_code == 201, first.text
    chase = first.json()["id"]
    _refused(_post(client, "/chase/operations", {"payment_ids": [str(payment)]}), chase, payment)
    complaint = _complaint_about(env, payment)
    _refused(_post(client, "/chase/operations", {"complaint_id": str(complaint)}), chase, payment)
    assert _operations(env) == 1
    assert _post(client, f"/chase/operations/{chase}/close", {}).status_code == 200
    # Once it is closed, the payment can be chased again, here from the complaint.
    again = _post(client, "/chase/operations", {"complaint_id": str(complaint)})
    assert again.status_code == 201, again.text
    # And the complaint's chase holds the payment in turn.
    _refused(
        _post(client, "/chase/operations", {"payment_ids": [str(payment)]}),
        again.json()["id"],
        payment,
    )
    assert _operations(env) == 2


def test_a_case_whose_payment_is_chased_cannot_start_another(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """Two investigators starting from the same released case (#519): the second is refused."""
    client, _ = writer
    case = _funded_case(env)
    body = {"decision": "RELEASE", "confidence": 4, "override_rationale": RATIONALE}
    assert _dispose(client, case, body).status_code == 200
    env.clock.advance(timedelta(minutes=1))  # docs/10 §2: past the visibility lag
    first = _post(client, "/chase/operations", {"case_id": str(case.id)})
    assert first.status_code == 201, first.text
    second = _post(client, "/chase/operations", {"case_id": str(case.id)})
    _refused(second, first.json()["id"], case.subject_payment_id)
    by_id = _post(client, "/chase/operations", {"payment_ids": [str(case.subject_payment_id)]})
    _refused(by_id, first.json()["id"])
    assert _operations(env) == 1


def test_a_start_with_some_payments_already_chased_is_refused_whole(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """docs/10 §1: not narrowed to the payments no chase holds yet."""
    client, _ = writer
    chased, free = _payment(env), _payment(env)
    first = _post(client, "/chase/operations", {"payment_ids": [str(chased)]})
    assert first.status_code == 201, first.text
    both = _post(client, "/chase/operations", {"payment_ids": [str(free), str(chased)]})
    _refused(both, first.json()["id"], chased)
    assert str(free) not in both.json()["detail"]  # only the payment that is chased is named
    assert _operations(env) == 1
    alone = _post(client, "/chase/operations", {"payment_ids": [str(free)]})
    assert alone.status_code == 201, alone.text


def test_two_starts_at_once_over_one_payment_make_one_chase(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """Both starts wait on the payment's lock; once it is free, one makes the chase and the other
    finds it and is refused."""
    client, _ = writer
    _lock_timeout(client, 60_000)  # longer than the holder takes: here both starts must wait
    payment = _payment(env)
    replies: list[Any] = []

    def start() -> None:
        replies.append(_post(client, "/chase/operations", {"payment_ids": [str(payment)]}))

    with env.owner.connect() as holder, holder.begin():
        _hold(holder, payment)
        starts = [threading.Thread(target=start) for _ in range(2)]
        for thread in starts:
            thread.start()
        deadline = time.monotonic() + LOCK_WAIT_S
        while _waiting(holder) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _waiting(holder) == 2  # both wait for the payment's lock
    for thread in starts:
        thread.join(timeout=60)
    assert sorted(r.status_code for r in replies) == [201, 409]
    assert _operations(env) == 1


def test_a_start_behind_another_over_its_payment_gives_up_after_its_lock_timeout(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """The payment's lock is waited for under the same bound as the complaint's (#442 review)."""
    client, _ = writer
    _lock_timeout(client, 1_500)
    payment = _payment(env)
    replies: list[Any] = []
    with env.owner.connect() as holder, holder.begin():
        _hold(holder, payment)
        start = threading.Thread(
            target=lambda: replies.append(
                _post(client, "/chase/operations", {"payment_ids": [str(payment)]})
            )
        )
        start.start()
        deadline = time.monotonic() + LOCK_WAIT_S
        while not _waiting(holder) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _waiting(holder) == 1  # queued on the lock itself, not merely slow to start
        start.join(timeout=10)
        assert not start.is_alive()  # it answered while the lock is still held
    _refused(replies[0], payment)
    assert replies[0].headers["Retry-After"] == "2"
    assert _operations(env) == 0
