"""The KB version lifecycle after creation (docs/07 §1, docs/11 §5–6, #119).

- **Shadow:** a SHADOW version is evaluated beside ACTIVE (docs/11 §5); its evaluations are
  ``shadow_evaluations`` rows. At most one version is SHADOW (a partial unique index).
- **Promote:** SHADOW → ACTIVE in one transaction: the previous ACTIVE becomes RETIRED, the
  version records its approver, and both changes are audited. It needs the version's parent to
  still be ACTIVE (``KB_STALE_PARENT``), enough shadow evaluations (``SHADOW_INSUFFICIENT``:
  ``scout.shadow_min_sessions``, ``…_demo`` in DEMO), and an approver the caller allows
  (``FOUR_EYES_REQUIRED``; the typology draft's editors for a draft, docs/11 §6).
  ``promote`` refuses a CANDIDATE: nothing moves a CANDIDATE to SHADOW.
- **Open mass:** every promotion (``promote``, ``activate_candidate``) checks, before the old
  ACTIVE is retired, that the version's KB-only typologies keep their open_mass_share sum at most
  0.9 under the sensing models ACTIVE now (docs/06 §11): 422 ``KB_VALIDATION_FAILED``. The caller
  passes which hypotheses each profile's ``p_model`` covers (``sensing.api.model_hypotheses``):
  ``kb`` cannot read the sensing models itself.
- **Activate a candidate:** CANDIDATE → ACTIVE directly (``activate_candidate``), which
  docs/07 §1 allows for learning runs, question-bank approvals and sensing-class updates, each
  behind its producer's own guard. Only learning runs use it so far (docs/12 §2); a
  question-bank batch's CANDIDATE waits for its own guarded promotion.
- **Rollback:** a RETIRED version becomes ACTIVE again, with a reason; the current ACTIVE
  becomes RETIRED. It runs the open-mass check too, under the sensing models ACTIVE now (#464).
- **Reject:** a CANDIDATE or SHADOW version becomes REJECTED. The question variants a
  question-bank batch put in it wait for the next batch again.

Every function runs in the caller's transaction and locks the rows it changes first.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    MetaData,
    Table,
    Text,
    cast,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session
from sqlalchemy.sql import Subquery

from delphi.kb.question_variants import release_rejected
from delphi.kb.store import KbStatus, StoredVersion, get_version, kb_versions
from delphi.kb.validate import open_mass_sum_issues
from delphi.platform.audit import ActorType, record
from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, NotFoundError, ProblemCode
from delphi.platform.locks import KB_LIFECYCLE_LOCK_KEY

shadow_evaluations = Table(
    "shadow_evaluations",
    MetaData(schema="delphi"),
    Column("id", BigInteger, primary_key=True),
    Column("kb_version_id", Integer, nullable=False),
    Column("subject_type", Text, nullable=False),
    Column("subject_id", PG_UUID(as_uuid=True), nullable=False),
    Column("posterior", JSONB, nullable=False),
    Column("decision", Text, nullable=False),
    Column("would_select_first", Text),
    Column("agrees", Boolean, nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
)


def lifecycle_lock(session: Session) -> None:
    """One lifecycle change at a time (docs/07 §1), taken before any state is read: two
    shadows at once would otherwise meet the one-SHADOW unique index as an error, and a
    promotion racing a rollback could find no ACTIVE version."""
    session.execute(select(func.pg_advisory_xact_lock(KB_LIFECYCLE_LOCK_KEY)))


# The subject the promotion minimum counts (docs/11 §6, ``shadow_min_sessions``): Guardian
# sessions. Case updates are evaluated too (docs/11 §5) and appear in the report, but a case
# follows its own session, so counting it as well would count one payment twice.
SESSION_SUBJECT = "GUARDIAN_SESSION"


def count_shadow_evaluations(session: Session, version_id: int) -> int:
    """How many Guardian sessions the version was evaluated on: a session evaluated more than
    once counts once."""
    s = shadow_evaluations.c
    subjects = (
        select(s.subject_id)
        .where(s.kb_version_id == version_id, s.subject_type == SESSION_SUBJECT)
        .distinct()
        .subquery()
    )
    return int(session.execute(select(func.count()).select_from(subjects)).scalar_one())


def shadow_minimum(active: StoredVersion, *, demo: bool) -> int:
    """docs/11 §6: how many shadow evaluations a promotion needs (fewer in DEMO mode)."""
    scout = active.kb.config.scout
    return scout.shadow_min_sessions_demo if demo else scout.shadow_min_sessions


def _locked(session: Session, version_id: int) -> Any:
    k = kb_versions.c
    row = session.execute(
        select(k.id, k.status, k.parent_id, k.created_by, k.activated_at, k.version)
        .where(k.id == version_id)
        .with_for_update()
    ).one_or_none()
    if row is None:
        raise NotFoundError(f"No KB version {version_id}.")
    return row


def _active(session: Session) -> Any:
    k = kb_versions.c
    row = session.execute(
        select(k.id, k.version).where(k.status == KbStatus.ACTIVE.value).with_for_update()
    ).one_or_none()
    if row is None:
        raise DelphiError("No ACTIVE KB version.", code=ProblemCode.NOT_INITIALISED)
    return row


def _stale(version_id: int, parent_id: int | None, active_id: int) -> DelphiError:
    return DelphiError(
        f"KB version {version_id} was built on version {parent_id}, but version "
        f"{active_id} is ACTIVE now; recreate it on the current ACTIVE.",
        code=ProblemCode.KB_STALE_PARENT,
    )


def require_active_parent(session: Session, version_id: int) -> None:
    """409 ``KB_STALE_PARENT`` unless the version's parent is ACTIVE. Call it holding the
    lifecycle lock, so a producer's own guard is not asked of a version that cannot be promoted
    anyway."""
    target = _locked(session, version_id)
    active = _active(session)
    if target.parent_id != active.id:
        raise _stale(version_id, target.parent_id, active.id)


ModelHypotheses = Mapping[str, Collection[str]]


def _check_open_mass(
    session: Session, version_id: int, model_hypotheses: ModelHypotheses, verb: str = "promoted"
) -> None:
    """docs/06 §11, before the old ACTIVE is retired: 422 ``KB_VALIDATION_FAILED`` when the
    version's KB-only typologies would share more than 0.9 of the open mass."""
    version = get_version(session, version_id)
    assert version is not None
    issues = open_mass_sum_issues(version.kb, model_hypotheses)
    if issues:
        raise DelphiError(
            f"KB version {version_id} cannot be {verb}: "
            + "; ".join(f"{i.path}: {i.message}" for i in issues)
            + " (docs/06 §11). Lower an open_mass_share, or train a sensing model that covers "
            "one of them.",
            code=ProblemCode.KB_VALIDATION_FAILED,
        )


