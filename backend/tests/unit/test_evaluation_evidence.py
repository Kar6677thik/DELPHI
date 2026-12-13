"""The evaluation's evidence oracle (docs/22 §3, #124): the docs/09 §4 facts counted from the
in-memory reference bank, the same for every policy."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from delphi.engine import compile_profile
from delphi.evaluation.evidence import (
    EvidenceBank,
    ReferenceWindow,
    Subject,
    _Credit,
    _Entry,
    _Login,
    build_oracle,
    index_bank,
    reference_transfers,
)
from delphi.evaluation.queue import OUTREACH, evidence_keys
from delphi.evaluation.stream import eval_stream
from delphi.kb.model import KnowledgeBase
from delphi.sim.dataset import Dataset, generate_dataset
from delphi.sim.generator_config import load_generator_config
from delphi.sim.response_models import load_response_models

SEED = 7
T0 = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
PAYER, PAYEE, OTHER = UUID(int=1), UUID(int=2), UUID(int=3)
CUSTOMER, OWNER, SHARER = UUID(int=11), UUID(int=12), UUID(int=13)
HELD = UUID(int=99)
SUBJECT = Subject(HELD, PAYER, PAYEE, CUSTOMER, T0)
MUMBAI, DELHI = (19.076, 72.878), (28.614, 77.209)  # about 1,150 km apart


def ago(**kw: float) -> datetime:
    return T0 - timedelta(**kw)


def bank(**kw: object) -> EvidenceBank:
    empty: dict[str, object] = {
        "opened": {},
        "owner": {},
        "accounts_of": {},
        "complaints": {},
        "crm": {},
        "logins": {},
        "by_fingerprint": {},
        "credits": {},
        "first_credit": {},
        "pairs": {},
        "ledger": {},
    }
    return EvidenceBank(**(empty | kw))  # type: ignore[arg-type]


def login(at: datetime, customer: UUID, fingerprint: str, city: tuple[float, float]) -> _Login:
    name = "Mumbai" if city == MUMBAI else "Delhi"
    return _Login(at, str(at), customer, fingerprint, name, *city)


# --------------------------------------------------------------------------- the rules' facts


def test_dwell_is_fifo_and_leaves_the_held_payment_out() -> None:
    """₹1,000 arrives and is fully sent on 10 minutes later; a second credit stays. The held
    payment's own credit (the reference bank executed it) is not evidence about itself."""
    ledger = [
        _Entry(ago(hours=5), 100_000, 100_000, UUID(int=50)),
        _Entry(ago(hours=5) + timedelta(minutes=10), -100_000, 0, UUID(int=51)),
        _Entry(ago(hours=1), 40_000, 40_000, UUID(int=52)),
        _Entry(T0, 900_000, 940_000, HELD),
    ]
    obs = bank(ledger={PAYEE: ledger}).pass_through_dwell(SUBJECT)
    assert obs.measured_minutes == (10.0,)
    assert obs.still_dwelling == 1


def test_dwell_takes_the_balance_before_the_window_first() -> None:
    """₹500 was there before the window; ₹1,000 arrives and ₹500 leaves: the old money goes
    first, so the credit has not left yet."""
    ledger = [
        _Entry(ago(days=8), 50_000, 50_000, UUID(int=50)),  # before the 7-day window
        _Entry(ago(hours=5), 100_000, 150_000, UUID(int=51)),
        _Entry(ago(hours=4), -50_000, 100_000, UUID(int=52)),
    ]
    obs = bank(ledger={PAYEE: ledger}).pass_through_dwell(SUBJECT)
    assert (obs.measured_minutes, obs.still_dwelling) == ((), 1)


