"""Chase in the evaluation harness (docs/22 §4, docs/10), on hand-built micro-streams."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from delphi.chase.ledger import to_us
from delphi.chase.tracer import SourcePayment, trace
from delphi.evaluation.chase import (
    ChaseWorld,
    Complaint,
    Ledger,
    Transfer,
    book,
    complaints_of,
    run_chases,
    trace_complaint,
)
from delphi.evaluation.config import load_evaluation_config
from delphi.evaluation.outcomes import Decision, FinalStatus, PaymentOutcome
from delphi.kb.model import KnowledgeBase
from delphi.sim.labels import load_label_config
from delphi.sim.scenarios import ScenarioType

T0 = datetime(2026, 1, 5, 4, 0, tzinfo=UTC)
LAKH = 10_000_000  # ₹1,00,000 in paise
VICTIM, VICTIM_2, MULE, MULE_2, SHOP = "victim", "victim-2", "mule", "mule-2", "shop"
CUSTOMER = UUID(int=1)
CONFIG = load_evaluation_config().chase


def minutes(m: float) -> datetime:
    return T0 + timedelta(minutes=m)


def pay(
    at: float, payment: str, payer: str, payee: str, amount: int, channel: str = "UPI"
) -> Transfer:
    return Transfer(minutes(at), payment, payer, payee, amount, channel)


def ledger_of(balances: dict[str, int], transfers: Sequence[Transfer]) -> Ledger:
    moves, _ = book(balances, transfers)
    return Ledger(balances, moves)


def complaint(payment: str, payee: str, reported_at: float, amount: int = LAKH) -> Complaint:
    return Complaint(payment, CUSTOMER, payee, amount, minutes(reported_at))


def world(
    *,
    internal: frozenset[str] = frozenset({MULE, MULE_2, SHOP}),
    mules: frozenset[str] = frozenset({MULE, MULE_2}),
    ack: Callable[[str], timedelta | None] = lambda _: timedelta(minutes=15),
) -> ChaseWorld:
    return ChaseWorld(internal=internal, ack_delay=ack, p_mule=0.10, mules=mules)


def test_book_moves_only_what_the_payer_can_fund() -> None:
    moves, executed = book(
        {VICTIM: LAKH},
        [pay(0, "p1", VICTIM, MULE, LAKH), pay(1, "p2", VICTIM, MULE, 1)],
    )
    assert set(executed) == {"p1"}
    assert [(m.account_id, m.delta_paise, m.balance_after_paise) for m in moves] == [
        (VICTIM, -LAKH, 0),
        (MULE, LAKH, LAKH),
    ]
    ledger = Ledger({VICTIM: LAKH}, moves)
    assert ledger.balance_at(VICTIM, 0) == LAKH  # before its first move
    assert ledger.balance_at(MULE, 10**18) == LAKH
    assert ledger.balance_at(SHOP, 10**18) == 0


def test_the_frontier_trace_matches_a_trace_of_every_move(kb: KnowledgeBase) -> None:
    transfers = [
        pay(0, "src", VICTIM, MULE, LAKH),
        pay(1, "noise", VICTIM_2, SHOP, LAKH // 2),  # never tainted
        pay(3, "hop", MULE, MULE_2, LAKH // 2),
        pay(4, "spend", MULE_2, SHOP, LAKH // 4),
        pay(5, "cash", MULE, "atm", LAKH // 4, "CASH_OUT"),
    ]
    balances = {VICTIM: LAKH, VICTIM_2: LAKH, SHOP: LAKH}
    moves, _ = book(balances, transfers)
    ledger = Ledger(balances, moves)
    floor = round(kb.config.chase.min_trace_inr * 100)
    until = 10**18
    traced = trace_complaint(ledger, complaint("src", MULE, 10), until, floor)
    full = trace(
        [SourcePayment("src", MULE, LAKH)],
        moves,
        min_trace_paise=floor,
        cash_out_channel="CASH_OUT",
    )
    assert traced.taint_now == full.taint_now
    assert traced.leakage_paise == full.leakage_paise == LAKH // 4
    # Haircuts by hand: the mule passes half on, its next hop a quarter, then the mule cashes
    # out a quarter: ₹25,000 stays at each.
    assert traced.taint_now == {MULE: LAKH // 4, MULE_2: LAKH // 4, SHOP: LAKH // 4}


def test_chase_liens_the_money_the_manual_baseline_finds_gone(kb: KnowledgeBase) -> None:
    # The mule forwards everything 20 minutes after the report: Chase's lien at +2 min holds it,
    # the manual lien at +30 min finds the first hop empty.
    ledger = ledger_of(
        {VICTIM: LAKH},
        [pay(0, "src", VICTIM, MULE, LAKH), pay(30, "out", MULE, MULE_2, LAKH)],
    )
    [record] = run_chases([complaint("src", MULE, 10)], ledger, world(), kb, CONFIG)
    assert record.reported_loss_paise == LAKH
    assert record.chase.recovered_paise == LAKH
    assert record.chase.tracing_delay_minutes == pytest.approx(2.0)
    assert record.chase.wrongful_liens == 0
    assert record.manual.recovered_paise == 0
    assert record.manual.liens_placed == 0
    assert math.isinf(record.manual.tracing_delay_minutes)


def test_the_manual_baseline_liens_the_first_hop_for_the_reported_amount(
    kb: KnowledgeBase,
) -> None:
    ledger = ledger_of({VICTIM: LAKH, MULE: LAKH}, [pay(0, "src", VICTIM, MULE, LAKH)])
    [record] = run_chases([complaint("src", MULE, 10)], ledger, world(), kb, CONFIG)
    assert record.manual.recovered_paise == LAKH  # not the whole ₹2 lakh balance
    assert record.manual.tracing_delay_minutes == pytest.approx(30.0)


def test_a_lien_on_a_non_mule_is_wrongful(kb: KnowledgeBase) -> None:
    ledger = ledger_of({VICTIM: LAKH}, [pay(0, "src", VICTIM, MULE, LAKH)])
    [record] = run_chases(
        [complaint("src", MULE, 10)], ledger, world(mules=frozenset()), kb, CONFIG
    )
    assert record.chase.wrongful_liens == record.manual.wrongful_liens == 1


def test_a_small_loss_is_not_worth_a_lien(kb: KnowledgeBase) -> None:
    # ₹1,000: the expected wrongful cost of a lien on a likely non-mule exceeds what it recovers.
    small = 100_000
    ledger = ledger_of({VICTIM: small}, [pay(0, "src", VICTIM, MULE, small)])
    [record] = run_chases([complaint("src", MULE, 10, small)], ledger, world(), kb, CONFIG)
    assert record.chase.liens_placed == 0
    assert record.manual.recovered_paise == small


def test_an_external_lien_waits_for_its_ticket(kb: KnowledgeBase) -> None:
    ledger = ledger_of({VICTIM: LAKH}, [pay(0, "src", VICTIM, MULE, LAKH)])
    external = world(internal=frozenset())
    [acked] = run_chases([complaint("src", MULE, 10)], ledger, external, kb, CONFIG)
    assert acked.chase.tracing_delay_minutes == pytest.approx(2 + 15)
    assert acked.manual.tracing_delay_minutes == pytest.approx(30 + 15)
    assert acked.manual.recovered_paise == LAKH  # placed at +45 min, inside the golden hour
    silent = world(internal=frozenset(), ack=lambda _: None)
    [expired] = run_chases([complaint("src", MULE, 10)], ledger, silent, kb, CONFIG)
    assert expired.chase.liens_placed == expired.manual.liens_placed == 0


def test_a_lien_after_the_golden_hour_does_not_count(kb: KnowledgeBase) -> None:
    ledger = ledger_of({VICTIM: LAKH}, [pay(0, "src", VICTIM, MULE, LAKH)])
    slow = world(internal=frozenset(), ack=lambda _: timedelta(minutes=45))
    [record] = run_chases([complaint("src", MULE, 10)], ledger, slow, kb, CONFIG)
    assert record.chase.recovered_paise == LAKH  # +47 min
    assert record.manual.liens_placed == 1
    assert record.manual.recovered_paise == 0  # +75 min, after the hour
    assert record.manual.tracing_delay_minutes == pytest.approx(75.0)


def test_liens_never_exceed_the_headroom_across_complaints(kb: KnowledgeBase) -> None:
    # Two victims pay one mule, which cashes out half. Each manual lien asks for ₹1 lakh; the
    # second finds the first holding all that is left. Chase liens each victim's traced share.
    ledger = ledger_of(
        {VICTIM: LAKH, VICTIM_2: LAKH},
        [
            pay(0, "src-1", VICTIM, MULE, LAKH),
            pay(0.5, "src-2", VICTIM_2, MULE, LAKH),
            pay(1, "cash", MULE, "atm", LAKH, "CASH_OUT"),
        ],
    )
    complaints = [complaint("src-1", MULE, 10), complaint("src-2", MULE, 11)]
    first, second = run_chases(complaints, ledger, world(), kb, CONFIG)
    assert first.manual.recovered_paise == LAKH
    assert second.manual.liens_placed == 0
    assert first.chase.recovered_paise == second.chase.recovered_paise == LAKH // 2


def _outcome(payment: UUID, scenario: ScenarioType, final: FinalStatus) -> PaymentOutcome:
    return PaymentOutcome(
        payment_id=payment,
        customer_id=CUSTOMER,
        vulnerable=False,
        amount_paise=LAKH,
        scenario=scenario,
        otp_would_pass=False,
        decision=Decision.RELEASE,
        decided_at=T0,
        final_status=final,
    )


def test_every_executed_fraud_its_victim_reports_is_chased() -> None:
    fraud, genuine, unfunded, held = (UUID(int=n) for n in (11, 12, 13, 14))
    balances = {VICTIM: LAKH}
    moves, executed = book(
        balances,
        [
            pay(0, str(fraud), VICTIM, MULE, LAKH),
            pay(1, str(unfunded), VICTIM, MULE, LAKH),  # the victim has nothing left
        ],
    )
    ledger = Ledger(balances, moves)
    outcomes = [
        _outcome(fraud, ScenarioType.ATO, FinalStatus.EXECUTED),
        _outcome(genuine, ScenarioType.GENUINE_ROUTINE, FinalStatus.EXECUTED),
        _outcome(unfunded, ScenarioType.ATO, FinalStatus.EXECUTED),
        _outcome(held, ScenarioType.ATO, FinalStatus.HELD),
    ]
    base = load_label_config()
    always = base.model_copy(
        update={"report_probability": dict.fromkeys(base.report_probability, 1.0)}
    )
    kw = {"seed": 7, "maturity_days": 60, "golden_hour": timedelta(hours=1)}
    [c] = complaints_of(outcomes, ledger, executed, always, until=minutes(10**6), **kw)
    assert (c.payment_id, c.payee, c.amount_paise) == (str(fraud), MULE, LAKH)
    assert c.reported_at > minutes(0)
    # The report is drawn on the payment's own stream: the same under every run.
    [again] = complaints_of(outcomes, ledger, executed, always, until=minutes(10**6), **kw)
    assert again == c
    # A report whose golden hour the run cannot follow is left out.
    late = c.reported_at + timedelta(minutes=59)
    assert complaints_of(outcomes, ledger, executed, always, until=late, **kw) == []
    never = base.model_copy(
        update={"report_probability": dict.fromkeys(base.report_probability, 0.0)}
    )
    assert complaints_of(outcomes, ledger, executed, never, until=minutes(10**6), **kw) == []


def test_an_entry_at_the_visible_end_is_not_seen_yet(kb: KnowledgeBase) -> None:
    # Reported at 10 min: approval at 12, visible end at 7 (the `eval` lag of 5). The hop at
    # exactly 7 is not visible, as the live loader reads `at < until`: the taint is still at the
    # mule, whose balance is gone by approval, so no lien.
    ledger = ledger_of(
        {VICTIM: LAKH},
        [pay(0, "src", VICTIM, MULE, LAKH), pay(7, "hop", MULE, MULE_2, LAKH)],
    )
    floor = round(kb.config.chase.min_trace_inr * 100)
    seen = trace_complaint(ledger, complaint("src", MULE, 10), to_us(minutes(7)), floor)
    assert seen.taint_now == {MULE: LAKH}
    [record] = run_chases([complaint("src", MULE, 10)], ledger, world(), kb, CONFIG)
    assert record.chase.liens_placed == 0
    assert math.isinf(record.chase.tracing_delay_minutes)


def test_a_source_not_visible_by_the_cutoff_is_not_traced(kb: KnowledgeBase) -> None:
    # Reported 1 minute after it executed: at approval (3 min) the visible end is −2 min, before
    # the payment, so the live Chase traces nothing and places no lien.
    ledger = ledger_of({VICTIM: LAKH}, [pay(0, "src", VICTIM, MULE, LAKH)])
    floor = round(kb.config.chase.min_trace_inr * 100)
    unseen = trace_complaint(ledger, complaint("src", MULE, 1), to_us(minutes(-2)), floor)
    assert unseen.taint_now == {} and unseen.initial_paise == 0
    [record] = run_chases([complaint("src", MULE, 1)], ledger, world(), kb, CONFIG)
    assert record.chase.recovered_paise == 0
    assert math.isinf(record.chase.tracing_delay_minutes)
    assert record.manual.recovered_paise == LAKH  # the manual lien needs no trace