def _wrong_state(version_id: int, status: str, wanted: str) -> DelphiError:
    return DelphiError(
        f"KB version {version_id} is {status}; this needs {wanted}.",
        code=ProblemCode.INVALID_STATE_TRANSITION,
    )


def _retire(session: Session, row: Any, now: datetime) -> None:
    session.execute(
        update(kb_versions)
        .where(kb_versions.c.id == row.id)
        .values(status=KbStatus.RETIRED.value, retired_at=now, version=row.version + 1)
    )


def promote(
    session: Session,
    clock: Clock,
    version_id: int,
    *,
    by: UUID,
    demo: bool,
    model_hypotheses: ModelHypotheses,
    not_by: Collection[UUID] = (),
) -> StoredVersion:
    """SHADOW → ACTIVE (docs/11 §6). ``not_by`` are the users who may not approve it;
    ``model_hypotheses`` are what each profile's ``p_model`` covers now, for the open-mass
    check."""
    lifecycle_lock(session)
    target = _locked(session, version_id)
    status = KbStatus(target.status)
    if status is KbStatus.CANDIDATE:
        raise DelphiError(
            f"KB version {version_id} is a CANDIDATE, and only a SHADOW version is promoted "
            "this way. A CANDIDATE goes straight to ACTIVE only through its producer's guarded "
            "promotion (docs/07 §1), which learning runs have and question-bank batches don't "
            "have yet.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    if status is not KbStatus.SHADOW:
        raise _wrong_state(version_id, status.value, "SHADOW")
    if by in set(not_by):
        raise DelphiError(
            "Four-eyes: someone who has not edited this change must approve it.",
            code=ProblemCode.FOUR_EYES_REQUIRED,
        )
    active = _active(session)
    if target.parent_id != active.id:
        raise _stale(version_id, target.parent_id, active.id)
    stored_active = get_version(session, active.id)
    assert stored_active is not None
    needed = shadow_minimum(stored_active, demo=demo)
    have = count_shadow_evaluations(session, version_id)
    if have < needed:
        raise DelphiError(
            f"KB version {version_id} has {have} shadow evaluations; promotion needs {needed}.",
            code=ProblemCode.SHADOW_INSUFFICIENT,
        )
    _check_open_mass(session, version_id, model_hypotheses)
    now = clock.now()
    _retire(session, active, now)  # first: exactly one ACTIVE (a partial unique index)
    session.execute(
        update(kb_versions)
        .where(kb_versions.c.id == version_id)
        .values(
            status=KbStatus.ACTIVE.value,
            approved_by=by,
            activated_at=now,
            version=target.version + 1,
        )
    )
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(by),
        action="kb.version.promoted",
        entity_type="kb_version",
        entity_id=str(version_id),
        payload={"retired": active.id, "shadow_evaluations": have, "required": needed},
    )
    promoted = get_version(session, version_id)
    assert promoted is not None
    return promoted