def test_fan_in_counts_new_payers_of_the_last_48_hours() -> None:
    """Three payers credited the account in the window; one of them had paid it before, and a
    credit at the payment's own instant has not arrived yet."""
    old, new1, new2, late = (UUID(int=n) for n in (21, 22, 23, 24))
    credits = [
        _Credit(ago(days=10), old, 1),
        _Credit(ago(hours=30), old, 1),
        _Credit(ago(hours=20), new1, 1),
        _Credit(ago(hours=2), new2, 1),
        _Credit(ago(hours=1), new2, 1),
        _Credit(T0, late, 1),
    ]
    first = {old: ago(days=10), new1: ago(hours=20), new2: ago(hours=2), late: T0}
    obs = bank(credits={PAYEE: credits}, first_credit={PAYEE: first}).inbound_fan_in(SUBJECT)
    assert obs.unrelated_payers == 2


def test_device_sharing_counts_other_owners_accounts_on_the_same_device() -> None:
    """The payee's owner and another customer logged in from one device in the last 30 days:
    that customer's accounts count, except one opened after the payment."""
    mine = [login(ago(days=3), OWNER, "fp-1", MUMBAI)]
    shared = [*mine, login(ago(days=2), SHARER, "fp-1", MUMBAI)]
    accounts = {SHARER: [(OTHER, ago(days=400)), (UUID(int=4), T0 + timedelta(days=1))]}
    b = bank(
        owner={PAYEE: OWNER},
        logins={OWNER: mine},
        by_fingerprint={"fp-1": shared},
        accounts_of=accounts,
    )
    assert b.device_sharing(SUBJECT).other_accounts == 1
    assert bank().device_sharing(SUBJECT).other_accounts == 0  # an external account


def test_geo_velocity_sees_impossible_travel_and_a_new_city() -> None:
    logins = [
        login(ago(days=20), CUSTOMER, "fp", MUMBAI),
        login(ago(hours=3), CUSTOMER, "fp", MUMBAI),
        login(ago(hours=2), CUSTOMER, "fp", DELHI),  # 1,150 km in an hour
    ]
    obs = bank(logins={CUSTOMER: logins}).login_geo_velocity(SUBJECT)
    assert obs.max_speed_kmh == pytest.approx(1_150, rel=0.02)
    assert obs.last_city_new is True
    first = bank(logins={CUSTOMER: logins[:1]}).login_geo_velocity(SUBJECT)
    assert (first.max_speed_kmh, first.last_city_new) == (None, False)  # a first login


def test_the_other_facts(kb: KnowledgeBase) -> None:
    b = bank(
        opened={PAYEE: (ago(days=12), "MINIMAL")},
        complaints={PAYEE: 2},
        crm={CUSTOMER: [(ago(days=40), "SIM_SWAP_REPORTED"), (ago(days=2), "ADDRESS_CHANGE")]},
        pairs={(PAYER, PAYEE): [(ago(days=5), 30_000), (T0, 900_000)]},
    )
    profile = b.account_profile(SUBJECT)
    assert (profile.age_days, profile.kyc_level) == (12.0, "MINIMAL")
    assert b.linked_complaints(SUBJECT).count == 2
    # Only the events inside the KB's look-back (14 days).
    crm = b.crm_contact_history(SUBJECT, kb.config.classifiers)
    assert crm.event_types == ("ADDRESS_CHANGE",)
    assert b.payee_relationship(SUBJECT).prior_amounts_paise == (30_000,)  # not the held one


# --------------------------------------------------------------------------- on a dataset


@pytest.fixture(scope="module")
def dataset(kb: KnowledgeBase) -> Dataset:
    return generate_dataset(load_generator_config(), "test", kb=kb)


def test_the_reference_window_moves_money_without_creating_any(dataset: Dataset) -> None:
    transfers = reference_transfers(dataset)
    assert transfers and all(t.amount_paise > 0 for t in transfers)
    assert [t.at for t in transfers] == sorted(t.at for t in transfers)
    assert all(t.payer_balance_after >= 0 for t in transfers)  # an unfunded one moves nothing
    balances = dict(dataset.history.balances)
    for t in transfers:
        balances[t.payer] = balances.get(t.payer, 0) - t.amount_paise
        balances[t.payee] = balances.get(t.payee, 0) + t.amount_paise
        assert (balances[t.payer], balances[t.payee]) == (
            t.payer_balance_after,
            t.payee_balance_after,
        )


