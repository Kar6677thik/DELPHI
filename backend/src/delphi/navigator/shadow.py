"""A KB version in shadow evaluated on a case update (docs/11 §5, #119).

docs/11 §5 evaluates the shadow "for every new Guardian session and every case update". The
Guardian evaluates it on each decided session (``guardian.service``); this is the case side. On
every evidence record and at the disposition, the shadow is evaluated on the same observations
the case has. It starts where the shadow left the case's Guardian session: that session's own
shadow evaluation stores the shadow's posterior. Then each of the case's current evidence
outcomes updates it under the shadow's case profile.

So the Navigator needs nothing from the Guardian (docs/04 §4.1): the starting point is the
stored row. A case with no Guardian session, or whose session was decided before this version
went into shadow, has no starting point and is not evaluated. A source or outcome the shadow
does not know is skipped, as on the session side.

Each evaluation stores a ``CASE`` row in ``shadow_evaluations``:
- the shadow's posterior and the decision it would recommend;
- the evidence source it would fetch next (``None`` once it holds the evidence sufficient);
- whether that decision agrees with ACTIVE's recommendation at the same moment.

Like the session side, it runs in a savepoint and never blocks the update: a failure is logged
and stores nothing.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from delphi.engine.belief import update as bayes_update
from delphi.kb.lifecycle import shadow_evaluations, shadow_version
from delphi.kb.store import get_version
from delphi.navigator.console import belief_vector, case_profile, console
from delphi.navigator.store import CaseRecord
from delphi.navigator.tables import evidence_records
from delphi.platform.logging import get_logger

log = get_logger(__name__)

CASE = "CASE"  # shadow_evaluations.subject_type (docs/17)
GUARDIAN_SESSION = "GUARDIAN_SESSION"  # the session side's subject_type


def record_case_shadow(
    session: Session,
    case: CaseRecord,
    *,
    vulnerable: bool,
    active_decision: str,
    at: datetime,
) -> None:
    """Evaluate the version in shadow, if there is one, on ``case`` as it now stands, and
    store the result. ``active_decision`` is ACTIVE's recommendation after the same update."""
    if case.guardian_session_id is None:
        return  # no session, so no shadow posterior to start from
    shadow_id = shadow_version(session)
    if shadow_id is None:
        return  # the usual case: nothing in shadow, and no savepoint
    try:
        with session.begin_nested():
            _evaluate(
                session,
                case,
                shadow_id,
                vulnerable=vulnerable,
                active_decision=active_decision,
                at=at,
            )
    except Exception:
        log.exception("navigator.shadow_evaluation_failed", case_id=str(case.id))


def _evaluate(
    session: Session,
    case: CaseRecord,
    shadow_id: int,
    *,
    vulnerable: bool,
    active_decision: str,
    at: datetime,
) -> None:
    s = shadow_evaluations.c
    start = session.execute(
        select(s.posterior)
        .where(
            s.kb_version_id == shadow_id,
            s.subject_type == GUARDIAN_SESSION,
            s.subject_id == case.guardian_session_id,
        )
        .order_by(s.at.desc(), s.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if start is None:
        return  # the session was decided before this version went into shadow
    version = get_version(session, shadow_id)
    if version is None:
        return
    profile = case_profile(version.kb, case.type.value)
    belief = belief_vector(profile, start)
    e = evidence_records.c
    records = session.execute(
        select(e.source_key, e.outcome)
        .where(e.case_id == case.id, e.superseded_by.is_(None))
        .order_by(e.requested_at, e.id)
    ).all()
    for source_key, outcome in records:
        src = profile.sources.get(source_key)
        if src is None or outcome not in src.outcomes:
            continue
        belief = bayes_update(belief, src.likelihood[src.outcomes.index(outcome)])
    posterior = {h: float(p) for h, p in zip(profile.hypotheses, belief, strict=True)}
    view = console(
        version.kb,
        profile,
        posterior=posterior,
        amount_paise=case.amount_at_stake_paise,
        vulnerable=vulnerable,
        protocol=case.protocol.value,
        observed=frozenset(r.source_key for r in records),
    )
    first = None
    if not view.evidence_sufficient:
        first = next((r.source_key for r in view.next_best_evidence if r.eligible), None)
    session.execute(
        shadow_evaluations.insert().values(
            kb_version_id=shadow_id,
            subject_type=CASE,
            subject_id=case.id,
            posterior=posterior,
            decision=view.recommended_decision,
            would_select_first=first,
            agrees=view.recommended_decision == active_decision,
            at=at,
        )
    )
