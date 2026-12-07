"""The history period: genuine payments decided by B1, ledger, telemetry, truth and labels
(docs/14 §4, §5.1, §7; docs/22 §2; FR-SIM-01; #17)."""

from __future__ import annotations

import time
from collections import Counter
from datetime import timedelta
from uuid import UUID

import pytest
import yaml

from delphi.kb.model import ClassifierThresholds, KnowledgeBase
from delphi.sim import history
from delphi.sim.dataset import Dataset, generate_dataset
from delphi.sim.export import canonical_export, canonical_tables, dataset_sha256
from delphi.sim.generator_config import GeneratorConfig, LegacyPolicyConfig, load_generator_config
from delphi.sim.history import IST, Payment
from delphi.sim.labels import LabelSource, PaymentDecision
from delphi.sim.legacy_policy import decide_b1, payee_is_new
from delphi.sim.logins import device_prefix24
from delphi.sim.response_models import CONFIG_DIR, load_config
from delphi.sim.scenarios import ScenarioType
from delphi.sim.telemetry import SessionTelemetry


@pytest.fixture(scope="module")
def config() -> GeneratorConfig:
    return load_generator_config()


@pytest.fixture(scope="module")
def test_dataset(config: GeneratorConfig, kb: KnowledgeBase) -> Dataset:
    return generate_dataset(config, "test", kb=kb)


def test_the_test_profile_hash_matches_the_record(
    config: GeneratorConfig, kb: KnowledgeBase
) -> None:
    """FR-SIM-01: the canonical export of `test` is byte-stable (docs/14 §1, docs/21 §1)."""
    version = load_config().generator_version
    recorded = yaml.safe_load((CONFIG_DIR / "dataset_hashes.yaml").read_text(encoding="utf-8"))
    started = time.perf_counter()
    actual = dataset_sha256(generate_dataset(config, "test", kb=kb))
    assert time.perf_counter() - started < 30  # docs/14 §2: the test profile in < 30 s
    assert actual == recorded["test"].get(version), (
        f"the `test` dataset changed: bump generator_version, record {actual} for it in "
        "sim/config/dataset_hashes.yaml and describe the change in CHANGELOG.md"
    )


def test_generation_is_deterministic(
    config: GeneratorConfig, kb: KnowledgeBase, test_dataset: Dataset
) -> None:
    assert canonical_export(generate_dataset(config, "test", kb=kb)) == canonical_export(
        test_dataset
    )


@pytest.mark.parametrize("personas", [False, True])
def test_four_workers_generate_the_same_dataset_as_one(
    config: GeneratorConfig, kb: KnowledgeBase, test_dataset: Dataset, personas: bool
) -> None:
    """#302: the customers are planned in worker processes, and every row, id and window
    payment is the same as from one process."""
    one = test_dataset if not personas else generate_dataset(config, "test", kb=kb, personas=True)
    four = generate_dataset(config, "test", kb=kb, personas=personas, workers=4)
    assert canonical_export(four) == canonical_export(one)
    assert four == one


def test_another_seed_gives_the_same_dataset_on_four_workers(
    config: GeneratorConfig, kb: KnowledgeBase
) -> None:
    """#302: the same check on a second seed, so it does not rest on one draw of the ids."""
    profiles = dict(config.profiles)
    profiles["test"] = profiles["test"].model_copy(update={"seed": 20261207})
    other = config.model_copy(update={"profiles": profiles})
    one = generate_dataset(other, "test", kb=kb)
    four = generate_dataset(other, "test", kb=kb, workers=4)
    assert four == one