def test_every_source_gives_one_of_its_outcomes_and_the_same_one_again(
    dataset: Dataset, kb: KnowledgeBase
) -> None:
    profile = compile_profile(kb, "CASE_PAYMENT_HOLD")
    keys = evidence_keys(profile)
    assert OUTREACH in keys and len(keys) == 9  # docs/22 §3: all 9 evidence items
    ids = [i.payment.id for i in eval_stream(dataset)]
    models = load_response_models()
    first = build_oracle(dataset, kb, models, seed=SEED, payments=ids)
    again = build_oracle(dataset, kb, models, seed=SEED, payments=ids[::3])
    for payment_id in ids:
        for key in keys:
            assert first(payment_id, key) in profile.sources[key].outcomes
    assert all(first(p, k) == again(p, k) for p in ids[::3] for k in keys)
    # Down to one payment: an oracle over one policy's holds gives what one over every
    # policy's gave (the pipeline builds one per policy, #302).
    for payment_id in ids[:: max(len(ids) // 5, 1)]:
        alone = build_oracle(dataset, kb, models, seed=SEED, payments=[payment_id])
        assert all(alone(payment_id, k) == first(payment_id, k) for k in keys)


def test_a_shared_reference_window_gives_the_index_and_oracle_built_per_policy(
    dataset: Dataset, kb: KnowledgeBase
) -> None:
    """#302: the run builds the reference window once and hands it to every policy's oracle.
    The index and every answer are those of an oracle that builds its own."""
    shared = ReferenceWindow.of(dataset)
    assert shared.transfers == tuple(reference_transfers(dataset))
    owner = {a.id: a.customer_id for a in dataset.population.accounts}
    stream = eval_stream(dataset)
    subjects = [
        Subject(
            i.payment.id,
            i.payment.payer_account_id,
            i.payment.payee_account_id,
            owner.get(i.payment.payer_account_id),
            i.payment.initiated_at,
        )
        for i in stream[::4]
    ]
    assert index_bank(dataset, subjects, reference=shared) == index_bank(dataset, subjects)
    keys = evidence_keys(compile_profile(kb, "CASE_PAYMENT_HOLD"))
    ids = [s.payment_id for s in subjects]
    models = load_response_models()
    own = build_oracle(dataset, kb, models, seed=SEED, payments=ids)
    given = build_oracle(dataset, kb, models, seed=SEED, payments=ids, reference=shared)
    assert all(given(p, k) == own(p, k) for p in ids for k in keys)


def test_the_index_agrees_with_counting_the_records_directly(dataset: Dataset) -> None:
    """Prior payments from the payer to the payee, counted straight from the history and the
    reference window, for every stream payment."""
    owner = {a.id: a.customer_id for a in dataset.population.accounts}
    subjects = [
        Subject(
            i.payment.id,
            i.payment.payer_account_id,
            i.payment.payee_account_id,
            owner.get(i.payment.payer_account_id),
            i.payment.initiated_at,
        )
        for i in eval_stream(dataset)
    ]
    indexed = index_bank(dataset, subjects)
    paid = [
        (p.executed_at, p.payer_account_id, p.payee_account_id)
        for p in dataset.history.payments
        if p.status == "EXECUTED" and p.executed_at is not None
    ]
    paid += [(t.at, t.payer, t.payee) for t in reference_transfers(dataset)]
    some_prior = 0
    for s in subjects:
        expected = sum(
            1
            for at, payer, payee in paid
            if (payer, payee) == (s.payer_account_id, s.payee_account_id) and at < s.as_of
        )
        assert len(indexed.payee_relationship(s).prior_amounts_paise) == expected
        some_prior += expected > 0
    assert 0 < some_prior < len(subjects)
