"""Chase operations and liens over HTTP on a real database (docs/10 §5, docs/16 "Chase", #113):
an operation traces the reported money and stores its candidates, and **no lien exists until an
investigator calls the approve endpoint** (FR-CHS-04). An internal lien is placed at once for the
taint still traced (≤ the balance, FR-CHS-05); an external one sends a CFCFRMS ticket."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from delphi.api.security import Principal, current_principal
from delphi.chase.api import cfcfrms_tickets, liens

from .test_cases import BROWSER, T0, VIEWER, Env, env, writer  # noqa: F401 - pytest fixtures

INR = 100


def _account(e: Env, bank_code: str, balance_inr: int, *, customer: bool = False) -> UUID:
    account, owner = uuid4(), uuid4() if customer else None
    with e.owner.begin() as conn:
        if owner is not None:
            conn.execute(
                text(
                    "INSERT INTO bank.customers (id, display_name, age, language, is_vulnerable,"
                    " segment, income_band, consent_call_status, home_city)"
                    " VALUES (:c, 'CUST', 70, 'te', true, 'RETAIL', 'MID', true, 'Vijayawada')"
                ),
                {"c": owner},
            )
        conn.execute(
            text(
                "INSERT INTO bank.accounts (id, customer_id, bank_code, opened_at, kyc_level,"
                " status, balance_paise) VALUES (:a, :c, :b, :t, 'FULL', 'ACTIVE', :m)"
            ),
            {
                "a": account,
                "c": owner,
                "b": bank_code,
                "t": T0 - timedelta(days=400),
                "m": balance_inr * INR,
            },
        )
    return account


def _pay(
    e: Env, payer: UUID, payee: UUID, amount_inr: int, minutes: int, channel: str = "IMPS"
) -> UUID:
    """An executed payment with both ledger entries, ``minutes`` before now."""
    payment, at = uuid4(), T0 - timedelta(minutes=minutes)
    with e.owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO bank.payments (id, payer_account_id, payee_account_id, amount_paise,"
                " channel, initiated_at, status, origin, executed_at)"
                " VALUES (:p, :a, :b, :m, :c, :t, 'EXECUTED', 'SIM_LIVE', :t)"
            ),
            {"p": payment, "a": payer, "b": payee, "m": amount_inr * INR, "c": channel, "t": at},
        )
        for account, delta in ((payer, -amount_inr * INR), (payee, amount_inr * INR)):
            conn.execute(
                text("UPDATE bank.accounts SET balance_paise = balance_paise + :d WHERE id = :a"),
                {"d": delta, "a": account},
            )
            conn.execute(
                text(
                    "INSERT INTO bank.ledger_entries (account_id, payment_id, delta_paise,"
                    " balance_after_paise, at) SELECT :a, :p, :d, balance_paise, :t"
                    " FROM bank.accounts WHERE id = :a"
                ),
                {"a": account, "p": payment, "d": delta, "t": at},
            )
    return payment


def _scam(e: Env) -> tuple[UUID, UUID, UUID]:
    """A victim pays ₹2,00,000 to an internal mule, which sends ₹1,20,000 on to an external
    one. Returns (the source payment, the internal mule, the external mule)."""
    victim = _account(e, "DLPH", 300_000, customer=True)
    internal = _account(e, "DLPH", 0)
    external = _account(e, "XBK1", 0)
    source = _pay(e, victim, internal, 200_000, minutes=40)
    _pay(e, internal, external, 120_000, minutes=30)
    return source, internal, external


def _post(client: TestClient, path: str, body: dict[str, Any]) -> Any:
    headers = {"Idempotency-Key": str(uuid4()), **BROWSER}
    return client.post(f"/api/v1{path}", json=body, headers=headers)


def _liens(e: Env) -> int:
    with e.owner.connect() as conn:
        return int(conn.execute(select(func.count()).select_from(liens)).scalar_one())


def test_no_lien_without_the_approve_call(
    env: Env,  # noqa: F811 - the imported fixture
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, principal = writer
    source, internal, external = _scam(env)
    created = _post(client, "/chase/operations", {"payment_ids": [str(source)]})
    assert created.status_code == 201, created.text
    op = created.json()
    assert op["reported_loss_paise"] == 200_000 * INR
    taint = {c["account_id"]: c["taint_paise"] for c in op["candidates"]}
    assert taint == {str(internal): 80_000 * INR, str(external): 120_000 * INR}
    assert op["liens"] == [] and _liens(env) == 0  # tracing alone places nothing
    assert op["max_liens_per_round"] == 10  # KB v1 `chase.max_liens_per_round`, for the screen

    # A VIEWER cannot approve (docs/10 §5 step 1).
    client.app.dependency_overrides[current_principal] = lambda: VIEWER  # type: ignore[attr-defined]
    ids = [c["id"] for c in op["candidates"]]
    assert (
        _post(client, f"/chase/operations/{op['id']}/liens", {"candidate_ids": ids}).status_code
        == 403
    )
    assert _liens(env) == 0

    client.app.dependency_overrides[current_principal] = lambda: principal  # type: ignore[attr-defined]
    approved = _post(client, f"/chase/operations/{op['id']}/liens", {"candidate_ids": ids})
    assert approved.status_code == 200, approved.text
    by_account = {lien["account_id"]: lien for lien in approved.json()["liens"]}
    placed = by_account[str(internal)]
    assert placed["status"] == "PLACED" and placed["amount_paise"] == 80_000 * INR
    assert placed["approved_by"] == str(principal.user_id)
    assert placed["review_due_at"] is not None and placed["evidence_refs"]
    assert "Traced ₹80,000.00" in placed["recorded_reasons"]
    ticketed = by_account[str(external)]
    assert ticketed["status"] == "TICKET_SENT" and ticketed["amount_paise"] == 120_000 * INR
    [ticket] = approved.json()["tickets"]
    assert ticket["status"] == "SENT_SIMULATED" and ticket["target_bank"] == "XBK1"
    with env.owner.connect() as conn:
        assert conn.execute(select(func.count()).select_from(cfcfrms_tickets)).scalar_one() == 1

    again = _post(client, f"/chase/operations/{op['id']}/liens", {"candidate_ids": ids[:1]})
    assert again.status_code == 409  # one lien per candidate


def test_the_view_draws_the_traced_graph(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """docs/10 §7 (#115): the accounts the taint reached, by hop, with their bank and taint now,
    and the payments that carried it: the reported one, then the onward transfer."""
    client, _ = writer
    source, internal, external = _scam(env)
    created = _post(client, "/chase/operations", {"payment_ids": [str(source)]}).json()
    fetched = client.get(f"/api/v1/chase/operations/{created['id']}", headers=BROWSER).json()
    for op in (created, fetched):
        nodes = {n["account_id"]: n for n in op["graph"]["nodes"]}
        assert [n["hop"] for n in op["graph"]["nodes"]] == [0, 1, 2]
        mule, onward = nodes[str(internal)], nodes[str(external)]
        assert (mule["hop"], mule["bank_code"], mule["internal"]) == (1, "DLPH", True)
        assert mule["taint_now_paise"] == 80_000 * INR
        assert (onward["hop"], onward["bank_code"], onward["internal"]) == (2, "XBK1", False)
        assert onward["taint_now_paise"] == 120_000 * INR
        reported, carried = op["graph"]["edges"]
        assert reported["payment_id"] == str(source) and reported["reported"]
        assert reported["to_account_id"] == str(internal)
        assert reported["taint_paise"] == 200_000 * INR
        assert (carried["from_account_id"], carried["to_account_id"]) == (
            str(internal),
            str(external),
        )
        assert carried["taint_paise"] == 120_000 * INR
        assert not carried["reported"] and not carried["in_flight"]
        banks = {c["account_id"]: c["bank_code"] for c in op["candidates"]}
        assert banks == {str(internal): "DLPH", str(external): "XBK1"}


def test_a_reported_payment_is_drawn_once_and_not_as_an_onward_transfer(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """#377 review: both payments of a chain are reported. The tracer carries taint through the
    second, but it is one reported edge, and the feed's onward transfers do not hold it."""
    client, _ = writer
    source, internal, external = _scam(env)
    with env.owner.connect() as conn:
        onward = conn.execute(
            text("SELECT id FROM bank.payments WHERE payer_account_id = :a"), {"a": internal}
        ).scalar_one()
    op = _post(client, "/chase/operations", {"payment_ids": [str(source), str(onward)]}).json()
    edges = op["graph"]["edges"]
    assert sorted(e["payment_id"] for e in edges) == sorted([str(source), str(onward)])
    assert all(e["reported"] for e in edges)
    hops = {n["account_id"]: n["hop"] for n in op["graph"]["nodes"]}
    assert {str(internal), str(external)} <= set(hops)
    # The mule in the middle is a reported payer too, but not the victim (#378 review).
    assert hops[str(internal)] == 1
    assert [h for h in hops.values() if h == 0] == [0]


def test_a_reported_cash_out_has_no_payee_unless_the_trace_holds_taint_there(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """#377 review, #383, docs/10 §7: a cashed-out payment's payee is null, as for an onward
    one, unless the trace still holds its taint there as a candidate: the graph shows every
    candidate."""
    client, _ = writer
    victim = _account(env, "DLPH", 100_000, customer=True)
    held_op = ""
    for amount_inr, held in ((30_000, True), (100, False)):  # ₹100: under the trace floor
        cash = _account(env, "DLPH", 0)
        source = _pay(env, victim, cash, amount_inr, minutes=20, channel="CASH_OUT")
        op = _post(client, "/chase/operations", {"payment_ids": [str(source)]}).json()
        if held:
            held_op = op["id"]
        [edge] = op["graph"]["edges"]
        assert edge["payment_id"] == str(source) and edge["reported"]
        nodes = {n["account_id"] for n in op["graph"]["nodes"]}
        candidates = {c["account_id"] for c in op["candidates"]}
        assert candidates <= nodes
        assert (str(cash) in candidates) is held
        assert edge["to_account_id"] == (str(cash) if held else None)
        assert (str(cash) in nodes) is held
    # A re-trace that no longer reaches the payee keeps its candidate row at zero (for a lien
    # that names it): that row is no destination for the cash-out (#377 review).
    with env.owner.begin() as conn:
        conn.execute(
            text("UPDATE delphi.chase_candidates SET taint_paise = 0 WHERE operation_id = :o"),
            {"o": held_op},
        )
    view = client.get(f"/api/v1/chase/operations/{held_op}", headers=BROWSER).json()
    [edge] = view["graph"]["edges"]
    assert edge["to_account_id"] is None


def test_every_reported_payer_is_drawn_after_a_reported_cash_out(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """#378 review: V→A is a reported cash-out that leaves A no taint, and A→B is reported
    too. A is a paid payer, so not the victim, and has no payee hop from the cash-out; it is
    still drawn, at hop 1, so both edges have their ends."""
    client, _ = writer
    victim = _account(env, "DLPH", 10_000, customer=True)
    middle, onward = _account(env, "DLPH", 0), _account(env, "XBK1", 0)
    cashed = _pay(env, victim, middle, 1_000, minutes=30, channel="CASH_OUT")
    moved = _pay(env, middle, onward, 1_000, minutes=20)
    op = _post(client, "/chase/operations", {"payment_ids": [str(cashed), str(moved)]}).json()
    hops = {n["account_id"]: n["hop"] for n in op["graph"]["nodes"]}
    assert hops[str(middle)] == 1
    for edge in op["graph"]["edges"]:
        assert edge["from_account_id"] in hops
        assert edge["to_account_id"] is None or edge["to_account_id"] in hops


def test_a_reported_cycle_keeps_its_victim_at_hop_0(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """#377 review: V→A then A→V, both reported. Each is paid by the other, but V paid first, so
    V is the victim (hop 0) and A, paid before it paid, is hop 1."""
    client, _ = writer
    victim = _account(env, "DLPH", 10_000, customer=True)
    mule = _account(env, "DLPH", 0)
    out = _pay(env, victim, mule, 2_000, minutes=30)
    back = _pay(env, mule, victim, 1_000, minutes=20)
    op = _post(client, "/chase/operations", {"payment_ids": [str(out), str(back)]}).json()
    hops = {n["account_id"]: n["hop"] for n in op["graph"]["nodes"]}
    assert hops[str(victim)] == 0
    assert hops[str(mule)] == 1


def test_the_amount_is_recomputed_at_approval(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """The mule moved the money on between the trace and the approval: the lien follows the
    taint still there, and a drained account fails (docs/10 §5 steps 2–3)."""
    client, _ = writer
    source, internal, _external = _scam(env)
    op = _post(client, "/chase/operations", {"payment_ids": [str(source)]}).json()
    candidate = next(c for c in op["candidates"] if c["account_id"] == str(internal))
    cash = _account(env, "DLPH", 0)
    _pay(env, internal, cash, 80_000, minutes=1)  # drained before the approval
    approved = _post(
        client, f"/chase/operations/{op['id']}/liens", {"candidate_ids": [candidate["id"]]}
    ).json()
    [lien] = approved["liens"]
    assert lien["status"] == "FAILED_FUNDS_MOVED" and lien["amount_paise"] == 0


def test_an_operation_needs_executed_money(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    response = _post(client, "/chase/operations", {"payment_ids": [str(uuid4())]})
    assert response.status_code == 422
    assert _post(client, "/chase/operations", {}).status_code == 422


def test_liens_from_two_operations_stay_within_the_balance(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """FR-CHS-05 across operations (#250 review): two operations trace the same ₹40,000 to a
    mule holding ₹40,000 (one closed with its lien still PLACED, then a new one over the same
    payment: a payment is in one OPEN chase at most, #559). Each alone would lien
    min(taint, balance) = ₹40,000, ₹80,000 in all; the second gets only what the first left,
    nothing here."""
    client, _ = writer
    mule = _account(env, "DLPH", 0)
    source = _pay(env, _account(env, "DLPH", 100_000, customer=True), mule, 40_000, minutes=50)
    placed = []
    for _ in range(2):
        op = _post(client, "/chase/operations", {"payment_ids": [str(source)]}).json()
        [candidate] = [c for c in op["candidates"] if c["account_id"] == str(mule)]
        view = _post(
            client, f"/chase/operations/{op['id']}/liens", {"candidate_ids": [candidate["id"]]}
        )
        assert view.status_code == 200, view.text
        assert view.headers["ETag"] == f'"{view.json()["version"]}"'
        [lien] = view.json()["liens"]
        placed.append((lien["status"], lien["amount_paise"]))
        assert _post(client, f"/chase/operations/{op['id']}/close", {}).status_code == 200
    assert placed == [("PLACED", 40_000 * INR), ("FAILED_FUNDS_MOVED", 0)]


def test_the_chases_are_listed_newest_first(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """`GET /chase/operations` (docs/16, #529): newest first, keyset-paged, by status."""
    client, principal = writer
    path = "/api/v1/chase/operations"
    assert client.get(path).json() == {"items": [], "next_cursor": None}
    started = []
    for _ in range(3):
        source, _internal, _external = _scam(env)
        op = _post(client, "/chase/operations", {"payment_ids": [str(source)]})
        assert op.status_code == 201, op.text
        started.append(op.json())
        env.clock.advance(timedelta(minutes=1))
    oldest, middle, newest = started
    assert _post(client, f"/chase/operations/{middle['id']}/close", {}).status_code == 200

    first = client.get(path, params={"limit": 2}).json()
    assert [i["id"] for i in first["items"]] == [newest["id"], middle["id"]]
    rest = client.get(path, params={"limit": 2, "cursor": first["next_cursor"]}).json()
    assert [i["id"] for i in rest["items"]] == [oldest["id"]] and rest["next_cursor"] is None
    item = first["items"][0]
    assert (item["status"], item["created_by"]) == ("OPEN", str(principal.user_id))
    for field in ("complaint_id", "reported_loss_paise", "golden_hour_ends_at", "version"):
        assert item[field] == newest[field]

    def ids(**params: Any) -> list[str]:
        return [i["id"] for i in client.get(path, params=params).json()["items"]]

    assert ids(status="OPEN") == [newest["id"], oldest["id"]]
    assert ids(status="CLOSED") == [middle["id"]]
    assert client.get(path, params={"status": "LOST"}).status_code == 422
    bad = client.get(path, params={"cursor": "nonsense"})
    assert (bad.status_code, bad.json()["code"]) == (422, "VALIDATION_FAILED")
