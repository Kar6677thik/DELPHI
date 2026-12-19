"""Section 7 of the case DD pack: the liens and tickets of the subject's chase (docs/09 §7,
FR-NAV-11, #512), on a real database, through the API and the worker's chase job."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import timedelta
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from delphi.api.app import create_app
from delphi.api.security import Principal, current_principal
from delphi.chase.api import TracedOnly, subject_chases
from delphi.chase.tickets import ChaseRetraceJob
from delphi.guardian.api import case_trail
from delphi.navigator.api import (
    Disposition,
    dispose,
    get_case,
    refresh_chased_cases,
    refresh_dd_pack_complete,
)
from delphi.platform.accounts import PERMISSIONS, Role
from delphi.platform.db import migration_head
from delphi.platform.ddpack import NOT_APPLICABLE
from delphi.platform.jobs import JobContext
from delphi.platform.settings import Settings
from delphi.platform.wiring import Platform

from ._db import MIGRATIONS_DIR
from .test_case_ddpack import S1_AMOUNT_INR, _investigator, _s1_case
from .test_chase_liens import INR, _account, _pay, _post
from .test_guardian_service import Env, make_env

RATIONALE = "The customer asked for the payment to go through after a long call."


@pytest.fixture
def env(create_database: Callable[[], str]) -> Iterator[Env]:
    yield from make_env(create_database)


@pytest.fixture
def client(env: Env) -> TestClient:
    platform = Platform(
        settings=Settings(database_url="postgresql://unused/db", migrations_dir=MIGRATIONS_DIR),
        engine=env.owner,
        sessions=env.sessions,
        clock=env.clock,
        started_at=env.clock.now(),
        migration_head=migration_head(MIGRATIONS_DIR),
    )
    app = create_app(platform)
    principal = Principal(_investigator(env), PERMISSIONS[Role.INVESTIGATOR])
    app.dependency_overrides[current_principal] = lambda: principal
    return TestClient(app)


def _released_case(env: Env) -> tuple[UUID, UUID]:
    """S-1's case released by the investigator, so its payment is executed and can be chased:
    (the case, the payment). Its pack is complete: no evidence, no chase."""
    case_id = _s1_case(env)
    user = _investigator(env)
    with env.sessions() as s:
        case = get_case(s, case_id)
    assert case is not None and case.subject_payment_id is not None
    with env.owner.begin() as conn:
        conn.execute(
            text(
                "UPDATE bank.accounts SET balance_paise = 100000000 WHERE id ="
                " (SELECT payer_account_id FROM bank.payments WHERE id = :p)"
            ),
            {"p": case.subject_payment_id},
        )
    with env.sessions.begin() as s:
        dispose(
            s,
            env.clock,
            case_id,
            Disposition("RELEASE", 4, None, None, RATIONALE),
            expected_version=case.version,
            user_id=user,
        )
        refresh_dd_pack_complete(s, case_id, case_trail)
    env.clock.advance(timedelta(minutes=10))  # past the visibility lag
    return case_id, case.subject_payment_id


def _flag(env: Env, case_id: UUID) -> bool:
    with env.sessions() as s:
        case = get_case(s, case_id)
    assert case is not None
    return case.dd_pack_complete


def _case_events(env: Env, case_id: UUID) -> int:
    return env.count(
        "SELECT count(*) FROM delphi.outbox_events WHERE type = 'case.updated' AND entity_id = :c",
        c=str(case_id),
    )


def _pack(client: TestClient, case_id: UUID) -> tuple[bool, dict[str, Any]]:
    """(complete, section 7) as the API serves them."""
    body = client.get(f"/api/v1/cases/{case_id}/dd-pack").json()
    return body["complete"], next(s for s in body["sections"] if s["number"] == 7)


def _job(env: Env) -> dict[str, Any]:
    """A run of the worker's CHASE_RETRACE, wired as ``cli.worker_registry`` wires it."""
    job = ChaseRetraceJob(
        env.sessions,
        env.clock,
        lambda _s: lambda _t: None,  # no bank acknowledges: tickets expire
        tickets_per_run=200,
        retrace_batch=10,
        retrace_max_per_run=50,
        candidates=TracedOnly(),
        on_changed=partial(refresh_chased_cases, env.sessions, trail=case_trail),
    )
    ctx: Any = JobContext.__new__(JobContext)
    result = job(ctx)
    assert result is not None
    return dict(result)


def test_a_case_without_a_chase_keeps_the_section_not_applicable(
    env: Env, client: TestClient
) -> None:
    case_id, _ = _released_case(env)
    complete, section = _pack(client, case_id)
    assert complete and _flag(env, case_id)
    assert (section["required"], section["content"]) == (False, NOT_APPLICABLE)
    assert section["note"] == "No chase for this case's subject."