def test_planning_in_the_parent_leaves_the_planner_as_it_was(
    config: GeneratorConfig,
    kb: KnowledgeBase,
    test_dataset: Dataset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``map_chunks`` plans in the parent when there is one chunk: the parent's id streams must
    still give the real ids afterwards (#302)."""
    monkeypatch.setattr(history, "map_chunks", lambda fn, shared, items, workers: fn(shared, items))
    assert generate_dataset(config, "test", kb=kb, workers=4) == test_dataset


def test_a_drawn_id_never_reads_as_a_stand_in() -> None:
    """A version-4 id can have a stand-in's top 16 bits; its version field tells them apart."""
    drawn = UUID(int=(0xD31F << 112) | (1 << 64) | 3, version=4)
    assert drawn.int >> 112 == 0xD31F
    real = [[UUID(int=10)], [UUID(int=20), UUID(int=21), UUID(int=22), UUID(int=23)]]
    assert history._real_id(drawn, real) == drawn
    assert history._real_id(history._StandIns(1).take(4)[3], real) == UUID(int=23)


def test_payments_stay_inside_the_history(test_dataset: Dataset) -> None:
    pop, history = test_dataset.population, test_dataset.history
    assert history.payments
    assert all(pop.history_start <= p.initiated_at < pop.history_end for p in history.payments)
    assert all(p.origin == "SIM_HISTORY" for p in history.payments)


def test_routine_rate_follows_the_gamma_poisson_model(test_dataset: Dataset) -> None:
    """λ ~ Gamma(2, 0.3) per day: 0.6 payments per customer per day on average; a few are not
    made because the payer cannot fund them. Payees saved during the history take a share of
    those payments rather than adding to them (#166), so only their first payments come on top."""
    pop, history = test_dataset.population, test_dataset.history
    customer_payments = [p for p in history.payments if p.device_id is not None]
    days = (pop.history_end - pop.history_start).days
    rate = len(customer_payments) / len(pop.customers) / days
    assert 0.45 < rate < 0.65


def test_the_ledger_is_double_entry_and_balances_never_go_negative(test_dataset: Dataset) -> None:
    history = test_dataset.history
    executed = {p.id: p for p in history.payments if p.status == "EXECUTED"}
    entries = Counter(e.payment_id for e in history.ledger)
    assert set(entries) == set(executed)
    assert set(entries.values()) == {2}
    assert sum(e.delta_paise for e in history.ledger) == 0
    assert all(e.balance_after_paise >= 0 for e in history.ledger)
    assert min(history.balances.values()) >= 0
    for e in history.ledger:
        assert abs(e.delta_paise) == executed[e.payment_id].amount_paise


def _hesitant(t: SessionTelemetry, th: ClassifierThresholds) -> bool:
    return t.paste_on_account_field or t.max_field_dwell_s > th.paste_or_dwell_max_field_dwell_s


def test_telemetry_reproduces_the_routine_targets_through_the_classifiers(
    config: GeneratorConfig, kb: KnowledgeBase
) -> None:
    """docs/14 §5.1: GENUINE_ROUTINE outcome rates, read back with the docs/08 §5 rules."""
    th = kb.config.classifiers
    targets = load_config().telemetry_targets[ScenarioType.GENUINE_ROUTINE]
    telemetry = generate_dataset(config, "test", kb=kb).history.telemetry
    n = len(telemetry)
    hesitant = sum(_hesitant(t, th) for t in telemetry) / n
    cadence = sum(t.typing_cadence_z > th.cadence_mismatch_z for t in telemetry) / n
    remote = sum(t.remote_access_active or t.screen_share_active for t in telemetry) / n
    unknown_call = sum(t.on_call and t.call_counterparty_known is False for t in telemetry) / n
    assert hesitant == pytest.approx(targets.paste_or_long_dwell, abs=0.015)
    assert cadence == pytest.approx(targets.cadence_mismatch, abs=0.01)
    assert remote == pytest.approx(targets.remote_access_active, abs=0.005)
    assert unknown_call == pytest.approx(targets.on_call_unknown_number, abs=0.015)
    assert all(t.session_duration_s > 0 and t.max_field_dwell_s >= 0 for t in telemetry)


def test_truth_and_labels(test_dataset: Dataset) -> None:
    history = test_dataset.history
    assert {t.payment_id for t in history.payment_truth} == {p.id for p in history.payments}
    instances = {i.id: i for i in history.scenario_instances}
    genuine = {"GENUINE_ROUTINE", "GENUINE_UNUSUAL"}
    for t in history.payment_truth:
        assert t.is_fraud == (instances[t.scenario_instance_id].scenario_type not in genuine)
    fraud = {str(t.payment_id) for t in history.payment_truth if t.is_fraud}

    # Released genuine customer payments mature as GENUINE after 7 days on `test` (docs/14 §7);
    # held ones are never investigated, so they get no label (selective labels).
    customer_payments = {
        str(p.id): p for p in history.payments if p.device_id is not None and str(p.id) not in fraud
    }
    labels = [label for label in history.labels if label.subject_id not in fraud]
    released = {pid for pid, p in customer_payments.items() if p.status == "EXECUTED"}
    assert {label.subject_id for label in labels} == released
    for label in labels:
        assert label.label_source is LabelSource.NO_COMPLAINT_60D
        assert (label.due_at - customer_payments[label.subject_id].initiated_at).days == 7


def test_salaries_arrive_monthly(config: GeneratorConfig, kb: KnowledgeBase) -> None:
    """The `test` history (21 days in June) has no 1st of the month; a longer one does."""
    pop_end = config.fixed_history_end
    longer = config.model_copy(
        update={
            "profiles": {
                **config.profiles,
                "test": config.profiles["test"].model_copy(update={"history_days": 45}),
            }
        }
    )
    history = generate_dataset(longer, "test", kb=kb).history
    payroll = {a.id for a in history.payroll_accounts}
    salaries = [p for p in history.payments if p.payer_account_id in payroll]
    assert salaries
    assert {p.initiated_at.astimezone(IST).day for p in salaries} == {1}
    assert all(p.channel == "NEFT" and p.status == "EXECUTED" for p in salaries)
    assert all(p.initiated_at < pop_end for p in salaries)


@pytest.mark.parametrize(
    ("kwargs", "decision"),
    [
        ({"payee_listed": True}, PaymentDecision.DECLINED),
        ({"payee_is_new": True, "amount_paise": 5_000_000}, PaymentDecision.HELD),
        ({"payee_is_new": True, "amount_paise": 4_999_999}, PaymentDecision.RELEASED),
        ({"device_is_new": True, "amount_paise": 1_000_000}, PaymentDecision.HELD),
        ({"device_is_new": True, "amount_paise": 999_999}, PaymentDecision.RELEASED),
        ({"channel": "UPI_COLLECT_APPROVAL", "amount_paise": 2_500_000}, PaymentDecision.HELD),
        ({"channel": "UPI_COLLECT_APPROVAL", "amount_paise": 2_499_999}, PaymentDecision.RELEASED),
        ({"amount_paise": 50_000_000}, PaymentDecision.RELEASED),
    ],
)
def test_b1_follows_docs_22_section_2(kwargs: dict[str, object], decision: PaymentDecision) -> None:
    b1 = LegacyPolicyConfig(
        hold_new_payee_min_inr=50_000,
        hold_new_device_min_inr=10_000,
        hold_collect_approval_min_inr=25_000,
        new_payee_hours=24,
        payee_baseline_days=30,
    )
    args: dict[str, object] = {
        "amount_paise": 100_000,
        "channel": "UPI_PUSH",
        "payee_listed": False,
        "payee_is_new": False,
        "device_is_new": False,
        **kwargs,
    }
    assert decide_b1(b1, **args) is decision  # type: ignore[arg-type]


def test_b1_config_matches_the_spec(config: GeneratorConfig) -> None:
    b1 = config.legacy_policy
    assert (
        b1.hold_new_payee_min_inr,
        b1.hold_new_device_min_inr,
        b1.hold_collect_approval_min_inr,
    ) == (50_000, 10_000, 25_000)
    assert (b1.new_payee_hours, b1.payee_baseline_days) == (24, 30)  # docs/13 §3


def test_exported_floats_are_platform_independent(test_dataset: Dataset) -> None:
    """FR-SIM-01: floats keep 6 decimals, so C-library last-bit differences never reach the
    export (docs/14 §3)."""
    floats = [
        value
        for rows in canonical_tables(test_dataset).values()
        for row in rows
        for value in row.values()
        if isinstance(value, float)
    ]
    assert floats
    assert all(value == round(value, 6) for value in floats)
    assert all(
        t.session_duration_s == round(t.session_duration_s, 6)
        for t in test_dataset.history.telemetry
    )


@pytest.fixture(scope="module")
def long_test(config: GeneratorConfig, kb: KnowledgeBase) -> Dataset:
    """The `test` population over a 150-day history: enough GENUINE_UNUSUAL events to count."""
    profiles = {
        **config.profiles,
        "test": config.profiles["test"].model_copy(update={"history_days": 150}),
    }
    return generate_dataset(config.model_copy(update={"profiles": profiles}), "test", kb=kb)


def _by_scenario(dataset: Dataset) -> dict[str, list[Payment]]:
    history = dataset.history
    kinds = {i.id: i.scenario_type for i in history.scenario_instances}
    scenario = {t.payment_id: kinds[t.scenario_instance_id] for t in history.payment_truth}
    out: dict[str, list[Payment]] = {}
    for p in history.payments:
        if p.device_id is not None:
            out.setdefault(scenario[p.id], []).append(p)
    return out


def test_genuine_unusual_rate_and_night_share(long_test: Dataset) -> None:
    """docs/14 §4: 150 per 10,000 payments; 30% at night."""
    sessions = _by_scenario(long_test)
    unusual = sessions["GENUINE_UNUSUAL"]
    per_10k = 10_000 * len(unusual) / sum(len(v) for v in sessions.values())
    assert 100 < per_10k < 200
    night = [p for p in unusual if p.initiated_at.astimezone(IST).hour in {22, 23, 0, 1, 2, 3, 4}]
    assert len(night) / len(unusual) == pytest.approx(0.30, abs=0.08)


def test_b1_holds_large_payments_to_new_payees_and_from_new_phones(
    long_test: Dataset, kb: KnowledgeBase
) -> None:
    """The new merchant is saved minutes before the payment and the new phone first seen
    minutes before it, so B1 (docs/22 §2) holds the large ones; nothing labels them."""
    history = long_test.history
    unusual = _by_scenario(long_test)["GENUINE_UNUSUAL"]
    held = [p for p in unusual if p.status == "HELD"]
    # About 40%: one-offs take at most 90% of the balance (#55), so poorer customers' ones
    # stay under B1's ₹50,000 new-payee threshold.
    assert len(held) > len(unusual) / 3
    assert all(p.amount_paise >= 1_000_000 for p in held)
    labelled = {label.subject_id for label in history.labels}
    assert not any(str(p.id) in labelled for p in held)
    devices = (*long_test.population.devices, *long_test.network.devices, *history.devices)
    seen = {d.id: d.first_seen_at for d in devices}
    assert all(seen[p.device_id] <= p.initiated_at for p in history.payments if p.device_id)
    assert all(p.added_at >= long_test.population.history_start for p in history.payees)
    # New phones: once per 400 days in the background, plus the unusual ones.
    assert len(history.devices) >= len(long_test.population.customers) * 150 / 400 * 0.6


def test_every_customer_session_starts_with_a_login(long_test: Dataset) -> None:
    pop, history = long_test.population, long_test.history
    sessions = [p for p in history.payments if p.device_id is not None]
    assert len(history.logins) == len(sessions)
    home = {c.id: c.home_city for c in (*pop.customers, *long_test.network.customers)}
    attackers = {p.device_id for p in _by_scenario(long_test)["ATO"]}
    prefixes: dict[UUID, str] = {}
    away = 0
    for login in history.logins:
        # ATO logins come from the attacker's device, in another city (docs/14 §4); the
        # customers' own logins come from home, or from where they travel to (#166).
        if login.device_id in attackers:
            assert login.city != home[login.customer_id]
        else:
            away += login.city != home[login.customer_id]
        assert login.ip_prefix24.startswith("10.") and login.ip_prefix24.endswith(".0/24")
        assert prefixes.setdefault(login.device_id, login.ip_prefix24) == login.ip_prefix24
    # A 2–7 day trip every 90 days or so: about 5% of the time away.
    assert 0.02 < away / len(history.logins) < 0.10


def test_the_device_prefix_cache_is_bounded() -> None:
    """#64: a long-running worker generates many datasets, so the /24 cache has a bound."""
    info = device_prefix24.cache_info()
    assert info.maxsize is not None and info.currsize <= info.maxsize


@pytest.mark.parametrize(
    ("added_days_ago", "ever_paid", "new"),
    [
        (31, False, False),  # saved over 30 days ago: established even if never paid
        (2, False, True),  # saved 2 days ago and never paid: new
        (2, True, False),
        (0.5, True, True),  # saved < 24 h ago: new even if paid
        (None, False, True),  # never saved
    ],
)
def test_payee_newness_follows_docs_13_section_3(
    config: GeneratorConfig, added_days_ago: float | None, ever_paid: bool, new: bool
) -> None:
    at = config.fixed_history_end
    added = None if added_days_ago is None else at - timedelta(days=added_days_ago)
    assert payee_is_new(config.legacy_policy, added_at=added, at=at, ever_paid=ever_paid) is new


def test_each_payee_is_saved_once(long_test: Dataset) -> None:
    """bank.payees is unique on (customer_id, account_id) (docs/17 §3)."""
    pairs = [
        (p.customer_id, p.account_id)
        for p in (*long_test.population.payees, *long_test.history.payees)
    ]
    assert len(pairs) == len(set(pairs))


def test_nothing_starts_before_the_history(long_test: Dataset) -> None:
    start, history = long_test.population.history_start, long_test.history
    assert all(login.at >= start for login in history.logins)
    assert all(p.added_at >= start for p in history.payees)
    assert all(d.first_seen_at >= start for d in history.devices)
