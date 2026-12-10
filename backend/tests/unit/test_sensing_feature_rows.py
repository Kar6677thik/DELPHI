"""The batch feature builder gives ``build_payment_features``'s features, bit for bit (docs/13
§2, #302): training must see the same features as serving."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from delphi.kb.loader import load_kb
from delphi.sensing.config import FeatureConfig, load_sensing_config
from delphi.sensing.features import (
    CustomerHistory,
    PaymentView,
    build_payment_feature_rows,
    build_payment_features,
)
from delphi.sensing.offline import OfflineHistories, frames_from_records
from delphi.sim.dataset import generate_dataset
from delphi.sim.export import dataset_records
from delphi.sim.generator_config import load_generator_config

KB_DIR = Path(__file__).resolve().parents[3] / "kb"
DAY_US = 86_400_000_000
START_US = 1_780_000_000_000_000  # mid-2026


@pytest.fixture(scope="module")
def config() -> FeatureConfig:
    return load_sensing_config().features


def _bits(row: dict[str, float]) -> dict[str, str]:
    """Each value's exact bits (``hex`` tells -0.0 from 0.0)."""
    return {name: float(value).hex() for name, value in row.items()}


def _assert_same(
    payments: list[PaymentView], histories: list[CustomerHistory], config: FeatureConfig
) -> None:
    batch = build_payment_feature_rows(payments, histories, config)
    assert len(batch) == len(payments)
    for payment, history, row in zip(payments, histories, batch, strict=True):
        assert _bits(row) == _bits(build_payment_features(payment, history, config)), payment.id


def test_the_test_profile_dataset_gets_the_same_features(config: FeatureConfig) -> None:
    """Every customer payment of a generated `test` dataset, through the offline path."""
    dataset = generate_dataset(load_generator_config(), "test", kb=load_kb(KB_DIR))
    offline = OfflineHistories(frames_from_records(dataset_records(dataset)), config)
    ids = [str(p.id) for p in dataset.history.payments]
    ids = [i for i in ids if offline._payments[i].customer_id is not None]
    assert len(ids) > 1_000
    frame = offline.features(ids)
    for payment_id, row in zip(ids, frame.to_dict("records"), strict=True):
        expected = build_payment_features(*offline.snapshot(payment_id), config)
        assert _bits(row) == _bits(expected), payment_id


def _history(rng: np.random.Generator, customer: str, payments: int) -> CustomerHistory:
    """A busy customer: many payments in a month, so the windows run past NumPy's pairwise
    summation block (128 values) and its recursion, with ties in time and in hour."""
    at = np.sort(START_US + rng.integers(0, 30 * DAY_US, payments))
    at[2:6] = at[2]  # payments at the same instant
    amounts = rng.choice([1, 99, 100, 12_345, 10**7, 3 * 10**9], payments) * rng.integers(
        1, 1_000, payments
    )
    payees = tuple(f"payee-{rng.integers(0, 40)}" for _ in range(payments))
    logins = np.sort(START_US + rng.integers(0, 30 * DAY_US, payments // 3))
    return CustomerHistory(
        customer_id=customer,
        age_years=int(rng.integers(18, 90)),
        is_vulnerable=bool(rng.integers(0, 2)),
        payment_at_us=at,
        payment_amount_paise=amounts.astype(np.int64),
        payment_payee=payees,
        payee_added_at_us={f"payee-{i}": int(START_US + i * DAY_US // 2) for i in range(30)},
        device_first_seen_us={"dev-1": START_US + 3 * DAY_US},
        login_at_us=logins,
        login_city=tuple(f"city-{rng.integers(0, 6)}" for _ in range(logins.size)),
        limit_increase_at_us=np.sort(START_US + rng.integers(0, 30 * DAY_US, 5)),
    )


def _payment(rng: np.random.Generator, n: int, at_us: int) -> PaymentView:
    return PaymentView(
        id=f"p-{n}",
        payer_account_id="acc",
        payee_account_id=f"payee-{rng.integers(0, 45)}",
        amount_paise=int(rng.integers(1, 10**9)),
        channel=str(rng.choice(["UPI", "IMPS", "NEFT"])),
        initiated_at_us=at_us,
        device_id=str(rng.choice(["dev-1", "dev-2"])),
        payee_account_opened_at_us=START_US - 100 * DAY_US,
        payee_p_mule=float(rng.random()),
        session_duration_s=float(rng.random() * 100),
        remote_access_active=bool(rng.integers(0, 2)),
        local_hour=float(rng.random() * 24) if n % 7 == 0 else None,
    )


def test_long_windows_and_ties_get_the_same_features(config: FeatureConfig) -> None:
    rng = np.random.default_rng(302)
    histories = [_history(rng, f"c{i}", payments) for i, payments in enumerate((700, 300, 9))]
    empty = CustomerHistory("quiet", 40, False)
    payments: list[PaymentView] = []
    owners: list[CustomerHistory] = []
    for history in [*histories, empty]:
        times = [
            *history.payment_at_us.tolist(),  # at an earlier payment's instant: not counted
            *(START_US + rng.integers(-DAY_US, 32 * DAY_US, 50)).tolist(),
        ]
        for at_us in times:
            payments.append(_payment(rng, len(payments), int(at_us)))
            owners.append(history)
    order = rng.permutation(len(payments))  # customers interleaved, times out of order
    _assert_same([payments[i] for i in order], [owners[i] for i in order], config)


def test_no_payments_gives_no_rows(config: FeatureConfig) -> None:
    assert build_payment_feature_rows([], [], config) == []


def test_one_history_per_payment(config: FeatureConfig) -> None:
    with pytest.raises(ValueError, match="one history per payment"):
        build_payment_feature_rows([], [CustomerHistory("c", 30, False)], config)
