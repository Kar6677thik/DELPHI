"""Scored freeze candidates on a real database (docs/10 §4, FR-CHS-02, FR-CHS-03, #112): a chase
operation stores each candidate's p_present, p_mule, ERV, wrongful cost and net, ranked by net,
from the ledger, the active liens and the mule scorer."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from delphi.api.security import Principal
from delphi.chase import candidates as candidates_module
from delphi.chase import operations as operations_module
from delphi.chase.candidates import Scored, StoredMuleScores, _ledgers
from delphi.chase.tracer import TraceResult
from delphi.kb.store import active_version

from .test_cases import T0, Env, env, writer  # noqa: F401 - pytest fixtures
from .test_chase_liens import INR, _account, _pay, _post, _scam

# KB v1 `chase:` (kb/engine.yaml), restated so the expected values below are worked by hand.
KAPPA = 0.30
BASE_INR, RATE = 5_000, 0.02
INTERNAL_MIN, EXTERNAL_MIN = 1.0, 30.0  # the freeze latencies
MULE_DWELL_MIN, OTHER_DWELL_MIN = 20.0, 24 * 60.0  # the fallbacks under 3 credits


@dataclass
class FixedMule:
    """A mule scorer with the scores the test gives it."""

    scores: dict[UUID, float] = field(default_factory=dict)
    default: float | None = 0.9  # None: an account not in `scores` is not scored yet

    def p_mules(
        self, session: Session, accounts: Sequence[UUID], as_of: datetime
    ) -> dict[UUID, float]:
        known = {a: self.scores.get(a, self.default) for a in accounts}
        return {a: p for a, p in known.items() if p is not None}


FALLBACK = 0.1  # docs/13 §6 `mule_score_fallback` in these tests


def _scored(client: TestClient, mule: FixedMule) -> None:
    client.app.state.chase_candidates = Scored(mule, FALLBACK)  # type: ignore[attr-defined]


def test_candidates_are_scored_and_ranked_by_net(
    env: Env,  # noqa: F811 - the imported fixture
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """The internal mule (p_mule 0.9, a 60 s lien) outranks the external account (p_mule 0.2, a
    30 min ticket), though the external one holds more taint. Both have under 3 credits, so the
    dwell time is the KB fallback (20 min for a likely mule, else 24 h)."""
    client, _ = writer
    source, internal, external = _scam(env)
    _scored(client, FixedMule({internal: 0.9, external: 0.2}))
    created = _post(client, "/chase/operations", {"payment_ids": [str(source)]})
    assert created.status_code == 201, created.text
    first, second = created.json()["candidates"]

    assert (first["account_id"], first["rank"]) == (str(internal), 1)
    present = math.exp(-INTERNAL_MIN / MULE_DWELL_MIN)
    erv = round(80_000 * INR * present * (0.9 + 0.1 * KAPPA))
    wrongful = round(0.1 * (BASE_INR + RATE * 80_000) * INR)
    assert wrongful == 660 * INR  # 10% of (₹5,000 + 2% of ₹80,000)
    assert first["p_present"] == pytest.approx(present)
    assert first["p_mule"] == 0.9
    assert (first["erv_paise"], first["wrongful_cost_paise"]) == (erv, wrongful)
    assert first["net_paise"] == erv - wrongful and first["recommended"] is True
    assert (first["taint_paise"], first["balance_paise"]) == (80_000 * INR, 80_000 * INR)

    assert (second["account_id"], second["rank"]) == (str(external), 2)
    present = math.exp(-EXTERNAL_MIN / OTHER_DWELL_MIN)
    erv = round(120_000 * INR * present * (0.2 + 0.8 * KAPPA))
    wrongful = round(0.8 * (BASE_INR + RATE * 120_000) * INR)
    assert second["p_present"] == pytest.approx(present)
    assert (second["erv_paise"], second["wrongful_cost_paise"]) == (erv, wrongful)
    assert second["net_paise"] == erv - wrongful and second["recommended"] is True
    assert first["net_paise"] > second["net_paise"]


def test_the_dwell_time_comes_from_the_ledger(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """Three earlier credits each left after 10 minutes; the traced one is still there after 50.
    The median time to 80% out is 10 min, so τ = 10 / ln 2 and p_present = 2^(−1/10) for a 60 s
    lien."""
    client, _ = writer
    feeder = _account(env, "DLPH", 100_000, customer=True)
    mule = _account(env, "DLPH", 0)
    sink = _account(env, "XBK1", 0)
    for arrived in (300, 200, 100):
        _pay(env, feeder, mule, 1_000, minutes=arrived)
        _pay(env, mule, sink, 1_000, minutes=arrived - 10)
    source = _pay(env, feeder, mule, 40_000, minutes=50)
    _scored(client, FixedMule())
    op = _post(client, "/chase/operations", {"payment_ids": [str(source)]}).json()
    [candidate] = op["candidates"]
    assert candidate["account_id"] == str(mule)
    assert candidate["p_present"] == pytest.approx(2 ** (-INTERNAL_MIN / 10))


def test_money_already_under_a_lien_is_not_counted_again(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """docs/10 §4: lien_amount = min(T_now, headroom). Once a first operation's lien holds the
    mule's whole balance, a second operation over the same money has nothing left to recover:
    ERV 0, only the wrongful cost, so the candidate is not recommended. The first is closed
    before (a payment is in one OPEN chase at most, #559); its lien stays PLACED."""
    client, _ = writer
    mule = _account(env, "DLPH", 0)
    source = _pay(env, _account(env, "DLPH", 100_000, customer=True), mule, 40_000, minutes=50)
    _scored(client, FixedMule(default=0.6))
    first = _post(client, "/chase/operations", {"payment_ids": [str(source)]}).json()
    [candidate] = first["candidates"]
    assert candidate["recommended"] is True
    approved = _post(
        client, f"/chase/operations/{first['id']}/liens", {"candidate_ids": [candidate["id"]]}
    )
    assert approved.status_code == 200, approved.text
    assert _post(client, f"/chase/operations/{first['id']}/close", {}).status_code == 200

    second = _post(client, "/chase/operations", {"payment_ids": [str(source)]}).json()
    [again] = second["candidates"]
    assert again["balance_paise"] == 40_000 * INR  # the balance itself is unchanged
    assert again["erv_paise"] == 0
    assert again["wrongful_cost_paise"] == round(0.4 * BASE_INR * INR)
    assert again["net_paise"] < 0 and again["recommended"] is False


def _artifact(e: Env) -> UUID:
    """A model artifact row for the scores' foreign key."""
    artifact = uuid4()
    with e.owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO delphi.model_artifacts (id, kind, version, status, gate_passed,"
                " trained_at, training_cutoff, metrics, feature_list, blob, sha256)"
                " VALUES (:i, 'MULE', 1, 'ACTIVE', true, :t, :t, '{}', '[]', '', :h)"
            ),
            {"i": artifact, "t": T0 - timedelta(days=1), "h": hashlib.sha256(b"").digest()},
        )
    return artifact