def activate_candidate(
    session: Session,
    clock: Clock,
    version_id: int,
    *,
    by: UUID,
    audit: dict[str, Any],
    model_hypotheses: ModelHypotheses,
) -> StoredVersion:
    """CANDIDATE → ACTIVE directly (docs/07 §1), for the producers allowed to skip shadow. The
    caller checks that the version is one of theirs, and its guard; ``audit`` goes in the audit
    entry. 409 ``KB_STALE_PARENT`` once its parent is no longer ACTIVE, 422
    ``KB_VALIDATION_FAILED`` when it breaks the open-mass sum under ``model_hypotheses``."""
    lifecycle_lock(session)
    target = _locked(session, version_id)
    if KbStatus(target.status) is not KbStatus.CANDIDATE:
        raise _wrong_state(version_id, target.status, "CANDIDATE")
    active = _active(session)
    if target.parent_id != active.id:
        raise _stale(version_id, target.parent_id, active.id)
    _check_open_mass(session, version_id, model_hypotheses)
    now = clock.now()
    _retire(session, active, now)  # first: exactly one ACTIVE (a partial unique index)
    session.execute(
        update(kb_versions)
        .where(kb_versions.c.id == version_id)
        .values(
            status=KbStatus.ACTIVE.value,
            approved_by=by,
            activated_at=now,
            version=target.version + 1,
        )
    )
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(by),
        action="kb.version.promoted",
        entity_type="kb_version",
        entity_id=str(version_id),
        payload={"retired": active.id, "from": KbStatus.CANDIDATE.value, **audit},
    )
    promoted = get_version(session, version_id)
    assert promoted is not None
    return promoted


def rollback(
    session: Session,
    clock: Clock,
    version_id: int,
    *,
    by: UUID,
    reason: str,
    model_hypotheses: ModelHypotheses,
) -> StoredVersion:
    """RETIRED → ACTIVE again (docs/07 §1), with a reason; the current ACTIVE is retired. 422
    ``KB_VALIDATION_FAILED`` when the version breaks the open-mass sum under the sensing models
    ACTIVE now, which may differ from the ones it served under (docs/06 §11, #464)."""
    if not reason.strip():
        raise DelphiError("A rollback needs a reason.", code=ProblemCode.VALIDATION_FAILED)
    lifecycle_lock(session)
    target = _locked(session, version_id)
    if KbStatus(target.status) is not KbStatus.RETIRED:
        raise _wrong_state(version_id, target.status, "RETIRED")
    if target.activated_at is None:
        # RETIRED without ever serving: a SHADOW the demo reset retired. Bringing it back would
        # skip promotion's four-eyes and shadow minimum.
        raise DelphiError(
            f"KB version {version_id} was never ACTIVE, so it cannot be rolled back to; "
            "promote it instead.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    active = _active(session)
    _check_open_mass(session, version_id, model_hypotheses, "rolled back to")
    now = clock.now()
    _retire(session, active, now)
    session.execute(
        update(kb_versions)
        .where(kb_versions.c.id == version_id)
        .values(
            status=KbStatus.ACTIVE.value,
            activated_at=now,
            retired_at=None,
            rollback_reason=reason,
            version=target.version + 1,
        )
    )
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(by),
        action="kb.version.rolled_back",
        entity_type="kb_version",
        entity_id=str(version_id),
        payload={"retired": active.id, "reason": reason},
    )
    restored = get_version(session, version_id)
    assert restored is not None
    return restored


