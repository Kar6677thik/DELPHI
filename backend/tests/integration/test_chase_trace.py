"""Tracing a reported fraud through the bank-visible ledger (docs/10 §2–3, FR-CHS-01, NFR-04)."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Connection, func, select

from delphi.chase import ledger
from delphi.chase.ledger import CASH_OUT_CHANNEL, STEP_ENTRIES, load_trace_inputs, visible_until
from delphi.chase.tracer import LedgerMove, SourcePayment, TraceResult, conservation_gap, trace
from delphi.kb.model import KnowledgeBase
from delphi.sim import api as bank
from delphi.sim import truth
from delphi.sim.dataset import generate_dataset
from delphi.sim.generator_config import load_generator_config
from delphi.sim.writer import write_dataset

from ._db import engine_as, upgrade
from .test_cases import T0, Env, env  # noqa: F401 - pytest fixtures
from .test_chase_liens import _account, _pay

NFR_04_SECONDS = 5.0
DEMO_CREATED_AT = datetime(2026, 11, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Traced:
    source: UUID
    mules: set[str]
    sources: list[SourcePayment]
    moves: list[LedgerMove]
    result: TraceResult
    elapsed_s: float
    full_scan: TraceResult  # the same trace over every ledger entry since the source
    every_fraud: tuple[int, float, int, int] | None = None  # (sources, s, entries, accounts)


def _full_scan_moves(conn: Connection, sources: list[SourcePayment], until: datetime) -> list:
    """Every visible ledger entry from the earliest source on: what the frontier read avoids."""
    e, p = bank.ledger_entries, bank.payments
    since = conn.execute(
        select(func.min(p.c.executed_at)).where(p.c.id.in_([s.payment_id for s in sources]))
    ).scalar_one()
    rows = conn.execute(
        select(
            e.c.id,
            e.c.at,
            e.c.payment_id,
            e.c.account_id,
            e.c.delta_paise,
            e.c.balance_after_paise,
            p.c.channel,
        )
        .join(p, p.c.id == e.c.payment_id)
        .where(e.c.at >= since, e.c.at < until)
    ).all()
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    return [
        LedgerMove(
            r.id,
            (r.at - epoch) // timedelta(microseconds=1),
            str(r.payment_id),
            str(r.account_id),
            r.delta_paise,
            r.balance_after_paise,
            r.channel,
        )
        for r in rows
    ]


def _trace_a_layered_fraud(
    create_database: Callable[[], str],
    kb: KnowledgeBase,
    profile: str,
    *,
    every_fraud: bool = False,
    step: int = STEP_ENTRIES,
) -> Traced:
    url = create_database()
    upgrade(url)
    sim = engine_as(url, "delphi_sim")
    with sim.begin() as conn:
        write_dataset(
            conn,
            generate_dataset(load_generator_config(), profile, kb=kb, created_at=DEMO_CREATED_AT),
        )
    # The test picks a fraud from the ground truth; the tracer itself sees only the bank.
    with sim.connect() as conn:
        p, pt, at = bank.payments, truth.payment_truth, truth.account_truth
        fwd, nxt = p.alias("fwd"), at.alias("nxt")
        mules = {
            str(m) for m in conn.execute(select(at.c.account_id).where(at.c.is_mule)).scalars()
        }
        # The largest executed fraud whose payee then layers it on to another mule (not every
        # fraud does: a mule may receive after its ring has finished moving money).
        source = conn.execute(
            select(p.c.id)
            .join(pt, pt.c.payment_id == p.c.id)
            .join(fwd, fwd.c.payer_account_id == p.c.payee_account_id)
            .join(nxt, nxt.c.account_id == fwd.c.payee_account_id)
            .where(
                pt.c.is_fraud,
                p.c.status == "EXECUTED",
                fwd.c.status == "EXECUTED",
                fwd.c.channel != CASH_OUT_CHANNEL,
                fwd.c.executed_at > p.c.executed_at,
                nxt.c.is_mule,
            )
            .order_by(p.c.amount_paise.desc(), p.c.id)
            .limit(1)
        ).scalar_one()
        frauds = (
            list(
                conn.execute(
                    select(p.c.id)
                    .join(pt, pt.c.payment_id == p.c.id)
                    .where(pt.c.is_fraud, p.c.status == "EXECUTED")
                ).scalars()
            )
            if every_fraud
            else []
        )
    sim.dispose()

    min_trace = int(kb.config.chase.min_trace_inr * 100)
    app = engine_as(url, "delphi_app")  # Chase runs with the bank's view only
    try:
        with app.connect() as conn:
            end = conn.execute(select(func.max(bank.ledger_entries.c.at))).scalar_one()
            until = visible_until(end + timedelta(seconds=1), 0)
            started = time.perf_counter()
            sources, moves = load_trace_inputs(
                conn, [source], until=until, min_trace_paise=min_trace, step=step
            )
            result = trace(
                sources, moves, min_trace_paise=min_trace, cash_out_channel=CASH_OUT_CHANNEL
            )
            elapsed = time.perf_counter() - started
            full = trace(
                sources,
                _full_scan_moves(conn, sources, until),
                min_trace_paise=min_trace,
                cash_out_channel=CASH_OUT_CHANNEL,
            )
            every = None
            if frauds:  # the heavy case: every reported fraud of the dataset in one trace
                started = time.perf_counter()
                many, all_moves = load_trace_inputs(
                    conn, frauds, until=until, min_trace_paise=min_trace, step=step
                )
                big = trace(
                    many, all_moves, min_trace_paise=min_trace, cash_out_channel=CASH_OUT_CHANNEL
                )
                seconds = time.perf_counter() - started
                assert conservation_gap(big) == 0
                assert big == trace(
                    many,
                    _full_scan_moves(conn, many, until),
                    min_trace_paise=min_trace,
                    cash_out_channel=CASH_OUT_CHANNEL,
                )
                every = (len(many), seconds, len(all_moves), len(big.depth))
    finally:
        app.dispose()
    return Traced(source, mules, sources, moves, result, elapsed, full, every)


def _check(t: Traced) -> None:
    assert [s.payment_id for s in t.sources] == [str(t.source)]
    result = t.result
    assert conservation_gap(result) == 0
    assert result.initial_paise == t.sources[0].amount_paise > 0
    first_hop = t.sources[0].payee_account_id
    assert result.depth[first_hop] == 1 and first_hop in t.mules
    reached = set(result.depth)
    assert reached - {first_hop}, "the taint should move on from the first hop"
    assert len(reached & t.mules) >= 2
    # Reading outwards from the frontier gives exactly what scanning the whole ledger gives.
    assert result == t.full_scan
    assert t.elapsed_s < NFR_04_SECONDS


@pytest.mark.benchmark
def test_a_reported_fraud_is_traced_into_the_mule_network(
    create_database: Callable[[], str], kb: KnowledgeBase
) -> None:
    _check(_trace_a_layered_fraud(create_database, kb, "test"))


@pytest.mark.parametrize("step", [5, 50, 200])
def test_any_step_size_gives_the_full_scan(
    create_database: Callable[[], str], kb: KnowledgeBase, step: int
) -> None:
    """#266: the loader reads in steps, and prunes between them; whatever the step, one fraud
    and every fraud at once trace exactly as over the whole ledger. Small steps cross step ends
    everywhere: payees credited past an end, an end brought forward, timestamp ties."""
    traced = _trace_a_layered_fraud(create_database, kb, "test", every_fraud=True, step=step)
    assert traced.result == traced.full_scan
    assert traced.every_fraud is not None  # its equality is asserted inside


@pytest.mark.skipif(
    os.environ.get("DELPHI_RUN_SLOW") != "1", reason="slow: set DELPHI_RUN_SLOW=1 to run"
)
@pytest.mark.benchmark
def test_nfr_04_on_the_demo_dataset(create_database: Callable[[], str], kb: KnowledgeBase) -> None:
    """NFR-04: a chase trace on the demo dataset takes 5 s or less."""
    traced = _trace_a_layered_fraud(create_database, kb, "demo", every_fraud=True)
    assert traced.every_fraud is not None
    n, seconds, entries, accounts = traced.every_fraud
    print(  # the timings are the PR's evidence
        f"demo, one fraud: {traced.elapsed_s:.3f} s, {len(traced.moves)} ledger entries read, "
        f"{len(traced.result.depth)} accounts reached; every fraud ({n} sources): "
        f"{seconds:.3f} s, {entries} entries, {accounts} accounts"
    )
    _check(traced)
    assert seconds < NFR_04_SECONDS


def test_nothing_to_trace(create_database: Callable[[], str]) -> None:
    url = create_database()
    upgrade(url)
    app = engine_as(url, "delphi_app")
    try:
        with app.connect() as conn:
            assert load_trace_inputs(
                conn, [UUID(int=1)], until=datetime.now(UTC), min_trace_paise=1
            ) == ([], [])
    finally:
        app.dispose()


def test_a_high_volume_account_is_read_only_while_it_holds_taint(
    env: Env,  # noqa: F811 - the imported fixture
) -> None:
    """#266: the taint passes through a busy merchant, whose proportional share of it shrinks
    with each payment out. Once that share is below the trace floor, the loader stops reading
    the merchant, and the trace is still the one over the whole ledger."""
    victim = _account(env, "DLPH", 10_000, customer=True)
    mule = _account(env, "DLPH", 0)
    merchant = _account(env, "DLPH", 100_000)
    shoppers, sink = _account(env, "DLPH", 1_000_000), _account(env, "XBK1", 0)
    source = _pay(env, victim, mule, 2_000, minutes=1_000)
    _pay(env, mule, merchant, 2_000, minutes=999)
    cycles = 100
    for i in range(cycles):  # the merchant's ordinary trade: money in, money out
        _pay(env, shoppers, merchant, 5_000, minutes=990 - 2 * i)
        _pay(env, merchant, sink, 5_000, minutes=989 - 2 * i)
    # A second fraud, later, through the same mule: the merchant is reached again after the
    # loader stopped reading it.
    later = _pay(env, victim, mule, 3_000, minutes=500)
    _pay(env, mule, merchant, 3_000, minutes=499)
    for i in range(5):
        _pay(env, merchant, sink, 5_000, minutes=490 - i)
    min_trace = 500 * 100
    with env.owner.connect() as conn:
        sources, moves = load_trace_inputs(
            conn, [source, later], until=T0, min_trace_paise=min_trace, step=10
        )
        full = _full_scan_moves(conn, sources, T0)
    read = [m for m in moves if m.account_id == str(merchant)]
    # Of the merchant's 207 entries: while its share of the first fraud stays at ₹500 or more
    # (about 28 trade cycles) plus the rest of that step, then the second fraud's credit and the
    # five payments after it. Without the pruning, all 207.
    assert len(read) == 69
    assert read[-1].at_us > read[cycles // 2].at_us  # read again once the taint came back
    assert trace(
        sources, moves, min_trace_paise=min_trace, cash_out_channel=CASH_OUT_CHANNEL
    ) == trace(sources, full, min_trace_paise=min_trace, cash_out_channel=CASH_OUT_CHANNEL)


def test_the_read_jumps_to_a_later_arrival(
    env: Env,  # noqa: F811 - the imported fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#266: while no account holds taint, the loader goes straight to the next arrival instead
    of stepping through a busy account's history before the taint reaches it."""
    victim = _account(env, "DLPH", 10_000, customer=True)
    small, merchant = _account(env, "DLPH", 0), _account(env, "DLPH", 100_000)
    shoppers, sink = _account(env, "DLPH", 1_000_000), _account(env, "XBK1", 0)
    early = _pay(env, victim, small, 100, minutes=1_000)  # below the floor: pruned at once
    history = 120
    for i in range(history):  # the merchant's trade before the second fraud
        _pay(env, shoppers, merchant, 1_000, minutes=990 - i)
    later = _pay(env, victim, merchant, 2_000, minutes=500)
    for i in range(3):
        _pay(env, merchant, sink, 5_000, minutes=490 - i)
    steps: list[datetime] = []
    step_end = ledger._step_end

    def counted(*args: Any) -> datetime:
        steps.append(args[2])
        return step_end(*args)

    monkeypatch.setattr(ledger, "_step_end", counted)
    min_trace = 500 * 100
    with env.owner.connect() as conn:
        sources, moves = load_trace_inputs(
            conn, [early, later], until=T0, min_trace_paise=min_trace, step=10
        )
        full = _full_scan_moves(conn, sources, T0)
    assert len(steps) <= 3  # not one per 10 entries of the merchant's history
    assert len([m for m in moves if m.account_id == str(merchant)]) == 4
    assert trace(
        sources, moves, min_trace_paise=min_trace, cash_out_channel=CASH_OUT_CHANNEL
    ) == trace(sources, full, min_trace_paise=min_trace, cash_out_channel=CASH_OUT_CHANNEL)
