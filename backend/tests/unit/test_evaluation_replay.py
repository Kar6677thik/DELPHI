"""The evaluation replay on `test` (docs/22 §1–2, #123 PR 1): the stream in time order, each
policy on its own copy of the bank, B1 on bank-visible views only, common random numbers for
the customer, and identical outcomes for identical seeds."""

from __future__ import annotations

import copy
import dataclasses
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from delphi.evaluation.chase import policy_ledger
from delphi.evaluation.outcomes import Decision, FinalStatus, PaymentOutcome
from delphi.evaluation.replay import (
    B1,
    BankState,
    Inflow,
    PolicyDecision,
    PolicyView,
    ReplayBase,
    replay,
)
from delphi.evaluation.stream import eval_stream, otp_would_pass, stream_truth
from delphi.kb.model import KnowledgeBase
from delphi.platform.clock import VirtualClock
from delphi.sim.dataset import Dataset, generate_dataset
from delphi.sim.generator_config import load_generator_config
from delphi.sim.response_models import ResponseModels, load_response_models
from delphi.sim.scenarios import ground_truth_key

SEED = 7


@pytest.fixture(scope="module")
def dataset(kb: KnowledgeBase) -> Dataset:
    return generate_dataset(load_generator_config(), "test", kb=kb)


@pytest.fixture(scope="module")
def models() -> ResponseModels:
    return load_response_models()


def _b1(kb: KnowledgeBase) -> B1:
    return B1(load_generator_config(), kb.config.classifiers.new_device_days)


def test_the_stream_is_the_windows_sessions_in_time_order(dataset: Dataset) -> None:
    stream = eval_stream(dataset)
    window = dataset.history.window
    assert window is not None and len(stream) == len(window.payments) > 100
    times = [i.payment.initiated_at for i in stream]
    assert times == sorted(times)
    assert all(t >= dataset.population.history_end for t in times)
    assert set(stream_truth(dataset)) == {i.payment.id for i in stream}


def test_b1_replays_identically_and_decides_every_payment(
    dataset: Dataset, kb: KnowledgeBase, models: ResponseModels
) -> None:
    first = replay(dataset, _b1(kb), seed=SEED, models=models)
    again = replay(dataset, _b1(kb), seed=SEED, models=models)
    assert first == again
    assert len(first) == len(eval_stream(dataset))
    decisions = {o.decision for o in first}
    assert Decision.RELEASE in decisions and Decision.HOLD_FOR_REVIEW in decisions
    for o in first:
        assert o.decided_at >= dataset.population.history_end
        held = o.final_status is FinalStatus.HELD
        assert held == (o.decision is Decision.HOLD_FOR_REVIEW) == (o.held_at is not None)
        assert o.probes == () and o.dd_pack_complete is None  # B1 asks nothing, builds no pack


def test_the_otp_draws_made_once_give_every_replay_the_same_outcomes(
    dataset: Dataset, kb: KnowledgeBase, models: ResponseModels
) -> None:
    """#302: a base built with the run's seed and models draws each stream payment's OTP once,
    for every policy. A replay from it gives the outcomes of a replay that draws its own; with
    another seed or other models it draws its own."""
    drawn = ReplayBase.of(dataset, seed=SEED, models=models)
    assert drawn.otp is not None and len(drawn.otp.passes) == len(eval_stream(dataset))
    own = replay(dataset, _b1(kb), seed=SEED, models=models)
    assert replay(drawn, _b1(kb), seed=SEED, models=models) == own
    other = replay(dataset, _b1(kb), seed=SEED + 1, models=models)
    assert [o.otp_would_pass for o in other] != [o.otp_would_pass for o in own]  # seed matters
    assert replay(drawn, _b1(kb), seed=SEED + 1, models=models) == other
    assert replay(drawn, _b1(kb), seed=SEED, models=copy.copy(models)) == own
    assert ReplayBase.of(dataset).otp is None  # no seed or models: no draws


