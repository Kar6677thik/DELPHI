"""#319: each active probe run stores the exploration set E the planner drew it from (docs/06
§10), so off-policy evaluation (docs/12 §3) reads E instead of rebuilding it from the rounded
candidates."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any
from uuid import UUID

import numpy as np
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from delphi.engine import CompiledProfile
from delphi.engine.planner import exploration_set, explore
from delphi.guardian import service as service_module
from delphi.guardian.service import NextProbe
from delphi.guardian.store import ProbeMode, SelectedBy, add_probe_run, list_probe_runs
from delphi.guardian.tables import probe_runs

from ..unit.test_planner import NEAR_ZERO_E, NEAR_ZERO_NETS, fix_nets
from .test_guardian_service import GENUINE, UNSURE, Env, FixedPrior, _run, make_env


@pytest.fixture
def env(create_database: Callable[[], str]) -> Iterator[Env]:
    yield from make_env(create_database)


def _stored(env: Env, run_id: UUID) -> Any:
    with env.owner.connect() as conn:
        return conn.execute(select(probe_runs).where(probe_runs.c.id == run_id)).one()


def _session_with_unrun(env: Env, guardian: CompiledProfile) -> tuple[UUID, list[str]]:
    """A session planned greedily, and the active sources it has not run yet."""
    svc = env.service(FixedPrior(GENUINE, q=1.0, p_mule=None), UNSURE, explore=False)
    result = _run(env, svc, env.payment(50_000))
    assert isinstance(result, NextProbe)
    with env.sessions() as s:
        ran = {r.probe_key for r in list_probe_runs(s, result.session.id)}
    unrun = [k for k, src in guardian.sources.items() if src.is_active and k not in ran]
    return result.session.id, unrun


def test_an_exploring_plan_stores_its_e_with_the_propensity(env: Env) -> None:
    svc = env.service(FixedPrior(GENUINE, q=1.0, p_mule=None), UNSURE)
    result = _run(env, svc, env.payment(50_000))
    assert isinstance(result, NextProbe) and result.plan is not None
    plan = result.plan
    assert plan.exploration_set is not None and plan.propensity is not None
    run = _stored(env, result.probe_run_id)
    assert run.exploration_set == list(plan.exploration_set)
    assert run.propensity == plan.propensity and run.probe_key in run.exploration_set


def test_a_greedy_plan_stores_no_e(env: Env) -> None:
    svc = env.service(FixedPrior(GENUINE, q=1.0, p_mule=None), UNSURE, explore=False)
    result = _run(env, svc, env.payment(50_000))
    assert isinstance(result, NextProbe)
    run = _stored(env, result.probe_run_id)
    assert run.propensity is None and run.exploration_set is None


def test_nets_that_round_badly_store_the_planners_own_e(
    env: Env, guardian: CompiledProfile
) -> None:
    """−0.4 paise is stored as 0 in the candidates but is not in E; 100.6 against 99.5 rounds to
    a tie that would change a*. The run keeps the planner's E and propensity, not a rebuild."""
    session_id, unrun = _session_with_unrun(env, guardian)
    by_tier = sorted(unrun, key=lambda k: (guardian.sources[k].tier_rank, k))
    low, high = by_tier[0], by_tier[-1]
    negative = by_tier[1]
    assert guardian.sources[low].tier_rank < guardian.sources[high].tier_rank
    net = {high: 100.6, low: 99.5, negative: -0.4}
    pool = exploration_set(guardian, net, high)
    assert negative not in pool and round(net[negative]) >= 0  # a rebuild would let it in
    chosen, selected_by, propensity = explore(guardian, net, high, np.random.default_rng(319))
    with env.sessions.begin() as s:
        run = add_probe_run(
            s,
            env.clock,
            session_id,
            probe_key=chosen,
            mode=ProbeMode.ACTIVE,
            selected_by=SelectedBy(selected_by.value),
            propensity=propensity,
            details={"exploration_set": list(pool)},
        )
    stored = _stored(env, run.id)
    assert tuple(stored.exploration_set) == pool
    assert stored.propensity == propensity


@pytest.mark.parametrize(
    ("mode", "propensity", "outside"),
    [
        (ProbeMode.ACTIVE, 0.5, True),  # E always holds the run's own probe
        (ProbeMode.ACTIVE, None, False),  # E goes with a propensity
        (ProbeMode.PASSIVE, None, False),  # passive probes are never selected
    ],
)
def test_the_database_refuses_an_e_that_does_not_fit_the_run(
    env: Env, guardian: CompiledProfile, mode: ProbeMode, propensity: float | None, outside: bool
) -> None:
    session_id, unrun = _session_with_unrun(env, guardian)
    key, other = unrun[0], unrun[1]
    with (
        pytest.raises(IntegrityError, match="probe_runs_exploration_set_logged"),
        env.sessions.begin() as s,
    ):
        add_probe_run(
            s,
            env.clock,
            session_id,
            probe_key=key,
            mode=mode,
            selected_by=SelectedBy.GREEDY if mode is ProbeMode.ACTIVE else None,
            propensity=propensity,
            details={"exploration_set": [other] if outside else [key]},
        )


def _seed_for(guardian: CompiledProfile, kind: str, action: str) -> int:
    """A session seed whose first active planning step (`active` = 0, docs/06 §10) explores or
    not, and lands on ``action``."""
    for seed in range(10_000):
        chosen, selected_by, _ = explore(
            guardian, NEAR_ZERO_NETS, NEAR_ZERO_E[0], np.random.default_rng([seed, 0])
        )
        if selected_by.value == kind and chosen == action:
            return seed
    raise AssertionError(f"no seed gives {kind} {action}")


@pytest.mark.parametrize(
    ("kind", "action"),
    [("GREEDY", NEAR_ZERO_E[0]), ("EXPLORE", NEAR_ZERO_E[1])],
)
def test_a_zero_stop_threshold_stores_an_e_holding_the_run_s_probe(
    env: Env,
    guardian: CompiledProfile,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    action: str,
) -> None:
    """#333 review: with a stop threshold of 0, a lower-tier net of −0.3 paise within 1 paise of
    a +0.6 best used to win the tie-break and fall outside E, so the run's insert broke the
    CHECK and the session took the fail-safe. Now the run is issued and stores E with it."""
    fix_nets(monkeypatch, NEAR_ZERO_NETS)
    seed = _seed_for(guardian, kind, action)
    plan_step = service_module.plan_step

    def zero_threshold(profile: CompiledProfile, belief: Any, **kw: Any) -> Any:
        kw["rng_seed"] = seed
        return plan_step(replace(profile, stop_epsilon_paise=0.0), belief, **kw)

    monkeypatch.setattr(service_module, "plan_step", zero_threshold)
    svc = env.service(FixedPrior(GENUINE, q=1.0, p_mule=None), UNSURE)
    result = _run(env, svc, env.payment(50_000))
    assert isinstance(result, NextProbe) and result.probe_key == action
    run = _stored(env, result.probe_run_id)
    eps = guardian.exploration_epsilon
    assert (run.selected_by, tuple(run.exploration_set)) == (kind, NEAR_ZERO_E)
    assert run.propensity == (1.0 - eps) * (action == NEAR_ZERO_E[0]) + eps / len(NEAR_ZERO_E)