def reject(
    session: Session, clock: Clock, version_id: int, *, by: UUID, reason: str | None = None
) -> None:
    """CANDIDATE or SHADOW → REJECTED (docs/07 §1). A question-bank batch's variants go back
    to waiting for the next batch (docs/07 §9)."""
    target = _locked(session, version_id)
    if KbStatus(target.status) not in (KbStatus.CANDIDATE, KbStatus.SHADOW):
        raise _wrong_state(version_id, target.status, "CANDIDATE or SHADOW")
    session.execute(
        update(kb_versions)
        .where(kb_versions.c.id == version_id)
        .values(status=KbStatus.REJECTED.value, version=target.version + 1)
    )
    release_rejected(session, version_id)
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(by),
        action="kb.version.rejected",
        entity_type="kb_version",
        entity_id=str(version_id),
        payload={"reason": reason},
    )


def shadow_version(session: Session) -> int | None:
    """The SHADOW version's id, if there is one (at most one, docs/07 §1)."""
    k = kb_versions.c
    return session.execute(
        select(k.id).where(k.status == KbStatus.SHADOW.value)
    ).scalar_one_or_none()


def _latest_evaluations(version_id: int) -> Subquery:
    """Each subject's latest evaluation of the version, so a subject evaluated more than once
    counts once."""
    s = shadow_evaluations.c
    return (
        select(
            s.id,
            s.subject_type,
            s.subject_id,
            s.posterior,
            s.decision,
            s.would_select_first,
            s.agrees,
            s.at,
        )
        .where(s.kb_version_id == version_id)
        .distinct(s.subject_type, s.subject_id)
        .order_by(s.subject_type, s.subject_id, s.at.desc(), s.id.desc())
        .subquery("latest")
    )


def _most_probable(posterior: Any) -> Any:
    """The hypothesis a posterior makes the most probable; a tie goes to the first key in
    alphabetical order, so the count is deterministic."""
    entry = func.jsonb_each_text(posterior).table_valued("key", "value").alias("entry")
    return (
        select(entry.c.key)
        .order_by(cast(entry.c.value, Float).desc(), entry.c.key)
        .limit(1)
        .scalar_subquery()
    )


def shadow_report(session: Session, version_id: int, *, disagreements: int = 50) -> dict[str, Any]:
    """docs/11 §5's shadow report for one SHADOW (or since promoted) version, aggregated in
    SQL over each subject's latest evaluation: the decision agreement rate with ACTIVE, the latest
    disagreements, and how many subjects the new typology explains (its hypothesis the most
    probable). Sources enabled only in the shadow were never asked while it was in shadow, so
    their effect is not in these figures."""
    version = get_version(session, version_id)
    if version is None:
        raise NotFoundError(f"No KB version {version_id}.")
    parent = get_version(session, version.parent_id) if version.parent_id is not None else None
    before = set(parent.kb.hypotheses) if parent is not None else set()
    new = sorted(set(version.kb.hypotheses) - before)
    shadow_only = sorted(
        key
        for key, src in version.kb.sources.items()
        if src.enabled
        and parent is not None
        and key in parent.kb.sources
        and not parent.kb.sources[key].enabled
    )
    latest = _latest_evaluations(version_id)
    # One statement, grouped by subject type, so the totals are the sums of the per-subject
    # counts: two statements could straddle a commit and disagree (#119).
    groups = session.execute(
        select(
            latest.c.subject_type,
            func.count().label("evaluations"),
            func.count().filter(latest.c.agrees).label("agreeing"),
            func.count().filter(_most_probable(latest.c.posterior).in_(new)).label("attributed"),
        ).group_by(latest.c.subject_type)
    ).all()
    by_subject = {str(g.subject_type): int(g.evaluations) for g in groups}
    evaluations = sum(by_subject.values())
    agreeing = sum(int(g.agreeing) for g in groups)
    attributed = sum(int(g.attributed) for g in groups)
    rows = session.execute(
        select(
            latest.c.subject_type,
            latest.c.subject_id,
            latest.c.decision,
            latest.c.would_select_first,
            latest.c.at,
        )
        .where(~latest.c.agrees)
        .order_by(latest.c.at.desc(), latest.c.id.desc())
        .limit(disagreements)
    ).all()
    return {
        "kb_version_id": version_id,
        "status": version.status.value,
        "evaluations": evaluations,
        # Sessions and cases apart: the promotion minimum counts sessions only (docs/11 §6).
        "evaluations_by_subject": by_subject,
        "agreeing": agreeing,
        "agreement_rate": agreeing / evaluations if evaluations else None,
        "new_hypotheses": new,
        "attributed_to_new": attributed,
        "disagreements": [
            {
                "subject_type": r.subject_type,
                "subject_id": str(r.subject_id),
                "shadow_decision": r.decision,
                "would_select_first": r.would_select_first,
                "at": r.at.isoformat(),
            }
            for r in rows
        ],
        "shadow_only_sources": shadow_only,
    }