class _Recorder:
    """A policy that releases everything and keeps the views it was shown."""

    name = "ALL_RELEASE"

    def __init__(self) -> None:
        self.views: list[PolicyView] = []

    def decide(self, view: PolicyView, ask: object = None) -> PolicyDecision:
        self.views.append(view)
        return PolicyDecision(Decision.RELEASE, view.initiated_at)


def test_each_policy_has_its_own_bank(
    dataset: Dataset, kb: KnowledgeBase, models: ResponseModels
) -> None:
    """Releasing everything executes payments the other policy held: the later views differ
    (payees paid, balances), and neither run changes the other's."""
    recorder = _Recorder()
    released = replay(dataset, recorder, seed=SEED, models=models)
    b1 = replay(dataset, _b1(kb), seed=SEED, models=models)
    assert all(o.final_status is FinalStatus.EXECUTED for o in released)
    assert replay(dataset, _b1(kb), seed=SEED, models=models) == b1
    # Its own releases count as payments made: a pair first paid in the window is "paid" to
    # every later view of this run.
    first: dict[tuple[object, object], int] = {}
    for n, v in enumerate(recorder.views):
        first.setdefault((v.payer_account_id, v.payee_account_id), n)
    repeat = [
        v
        for n, v in enumerate(recorder.views)
        if first[(v.payer_account_id, v.payee_account_id)] < n
    ]
    assert repeat and all(v.payee_ever_paid for v in repeat)


def test_a_policy_sees_no_ground_truth() -> None:
    """#123 plan §5: every PolicyView field is bank-visible."""
    fields = {f.name for f in dataclasses.fields(PolicyView)}
    assert not fields & {"scenario", "is_fraud", "coached", "hypothesis_key", "otp_would_pass"}


def test_the_otp_draw_is_the_customers_not_the_policys(
    dataset: Dataset, models: ResponseModels
) -> None:
    truth = stream_truth(dataset)
    ids = sorted(truth)[:200]
    forward = [otp_would_pass(SEED, models, p, truth[p]) for p in ids]
    backward = [otp_would_pass(SEED, models, p, truth[p]) for p in reversed(ids)]
    assert forward == backward[::-1]  # the order of asking changes nothing
    assert any(forward)


def test_the_bank_state_executes_only_funded_transfers(dataset: Dataset) -> None:
    bank = BankState.at_history_end(dataset)
    payer, payee = next(iter(bank.paid))
    balance = bank.balances.get(payer, 0)
    assert not bank.transfer(payer, payee, balance + 1)
    assert bank.balances.get(payer, 0) == balance


def test_the_virtual_clock_only_moves_forward() -> None:
    t0 = datetime(2026, 11, 1, tzinfo=UTC)
    clock = VirtualClock(t0)
    clock.advance_to(t0 + timedelta(minutes=5))
    assert clock.now() == t0 + timedelta(minutes=5)
    with pytest.raises(ValueError):
        clock.advance_to(t0)


def test_a_fork_keeps_a_payees_history_and_its_own_payments(dataset: Dataset) -> None:
    """#343 review: forking a bank that recorded payments into a payee with history keeps the
    history, then the additions, for that payee."""
    base = BankState.at_history_end(dataset).fork()  # the history becomes the read-only base
    item = next(
        i for i in eval_stream(dataset) if base.paid_into_before.get(i.payment.payee_account_id)
    )
    payee = item.payment.payee_account_id
    history = tuple(base.paid_into_before[payee].entries())
    bank = base.fork()
    view = bank.view(item)
    bank.record_payment(view)
    again = bank.fork()
    expected = (*history, (view.initiated_at, view.customer_id))
    assert tuple(again._paid_into_payee(payee).entries()) == expected
    assert tuple(bank._paid_into_payee(payee).entries()) == expected  # the same before the fork
    assert tuple(base._paid_into_payee(payee).entries()) == history  # the base is untouched
    bank.record_payment(view)  # a record after the fork never reaches it
    assert tuple(again._paid_into_payee(payee).entries()) == expected


