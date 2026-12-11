"""Promoting a learning run's CANDIDATE straight to ACTIVE (docs/12 §2, docs/07 §1, #120).

A learning candidate may skip shadow. The guard is its held-out log loss: a candidate that scores
worse than its parent (ACTIVE when the run ran) by more than
``learning_promotion_max_loss_increase`` nats needs an override reason, and so does one whose
run scored no held-out subject: it held nothing out, or held out only payment cases, which are
not scored (docs/12 §2). The run, the losses and any reason given go in the audit entry.

The stale-parent rule is checked first, under the lifecycle lock: a candidate that cannot be
promoted is told so, not asked for a reason. The open-mass check (docs/06 §11) runs in
``activate_candidate``, as for every promotion.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from delphi.kb.lifecycle import (
    ModelHypotheses,
    activate_candidate,
    lifecycle_lock,
    require_active_parent,
)
from delphi.kb.store import KbStatus, StoredVersion, get_version
from delphi.learning.run import learning_runs
from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, ProblemCode

# Losses are sums of float log terms: an increase that equals the limit must not read as over it.
INCREASE_TOLERANCE = 1e-9


@dataclass(frozen=True, slots=True)
class Guard:
    parent: float | None
    candidate: float | None
    max_increase: float

    @property
    def increase(self) -> float | None:
        if self.parent is None or self.candidate is None:
            return None
        return self.candidate - self.parent

    @property
    def needs_reason(self) -> bool:
        """Worse by more than the limit, or not scored at all (no scoreable held-out subject)."""
        return self.increase is None or self.increase > self.max_increase + INCREASE_TOLERANCE


def learning_run_of(session: Session, version_id: int) -> Any | None:
    """The learning run that produced ``version_id``, or None for any other version."""
    lr = learning_runs.c
    return session.execute(
        select(lr.id, lr.report).where(lr.candidate_kb_version_id == version_id)
    ).one_or_none()


def promote_learning_candidate(
    session: Session,
    clock: Clock,
    version_id: int,
    *,
    by: UUID,
    override_reason: str | None,
    max_increase: float,
    model_hypotheses: ModelHypotheses,
) -> StoredVersion | None:
    """CANDIDATE → ACTIVE for a learning run's version: 409 ``KB_STALE_PARENT`` once its parent
    is no longer ACTIVE, then 409 ``LEARNING_GUARD`` when the log-loss guard needs a reason and
    has none. None when no learning run produced the version, or when it is no longer CANDIDATE
    (one put in shadow is promoted the usual way, on its shadow evidence): the caller promotes it
    the usual way."""
    lifecycle_lock(session)
    run = learning_run_of(session, version_id)
    if run is None:
        return None
    version = get_version(session, version_id)
    if version is None or version.status is not KbStatus.CANDIDATE:
        return None
    require_active_parent(session, version_id)
    losses = run.report.get("held_out_log_loss", {})
    guard = Guard(losses.get("parent"), losses.get("candidate"), max_increase)
    reason = (override_reason or "").strip() or None
    if guard.needs_reason and reason is None:
        detail = (
            "its run scored no held-out subject (it held nothing out, or only payment cases, "
            "which are not scored)"
            if guard.increase is None
            else f"its held-out log loss is {guard.increase:.4f} nats worse than its parent's "
            f"(the limit is {max_increase})"
        )
        raise DelphiError(
            f"KB version {version_id} needs an override reason to be promoted: {detail}.",
            code=ProblemCode.LEARNING_GUARD,
        )
    return activate_candidate(
        session,
        clock,
        version_id,
        by=by,
        model_hypotheses=model_hypotheses,
        audit={
            "learning_run_id": str(run.id),
            "held_out_log_loss": {"parent": guard.parent, "candidate": guard.candidate},
            "max_increase": max_increase,
            "override_reason": reason,  # recorded whenever given, needed or not
        },
    )
