"""The off-policy evaluation table of a learning run (docs/12 §3, FR-LRN-03, #521).

``RUN_LEARNING`` builds it in the worker and stores it in the run's report, so the 1,000-resample
bootstrap never runs inside a request: ``GET /learning/ope`` reads the newest run's table.

The rounds are the labelled, decided sessions' first active probes, newest first, at most
``max_sessions`` of them. A round is left out, and counted, when its run has no propensity (no
exploration was configured), hasn't ended COMPLETED or TIMED_OUT, or its label names a hypothesis
its stored posterior lacks; and, as ``collect_rounds`` does, when the E rebuilt for an older run
disagrees with its log. Runs since migration 0036 store the planner's E, which is read as it is.

"Greedy under candidate KB" re-plans each context with the run's candidate KB, so it is not in
this table yet: ``pending_targets`` names it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import datetime
from typing import Any
from uuid import UUID

import numpy as np
from sqlalchemy.orm import Session

from delphi.engine import compile_profile
from delphi.guardian.api import FirstActiveProbe, first_active_probes
from delphi.kb.store import get_version
from delphi.learning.ope import (
    COUNTED_STATUSES,
    OpeConfig,
    Policy,
    RoundRow,
    collect_rounds,
    evaluate,
    first_choice,
    myopic_greedy,
    uniform,
)

GUARDIAN_PROFILE = "GUARDIAN_PAYMENT"  # docs/07: the decision profile Guardian sessions use
OTP_SOURCE = "OTP_STEP_UP"  # docs/12 §3 "OTP-first": KB v1's OTP probe

# docs/12 §3: the logged policy (its on-policy mean), then the target policies.
LOGGED = "logged"
TARGETS: tuple[tuple[str, Policy], ...] = (
    ("myopic VoI greedy", myopic_greedy),
    ("OTP-first (if eligible) else greedy", first_choice(OTP_SOURCE)),
    ("uniform over E", uniform),
)
PENDING_TARGETS = ("greedy under candidate KB",)


def ope_report(
    session: Session,
    *,
    config: OpeConfig,
    labels_of: Callable[[Sequence[UUID]], Mapping[UUID, str]],
    known_by: datetime,
    max_sessions: int,
    seed: int,
) -> dict[str, Any]:
    """The table for the rounds known by ``known_by``. ``labels_of`` gives each payment's
    hypothesis, by docs/05 §8's precedence, as a learning run reads labels."""
    found = first_active_probes(session, limit=max_sessions, known_by=known_by)
    labels = labels_of([p.payment_id for p in found])
    left_out = 0
    rows: list[RoundRow] = []
    profiles: dict[int, tuple[dict[str, int], float]] = {}
    for probe in found:
        row = _round(session, probe, labels.get(probe.payment_id), profiles)
        if row is None:
            left_out += 1
        else:
            rows.append(row)
    rounds = collect_rounds(rows, skip_invalid=True)
    rng = np.random.default_rng(seed)
    estimates = [evaluate(LOGGED, rounds.probes, None, config, rng)] + [
        evaluate(name, rounds.probes, policy, config, rng) for name, policy in TARGETS
    ]
    return {
        "sessions": len(found),
        "rounds": len(rounds.probes),
        "left_out": left_out + rounds.invalid,
        "rebuild_mismatch": rounds.rebuild_mismatch,
        "known_by": known_by.isoformat(),
        "estimates": [{**asdict(e), "status": e.status.value} for e in estimates],
        "pending_targets": list(PENDING_TARGETS),
        "config": asdict(config),
    }


def _round(
    session: Session,
    probe: FirstActiveProbe,
    label: str | None,
    profiles: dict[int, tuple[dict[str, int], float]],
) -> RoundRow | None:
    """The session's round, or None when docs/12 §3 leaves it out."""
    run = probe.run
    if label is None or run["propensity"] is None or run["status"] not in COUNTED_STATUSES:
        return None
    before, after = run["posterior_before"], run["posterior_after"]
    if before is None or after is None:
        return None
    if not before.get(label, 0) > 0 or not after.get(label, 0) > 0:
        return None  # the reward, log2 p'(h) − log2 p(h), needs both
    if probe.kb_version_id not in profiles:
        version = get_version(session, probe.kb_version_id)
        if version is None:
            return None
        compiled = compile_profile(version.kb, GUARDIAN_PROFILE)
        profiles[probe.kb_version_id] = (
            {k: s.tier_rank for k, s in compiled.sources.items()},
            compiled.exploration_epsilon,
        )
    tiers, epsilon = profiles[probe.kb_version_id]
    if any(c["source_key"] not in tiers for c in run["candidates"] or ()):
        return None
    return RoundRow(probe.session_id, run, label, tiers, epsilon)