def test_an_inflow_counts_the_payments_strictly_before_a_time() -> None:
    t0 = datetime(2026, 11, 1, tzinfo=UTC)
    a, b, c = uuid4(), uuid4(), uuid4()
    inflow = Inflow.of([(t0 + timedelta(hours=2), b), (t0, a), (t0 + timedelta(hours=2), a)])
    assert inflow.before(t0) == (0, 0, None)
    assert inflow.before(t0 + timedelta(hours=1)) == (1, 1, t0)
    assert inflow.before(t0 + timedelta(hours=2)) == (1, 1, t0)  # strictly before: ties excluded
    assert inflow.before(t0 + timedelta(hours=3)) == (3, 2, t0)
    inflow.add(t0 + timedelta(hours=3), c)
    inflow.add(t0 - timedelta(hours=1), c)  # out of order: inserted in its place
    assert inflow.before(t0 + timedelta(hours=4)) == (5, 3, t0 - timedelta(hours=1))
    assert inflow.before(t0 + timedelta(minutes=30)) == (2, 2, t0 - timedelta(hours=1))


def test_each_view_counts_a_payees_earlier_payments_as_a_full_scan_does(
    dataset: Dataset,
) -> None:
    """#302: the bisected counts equal walking every payment into the payee, also after the
    replay records its own releases."""
    bank = BankState.at_history_end(dataset).fork().fork()
    scan: dict[UUID, list[tuple[datetime, UUID]]] = {
        k: list(v.entries()) for k, v in bank.paid_into_before.items()
    }
    for n, item in enumerate(eval_stream(dataset)):
        view = bank.view(item)
        earlier = [e for e in scan.get(view.payee_account_id, []) if e[0] < view.initiated_at]
        assert view.payee_earlier_payments == len(earlier)
        assert view.payee_earlier_customers == len({c for _, c in earlier})
        assert view.payee_first_payment_at == min((t for t, _ in earlier), default=None)
        if n % 2 == 0:  # record half, as a policy that releases some would
            bank.record_payment(view)
            scan.setdefault(view.payee_account_id, []).append((view.initiated_at, view.customer_id))


class _HoldOne:
    """Holds one payment, releases every other, and keeps the views it was shown. It reads the
    bank's money, as B1 does."""

    name = "HOLD_ONE"
    reads_money = True

    def __init__(self, held: UUID) -> None:
        self.held = held
        self.views: dict[UUID, PolicyView] = {}

    def decide(self, view: PolicyView, ask: object = None) -> PolicyDecision:
        self.views[view.payment_id] = view
        hold = view.payment_id == self.held
        decision = Decision.HOLD_FOR_REVIEW if hold else Decision.RELEASE
        return PolicyDecision(decision, view.initiated_at)


def _release(
    outcomes: Sequence[PaymentOutcome], held: UUID, at: datetime | None
) -> list[PaymentOutcome]:
    """The outcomes with ``held``'s case released at ``at`` (None: still held), as ``settle``
    leaves them."""
    return [
        dataclasses.replace(
            o, held_at=o.decided_at, resolved_at=at, final_status=FinalStatus.EXECUTED
        )
        if o.payment_id == held and at is not None
        else o
        for o in outcomes
    ]


