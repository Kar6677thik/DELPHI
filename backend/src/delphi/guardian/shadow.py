"""A SHADOW KB version evaluated on a decided session's observations (docs/11 §5, #119).

The shadow cannot choose its own probes: it sees the same sensing inputs and the same probe
outcomes, in the order they were observed. Its prior is built from the session's stored
``p_model`` and ``q`` under its own profile (a new typology takes part of the open mass, docs/06
§11), each completed probe's outcome updates it, and its decision is d*(posterior). It also
names the active probe it would have chosen first: its plan after the passive phase.

A source or outcome the shadow does not know is skipped; a source enabled only in the shadow
(such as ``COLLECT_INTENT_CHECK``) was never asked, so its effect shows only in the backtest and
after promotion (docs/11 §5).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from delphi.engine import build_prior
from delphi.engine.planner import SessionFacts
from delphi.engine.types import CompiledProfile
from delphi.guardian.procedure import final_decision, observe, plan_step
from delphi.guardian.store import ProbeMode, ProbeRunRecord, ProbeRunStatus


@dataclass(frozen=True, slots=True)
class ShadowResult:
    posterior: dict[str, float]
    decision: str
    would_select_first: str | None  # None: the shadow would have stopped without asking


def evaluate_shadow(
    profile: CompiledProfile,
    *,
    p_model: Mapping[str, float],
    anomaly_percentile: float,
    runs: Sequence[ProbeRunRecord],
    amount_paise: int,
    vulnerable: bool,
    facts: SessionFacts,
    rng_seed: int,
) -> ShadowResult:
    belief = build_prior(profile, dict(p_model), float(anomaly_percentile))
    done = [r for r in sorted(runs, key=lambda r: r.seq) if r.status is ProbeRunStatus.COMPLETED]
    passive = [r for r in done if r.mode is ProbeMode.PASSIVE]
    for run in passive:
        belief = _observed(profile, belief, run)
    plan = plan_step(
        profile,
        belief,
        amount_paise=amount_paise,
        vulnerable=vulnerable,
        facts=facts,
        # Only the sources the shadow has: one it dropped was skipped above, and has no budget.
        ran=tuple(r.probe_key for r in passive if r.probe_key in profile.sources),
        active=0,
        rng_seed=rng_seed,
        explore=False,  # its greedy choice: the shadow draws no exploration of its own
    )
    first = None if plan.is_stop else plan.action
    for run in done:
        if run.mode is not ProbeMode.PASSIVE:
            belief = _observed(profile, belief, run)
    decision, _ = final_decision(profile, belief, amount_paise=amount_paise, vulnerable=vulnerable)
    posterior = {h: float(p) for h, p in zip(profile.hypotheses, belief, strict=True)}
    return ShadowResult(posterior, decision, first)


def _observed(profile: CompiledProfile, belief: np.ndarray, run: ProbeRunRecord) -> np.ndarray:
    src = profile.sources.get(run.probe_key)
    if src is None or run.outcome is None or run.outcome not in src.outcomes:
        return belief
    return observe(profile, belief, run.probe_key, run.outcome)