def test_a_chased_case_shows_its_liens_and_tickets(env: Env, client: TestClient) -> None:
    """Fails on the old code: the section said "not applicable" and the pack stayed complete."""
    case_id, payment = _released_case(env)
    with env.owner.connect() as conn:
        payee = conn.execute(
            text("SELECT payee_account_id FROM bank.payments WHERE id = :p"), {"p": payment}
        ).scalar_one()
    external = _account(env, "XBK1", 0)  # type: ignore[arg-type]
    onward = S1_AMOUNT_INR // 4
    with env.owner.begin() as conn:  # the mule sends a quarter of it on to another bank
        onward_id = uuid4()
        conn.execute(
            text(
                "INSERT INTO bank.payments (id, payer_account_id, payee_account_id, amount_paise,"
                " channel, initiated_at, status, origin, executed_at) VALUES (:i, :a, :b, :m,"
                " 'IMPS', :t, 'EXECUTED', 'SIM_LIVE', :t)"
            ),
            {"i": onward_id, "a": payee, "b": external, "m": onward * INR, "t": env.clock.now()},
        )
        for account, delta in ((payee, -onward * INR), (external, onward * INR)):
            conn.execute(
                text(
                    "WITH moved AS (UPDATE bank.accounts SET balance_paise = balance_paise + :d"
                    " WHERE id = :a RETURNING balance_paise) INSERT INTO bank.ledger_entries"
                    " (account_id, payment_id, delta_paise, balance_after_paise, at)"
                    " SELECT :a, :p, :d, balance_paise, :t FROM moved"
                ),
                {"d": delta, "a": account, "p": onward_id, "t": env.clock.now()},
            )
    env.clock.advance(timedelta(minutes=10))

    started = _post(client, "/chase/operations", {"payment_ids": [str(payment)]})
    assert started.status_code == 201, started.text
    op = started.json()
    complete, section = _pack(client, case_id)
    assert not complete and not _flag(env, case_id)  # recomputed when the chase started
    assert section["required"] and section["content"] is None
    assert section["note"] == "The chase is open and has no lien yet."

    approved = _post(
        client,
        f"/chase/operations/{op['id']}/liens",
        {"candidate_ids": [c["id"] for c in op["candidates"]]},
    )
    assert approved.status_code == 200, approved.text
    complete, section = _pack(client, case_id)
    assert complete and _flag(env, case_id)  # and when its liens were approved
    [chase] = section["content"]
    assert (chase["operation_id"], chase["status"]) == (op["id"], "OPEN")
    shown = {lien["account_id"]: lien for lien in chase["liens"]}
    for stored in approved.json()["liens"]:
        lien = shown.pop(stored["account_id"])
        assert lien["lien_id"] == stored["id"]
        assert lien["amount_paise"] == stored["amount_paise"] > 0
        assert lien["status"] == stored["status"]
        assert lien["recorded_reasons"].startswith("Traced ₹")
        if stored["account_id"] == str(external):
            assert (lien["status"], lien["ticket"]["status"]) == ("TICKET_SENT", "SENT_SIMULATED")
            assert lien["ticket"]["target_bank"] == "XBK1"
    assert not shown
    page = client.get(f"/api/v1/cases/{case_id}/dd-pack", params={"format": "html"})
    assert "recorded_reasons" in page.text and "SENT_SIMULATED" in page.text

    env.clock.advance(timedelta(hours=4))  # the ticket expires and the golden hour is over
    result = _job(env)
    assert (result["expired"], result["closed"]) == (1, 1)
    complete, section = _pack(client, case_id)
    assert complete and _flag(env, case_id)
    [chase] = section["content"]
    tickets = [lien["ticket"]["status"] for lien in chase["liens"] if lien["ticket"]]
    assert (chase["status"], tickets) == ("CLOSED", ["EXPIRED"])

    again = _post(client, "/chase/operations", {"payment_ids": [str(payment)]})
    assert again.status_code == 201, again.text
    complete, section = _pack(client, case_id)
    assert complete and _flag(env, case_id)  # a new chase does not hide what the first recorded
    assert [(c["status"], len(c["liens"])) for c in section["content"]] == [
        ("CLOSED", len(approved.json()["liens"])),
        ("OPEN", 0),
    ]


def test_a_chase_that_closes_without_a_lien_completes_the_pack(
    env: Env, client: TestClient
) -> None:
    case_id, payment = _released_case(env)
    told = _case_events(env, case_id)
    op = _post(client, "/chase/operations", {"payment_ids": [str(payment)]}).json()
    assert not _flag(env, case_id)
    assert _case_events(env, case_id) == told + 1  # an open Case Console reads the flag again
    env.clock.advance(timedelta(hours=4))
    assert _job(env)["closed"] == 1
    assert _case_events(env, case_id) == told + 2
    complete, section = _pack(client, case_id)
    assert complete and _flag(env, case_id)  # the worker's close recomputed it
    [chase] = section["content"]
    assert (chase["operation_id"], chase["status"], chase["liens"]) == (op["id"], "CLOSED", [])


def test_an_account_review_shows_only_its_accounts_liens(env: Env, client: TestClient) -> None:
    victim = _account(env, "DLPH", 300_000, customer=True)  # type: ignore[arg-type]
    mule, other = (_account(env, "DLPH", 0) for _ in range(2))  # type: ignore[arg-type]
    source = _pay(env, victim, mule, 200_000, minutes=40)  # type: ignore[arg-type]
    _pay(env, mule, other, 50_000, minutes=30)  # type: ignore[arg-type]
    op = _post(client, "/chase/operations", {"payment_ids": [str(source)]}).json()
    with env.sessions() as s:  # traced, but no lien yet: no chase of this account
        assert subject_chases(s, payment_id=None, account_id=mule) == []
    _post(
        client,
        f"/chase/operations/{op['id']}/liens",
        {"candidate_ids": [c["id"] for c in op["candidates"]]},
    )
    with env.sessions() as s:
        [chase] = subject_chases(s, payment_id=None, account_id=mule)
        assert [lien["account_id"] for lien in chase["liens"]] == [str(mule)]
        assert subject_chases(s, payment_id=None, account_id=victim) == []
        [whole] = subject_chases(s, payment_id=source, account_id=None)
    assert {lien["account_id"] for lien in whole["liens"]} == {str(mule), str(other)}