def _a_released_hold_then_a_fraud(
    dataset: Dataset, models: ResponseModels
) -> tuple[Dataset, UUID, UUID, datetime]:
    """A payer with a payment, then a fraud at least as large, the payer's opening balance set
    so that its balance just before the fraud is exactly the fraud's amount while the earlier
    payment stays held (the opening can be overdrawn: the payer's salary arrives before the
    fraud). Released a second before the fraud, the earlier payment then leaves the
    fraud unfunded. Returns that dataset, the earlier payment, the fraud and the release."""
    stream = [i.payment for i in eval_stream(dataset)]
    truth = stream_truth(dataset)
    for fraud in stream:
        if ground_truth_key(truth[fraud.id].scenario) == "GENUINE":
            continue
        release = fraud.initiated_at - timedelta(seconds=1)
        earlier = [
            p
            for p in stream
            if p.payer_account_id == fraud.payer_account_id
            and p.initiated_at < release
            and 0 < p.amount_paise <= fraud.amount_paise
        ]
        if not earlier:
            continue
        first, payer = earlier[-1].id, fraud.payer_account_id
        # The payer's balance before the fraud, with the earlier payment held, shifted to the
        # fraud's amount by the opening balance; kept if nothing else of the payer's changes.
        policy = _HoldOne(first)
        replay(dataset, policy, seed=SEED, models=models)
        balances = dict(dataset.history.balances)
        balances[payer] = balances.get(payer, 0) + fraud.amount_paise
        balances[payer] -= policy.views[fraud.id].payer_balance_paise
        shifted = _with_balances(dataset, balances)
        check = _HoldOne(first)
        replay(shifted, check, seed=SEED, models=models)
        if check.views[fraud.id].payer_balance_paise == fraud.amount_paise:
            return shifted, first, fraud.id, release
    raise AssertionError("the test profile has no payer with a payment before a fraud")


def _with_balances(dataset: Dataset, balances: dict[UUID, int]) -> Dataset:
    history = dataclasses.replace(dataset.history, balances=balances)
    return dataclasses.replace(dataset, history=history)


def test_a_released_hold_debits_its_payer_when_its_case_releases_it(
    dataset: Dataset, models: ResponseModels
) -> None:
    """#124 (the #430 review): a payer's held payment is released by its case, then the payer
    makes a fraud its balance can no longer fund. Replayed with the release, the replay finds
    the payer short, as the Chase ledger does, and both move no money for the fraud."""
    shifted, held, fraud, release = _a_released_hold_then_a_fraud(dataset, models)
    payments = {i.payment.id: i.payment for i in eval_stream(shifted)}
    amount = payments[fraud].amount_paise

    # Without the release (the replay before #124), the fraud looks funded to the replay.
    unreleased = _HoldOne(held)
    replay(shifted, unreleased, seed=SEED, models=models)
    assert unreleased.views[fraud].payer_balance_paise == amount

    policy = _HoldOne(held)
    outcomes = replay(shifted, policy, seed=SEED, models=models, releases={held: release})
    settled = _release(outcomes, held, release)
    ledger, executed = policy_ledger(shifted, settled, payments, ())
    assert str(held) in executed and executed[str(held)] == release
    assert str(fraud) not in executed  # the Chase ledger finds the payer short
    assert ledger.credit(str(fraud)) is None
    # Both find the same balance just before the fraud: the fraud's amount less the release.
    short = amount - payments[held].amount_paise
    assert policy.views[fraud].payer_balance_paise == short
    debit = next(
        m
        for m in ledger.moves(str(payments[held].payer_account_id), 0, 2**62)
        if m.payment_id == str(held)
    )
    assert debit.balance_after_paise == short


def test_a_release_applies_only_to_a_payment_the_run_held(
    dataset: Dataset, kb: KnowledgeBase, models: ResponseModels
) -> None:
    """A release from an earlier pass for a payment this run released itself, or declined,
    moves nothing more: the run's outcomes are the ones without it."""
    plain = replay(dataset, _b1(kb), seed=SEED, models=models)
    released = next(o for o in plain if o.decision is Decision.RELEASE)
    late = {released.payment_id: released.decided_at + timedelta(hours=1)}
    assert replay(dataset, _b1(kb), seed=SEED, models=models, releases=late) == plain


def test_a_release_before_its_payment_or_outside_the_stream_is_refused(
    dataset: Dataset, kb: KnowledgeBase, models: ResponseModels
) -> None:
    item = eval_stream(dataset)[0]
    early = {item.payment.id: item.payment.initiated_at - timedelta(seconds=1)}
    with pytest.raises(ValueError, match="before it was initiated"):
        replay(dataset, _b1(kb), seed=SEED, models=models, releases=early)
    with pytest.raises(ValueError, match="not in the stream"):
        replay(
            dataset,
            _b1(kb),
            seed=SEED,
            models=models,
            releases={uuid4(): item.payment.initiated_at},
        )