def _score(e: Env, account: UUID, p_mule: float, computed_at: datetime, artifact: UUID) -> None:
    with e.owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO bank.account_scores (account_id, p_mule, computed_at,"
                " model_artifact_id) VALUES (:a, :p, :t, :m)"
            ),
            {"a": account, "p": p_mule, "t": computed_at, "m": artifact},
        )


def test_the_live_scores_are_read_on_the_operations_own_connection(
    env: Env,  # noqa: F811
) -> None:
    """#320 review: scoring takes no second connection. On a pool of one, held by the Chase
    session, every candidate gets its stored score in one read; a score computed after `now`
    is not known yet, and an unscored account takes the docs/13 §6 fallback."""
    artifact = _artifact(env)
    scored, late, unscored = (_account(env, "DLPH", 50_000) for _ in range(3))
    _score(env, scored, 0.85, T0 - timedelta(minutes=5), artifact)
    _score(env, late, 0.95, T0 + timedelta(minutes=1), artifact)
    one = create_engine(env.owner.url, pool_size=1, max_overflow=0, pool_timeout=1)
    try:
        with Session(one) as session:
            version = active_version(session)
            assert version is not None
            traced = TraceResult(
                initial_paise=150_000 * INR,
                taint_now={str(a): 50_000 * INR for a in (scored, late, unscored)},
                depth={str(a): 1 for a in (scored, late, unscored)},
            )
            got = Scored(StoredMuleScores(), p_mule_fallback=0.5).candidates(
                session, version.kb, traced, T0
            )
    finally:
        one.dispose()
    # Scored with the fallback, but stored as not scored, so nothing presents it as a score.
    p_mule = {c.account_id: c.p_mule for c in got}
    assert p_mule == {scored: 0.85, late: None, unscored: None}
    wrongful = {c.account_id: c.wrongful_cost_paise for c in got}
    assert wrongful[late] == wrongful[unscored]  # both scored with p_mule 0.5


def test_the_dwell_read_is_bounded_to_the_latest_entries(
    env: Env,  # noqa: F811
) -> None:
    """#320 review: each candidate's dwell is read from at most its latest entries, with the
    balance before the first of them as the opening balance."""
    feeder = _account(env, "DLPH", 100_000, customer=True)
    busy = _account(env, "DLPH", 0)
    for i in range(8):
        _pay(env, feeder, busy, 100 * (i + 1), minutes=100 - i)
    with env.sessions() as session:
        ledgers = _ledgers(session, [busy], since=T0 - timedelta(days=1), until=T0, limit=3)
    ledger = ledgers[busy]
    assert [m.delta_paise for m in ledger.moves] == [600 * INR, 700 * INR, 800 * INR]
    assert ledger.opening_paise == sum(100 * (i + 1) for i in range(5)) * INR


def test_the_visibility_lag_moves_the_dwell_window_and_the_censoring(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """docs/10 §2 with `eval`'s 5-minute lag: Chase sees the ledger up to now − 5 min. A credit
    that left 3 minutes ago is not visible yet, so it still counts as there, censored at
    now − 5, and the dwell window ends there too."""
    client, _ = writer
    for module in (candidates_module, operations_module):  # the trace and the scoring
        monkeypatch.setattr(module, "visibility_lag", lambda session, kb: 5.0)
    feeder = _account(env, "DLPH", 100_000, customer=True)
    mule = _account(env, "DLPH", 0)
    sink = _account(env, "XBK1", 0)
    for arrived in (300, 200):
        _pay(env, feeder, mule, 1_000, minutes=arrived)
        _pay(env, mule, sink, 1_000, minutes=arrived - 10)
    _pay(env, feeder, mule, 1_000, minutes=40)
    _pay(env, mule, sink, 1_000, minutes=3)  # out 37 min later, but not visible yet
    source = _pay(env, feeder, mule, 40_000, minutes=50)
    _scored(client, FixedMule())
    op = _post(client, "/chase/operations", {"payment_ids": [str(source)]}).json()
    [candidate] = op["candidates"]
    # Times out: 10, 10, and the source and the third credit censored at now − 5 (45 and 35
    # min): the median is (10 + 35) / 2 = 22.5. Without the lag the third credit is out after
    # 37 min, and the median would be 23.5.
    assert candidate["p_present"] == pytest.approx(2 ** (-INTERNAL_MIN / 22.5))


def test_an_unscored_account_is_ranked_with_the_fallback_but_shown_as_not_scored(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """#320 review: an account the sweep has not scored yet is scored with the docs/13 §6
    fallback, but its candidate stores no p_mule, and its lien's reasons say "not scored"
    rather than presenting the fallback as the account's score."""
    client, _ = writer
    mule = _account(env, "DLPH", 0)
    source = _pay(env, _account(env, "DLPH", 100_000, customer=True), mule, 40_000, minutes=50)
    _scored(client, FixedMule(default=None))
    op = _post(client, "/chase/operations", {"payment_ids": [str(source)]}).json()
    [candidate] = op["candidates"]
    assert candidate["p_mule"] is None
    # Ranked as p_mule = FALLBACK: the wrongful cost is (1 − 0.1) · (₹5,000 + 2% of the lien).
    assert candidate["wrongful_cost_paise"] == round(
        (1 - FALLBACK) * (BASE_INR + RATE * 40_000) * INR
    )
    approved = _post(
        client, f"/chase/operations/{op['id']}/liens", {"candidate_ids": [candidate["id"]]}
    )
    assert approved.status_code == 200, approved.text
    [lien] = approved.json()["liens"]
    assert "The account has no mule score yet (not scored)." in lien["recorded_reasons"]
    assert "The mule score is" not in lien["recorded_reasons"]
