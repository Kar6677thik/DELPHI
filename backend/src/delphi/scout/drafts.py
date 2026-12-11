"""Typology drafts: reading and editing them (docs/11 §3, docs/16 "Scout", FR-SCT-03, #118).

A draft's ``spec`` (``DraftSpec``) is the new typology as the FDE engineer shapes it:
- key, display name, description, colour, F3 stages, contexts;
- the likelihood rows for the new hypothesis, starting from the cluster's empirical rows;
- ``open_mass_share`` (default 0.5, docs/11 §3);
- the loss block, copied from ``APP_INVESTMENT`` until edited;
- the sources it enables that ACTIVE has disabled, with a row for every hypothesis.

**The candidate KB** is ACTIVE plus the draft: the new hypothesis appended to the hypothesis order,
and each enabled source switched on with the given rows. Every save is validated by the KB's own
rules (``delphi.kb.validate``); a draft that breaks one is refused with the issues, unsaved.

**A save** (``edit_draft``):
- takes the draft's ``version`` (If-Match, optimistic lock);
- increments ``revision`` and returns the draft to DRAFT;
- adds the editor to ``editors`` (four-eyes promotion, docs/05 §7); audited.

A PROMOTED, REJECTED or SUPERSEDED draft is final; a draft IN_SHADOW is not edited (its KB
version is live). A SUPERSEDED draft is a CANDIDATE a later ``RUN_SCOUT`` replaced (#255).

**Rows.** An enabled source needs a row for every hypothesis, the new key included (docs/11 §3);
a missing or unknown key is an issue. When ``likelihoods`` and ``enabled_sources`` both give the
new key's row for a source, ``enabled_sources`` wins: the cluster's empirical rows land in
``likelihoods`` for every source it observed, disabled ones included, and enabling a source is
where the engineer sets its row deliberately. Key uniqueness is checked against ACTIVE here; two
open drafts may claim one key, and promotion enforces it (docs/11 §6).

**Stored specs are read leniently** (no length limit, unknown fields kept), so a field a later
version adds, or a long suggested name, never breaks a read; edits are validated strictly.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from delphi.kb.issues import Issue
from delphi.kb.lifecycle import (
    ModelHypotheses,
    lifecycle_lock,
    promote,
    reject,
    shadow_version,
)
from delphi.kb.model import (
    Context,
    F3Stage,
    Hypothesis,
    Key,
    KnowledgeBase,
    LikelihoodRow,
    LossTable,
)
from delphi.kb.store import KbStatus, StoredVersion, get_version, insert_version
from delphi.kb.validate import validate_kb
from delphi.platform.audit import ActorType, record
from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, NotFoundError, ProblemCode, VersionConflictError
from delphi.probes.registry import CLASSIFIER_NAMES
from delphi.scout.tables import typology_drafts

DEFAULT_LOSS_FROM = "APP_INVESTMENT"  # docs/11 §3: the loss block's default
DEFAULT_OPEN_MASS_SHARE = 0.5  # docs/11 §3


class DraftStatus(StrEnum):
    CANDIDATE = "CANDIDATE"
    DRAFT = "DRAFT"
    BACKTESTED = "BACKTESTED"
    IN_SHADOW = "IN_SHADOW"
    PROMOTED = "PROMOTED"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"  # a CANDIDATE a later run replaced (#255)


EDITABLE = frozenset({DraftStatus.CANDIDATE, DraftStatus.DRAFT, DraftStatus.BACKTESTED})


class DraftSpec(BaseModel):
    """What a draft holds (``typology_drafts.spec``). ``name`` is the display name. Read
    leniently: unknown fields are kept and round-trip, and the name has no length limit here
    (``DraftPatch`` limits what an edit sets)."""

    model_config = ConfigDict(extra="allow")

    name: str = Field(min_length=1)
    key: Key | None = None
    description: str = ""
    color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    f3_stages: tuple[F3Stage, ...] = ()
    contexts: tuple[Context, ...] = ("OUTBOUND_PAYMENT",)
    likelihoods: dict[Key, LikelihoodRow] = Field(default_factory=dict)
    open_mass_share: float = Field(default=DEFAULT_OPEN_MASS_SHARE, ge=0, le=1)
    loss: LossTable | None = None  # None: APP_INVESTMENT's block
    # A source ACTIVE has disabled → a row for every hypothesis, the new key included.
    enabled_sources: dict[Key, dict[Key, LikelihoodRow]] = Field(default_factory=dict)
    outcome_profile: dict[str, dict[str, float]] = Field(default_factory=dict)  # the cluster's


class DraftPatch(BaseModel):
    """A partial update: the fields given replace the spec's (docs/16: partial update).
    ``open_mass_share: null`` puts the default back (docs/11 §3)."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    key: Key | None = None
    description: str | None = None
    color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    f3_stages: tuple[F3Stage, ...] | None = None
    contexts: tuple[Context, ...] | None = None
    likelihoods: dict[Key, LikelihoodRow] | None = None
    open_mass_share: float | None = Field(default=None, ge=0, le=1)
    loss: LossTable | None = None
    enabled_sources: dict[Key, dict[Key, LikelihoodRow]] | None = None


class DraftInvalidError(DelphiError):
    """The edited draft breaks KB rules; nothing was saved."""

    code = ProblemCode.VALIDATION_FAILED

    def __init__(self, issues: list[Issue]) -> None:
        super().__init__(f"The draft breaks {len(issues)} KB rule(s); it was not saved.")
        self.issues = issues


def candidate_kb(
    active: KnowledgeBase, spec: DraftSpec
) -> tuple[KnowledgeBase | None, list[Issue]]:
    """ACTIVE + the draft (docs/11 §3), or the issues that stop it being built."""
    issues: list[Issue] = []
    if spec.key is None:
        issues.append(Issue("spec.key", "DRAFT_KEY", "The typology needs a key."))
    elif spec.key in active.hypotheses:
        issues.append(Issue("spec.key", "DRAFT_KEY", f"{spec.key} is already a hypothesis."))
    if spec.color is None:
        issues.append(Issue("spec.color", "DRAFT_COLOR", "The typology needs a colour."))
    expected = set(active.hypotheses) | ({spec.key} if spec.key is not None else set())
    for source, rows in spec.enabled_sources.items():
        at = f"spec.enabled_sources.{source}"
        if source not in active.sources:
            issues.append(Issue(at, "DRAFT_SOURCE", "No such source."))
            continue
        if active.sources[source].enabled:
            issues.append(Issue(at, "DRAFT_SOURCE", "Already enabled."))
        unknown, missing = sorted(set(rows) - expected), sorted(expected - set(rows))
        if unknown:
            issues.append(Issue(at, "DRAFT_SOURCE", f"No such hypothesis: {', '.join(unknown)}."))
        if missing:
            issues.append(Issue(at, "DRAFT_SOURCE", f"A row is needed for: {', '.join(missing)}."))
    if spec.loss is None and DEFAULT_LOSS_FROM not in active.hypotheses:
        issues.append(
            Issue(
                "spec.loss",
                "DRAFT_LOSS",
                f"The draft needs a loss block: ACTIVE has no {DEFAULT_LOSS_FROM} to copy.",
            )
        )
    if issues:
        return None, issues
    assert spec.key is not None and spec.color is not None
    loss = spec.loss if spec.loss is not None else active.hypotheses[DEFAULT_LOSS_FROM].loss
    new_rows = dict(spec.likelihoods)
    hypotheses = dict(active.hypotheses)
    for source, rows in spec.enabled_sources.items():
        new_rows[source] = rows[spec.key]
        for h, row in rows.items():
            if h != spec.key:
                hyp = hypotheses[h]
                hypotheses[h] = hyp.model_copy(
                    update={"likelihoods": {**hyp.likelihoods, source: row}}
                )
    try:
        hypotheses[spec.key] = Hypothesis(
            key=spec.key,
            display_name=spec.name,
            kind="TYPOLOGY",
            contexts=spec.contexts,
            f3_stages=spec.f3_stages,
            color=spec.color,
            open_mass_share=spec.open_mass_share,
            description=spec.description,
            likelihoods=new_rows,
            loss=loss,
        )
    except ValidationError as err:
        return None, [
            Issue("spec." + ".".join(map(str, e["loc"])), "DRAFT_FIELD", e["msg"])
            for e in err.errors()
        ]
    sources = {
        k: s.model_copy(update={"enabled": True}) if k in spec.enabled_sources else s
        for k, s in active.sources.items()
    }
    kb = active.model_copy(
        update={
            "hypothesis_order": (*active.hypothesis_order, spec.key),
            "hypotheses": hypotheses,
            "sources": sources,
        }
    )
    return kb, validate_kb(kb, CLASSIFIER_NAMES)


def validate_draft(active: KnowledgeBase, spec: DraftSpec) -> list[Issue]:
    _kb, issues = candidate_kb(active, spec)
    return issues


def _row(session: Session, draft_id: UUID, *, lock: bool = False) -> Any:
    query = select(typology_drafts).where(typology_drafts.c.id == draft_id)
    row = session.execute(query.with_for_update() if lock else query).one_or_none()
    if row is None:
        raise NotFoundError("No typology draft with this id.")
    return row


def get_draft(session: Session, draft_id: UUID) -> Any:
    return _row(session, draft_id)


def list_drafts(
    session: Session,
    *,
    limit: int,
    status: DraftStatus | None = None,
    after: tuple[datetime, UUID] | None = None,
) -> list[Any]:
    """Newest edits first (keyset by ``(updated_at, id)``)."""
    t = typology_drafts.c
    query = select(typology_drafts)
    if status is not None:
        query = query.where(t.status == status.value)
    if after is not None:
        at, last = after
        query = query.where(or_(t.updated_at < at, and_(t.updated_at == at, t.id < last)))
    return list(session.execute(query.order_by(t.updated_at.desc(), t.id.desc()).limit(limit)))


def stored_spec(row: Any) -> DraftSpec:
    """The draft's spec; a CANDIDATE's (from RUN_SCOUT) holds name, likelihoods and the
    outcome profile only."""
    return DraftSpec.model_validate(row.spec)


def edit_draft(
    session: Session,
    clock: Clock,
    active: KnowledgeBase,
    draft_id: UUID,
    patch: DraftPatch,
    *,
    expected_version: int,
    by: UUID,
) -> Any:
    """docs/11 §3: apply ``patch``, validate ACTIVE + the result, and save it as the next
    revision (status DRAFT), in the caller's transaction."""
    row = _row(session, draft_id, lock=True)
    if row.version != expected_version:
        raise VersionConflictError("The draft changed since you loaded it; reload it first.")
    if DraftStatus(row.status) not in EDITABLE:
        raise DelphiError(
            f"A draft that is {row.status} cannot be edited.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    edits = patch.model_dump(mode="json", exclude_unset=True)
    if "open_mass_share" in edits and edits["open_mass_share"] is None:
        edits["open_mass_share"] = DEFAULT_OPEN_MASS_SHARE  # null: back to the default (#309)
    merged: Mapping[str, Any] = {**stored_spec(row).model_dump(mode="json"), **edits}
    try:
        spec = DraftSpec.model_validate(merged)
    except ValidationError as err:
        raise DraftInvalidError(
            [
                Issue("spec." + ".".join(map(str, e["loc"])), "DRAFT_FIELD", e["msg"])
                for e in err.errors()
            ]
        ) from None
    issues = validate_draft(active, spec)
    if issues:
        raise DraftInvalidError(issues)
    now = clock.now()
    editors = list(row.editors) if by in row.editors else [*row.editors, by]
    t = typology_drafts.c
    session.execute(
        update(typology_drafts)
        .where(t.id == draft_id)
        .values(
            spec=spec.model_dump(mode="json"),
            status=DraftStatus.DRAFT.value,
            revision=row.revision + 1,
            last_edited_by=by,
            editors=editors,
            updated_at=now,
            version=row.version + 1,
        )
    )
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(by),
        action="scout.draft.edited",
        entity_type="typology_draft",
        entity_id=str(draft_id),
        payload={"revision": row.revision + 1, "fields": sorted(patch.model_fields_set)},
    )
    return _row(session, draft_id)


BACKTESTABLE = frozenset({DraftStatus.DRAFT, DraftStatus.BACKTESTED})


def backtest_target(session: Session, active: KnowledgeBase, draft_id: UUID) -> Any:
    """The draft a backtest can run on (docs/11 §4): DRAFT or BACKTESTED (409 otherwise), and
    valid as ACTIVE + the draft (422 with the issues otherwise). Returns the row."""
    row = _row(session, draft_id)
    if DraftStatus(row.status) not in BACKTESTABLE:
        raise DelphiError(
            f"A draft that is {row.status} cannot be backtested; save it as a DRAFT first.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    issues = validate_draft(active, stored_spec(row))
    if issues:
        raise DraftInvalidError(issues)
    return row


def backtested_on(row: Any) -> int | None:
    """The ACTIVE version the draft's backtest replayed against (its report's
    ``kb_version_id``), if it has a report."""
    report = row.backtest_report or {}
    version = report.get("kb_version_id")
    return int(version) if version is not None else None


def backtest_is_stale(row: Any, active_id: int) -> bool:
    """The draft's report is of its current revision but ran against a version that is no
    longer ACTIVE: its comparison is with an old ACTIVE, so it is backtested again (#119)."""
    return row.backtested_revision == row.revision and backtested_on(row) != active_id


def record_backtest(
    session: Session,
    clock: Clock,
    draft_id: UUID,
    *,
    revision: int,
    report: Mapping[str, Any],
) -> bool:
    """Attach ``report`` to the draft and mark it BACKTESTED, only if it is still the revision
    the backtest ran on (an edit since makes the report stale: nothing is written). Audited."""
    t = typology_drafts.c
    now = clock.now()
    done = session.execute(
        update(typology_drafts)
        .where(
            t.id == draft_id,
            t.revision == revision,
            t.status.in_([s.value for s in BACKTESTABLE]),
        )
        .returning(t.id)
        .values(
            backtest_report=dict(report),
            backtested_revision=revision,
            status=DraftStatus.BACKTESTED.value,
            updated_at=now,
            version=t.version + 1,
        )
    ).first()
    if done is not None:
        record(
            session,
            clock,
            actor_type=ActorType.JOB,
            actor_id="RUN_BACKTEST",
            action="scout.draft.backtested",
            entity_type="typology_draft",
            entity_id=str(draft_id),
            payload={"revision": revision, "attributed": report.get("attributed")},
        )
    return done is not None


# ---------------------------------------------------------------------- shadow and promotion


def _transition(session: Session, clock: Clock, row: Any, by: UUID, **values: Any) -> None:
    session.execute(
        update(typology_drafts)
        .where(typology_drafts.c.id == row.id)
        .values(**values, updated_at=clock.now(), version=row.version + 1)
    )


def shadow_draft(
    session: Session,
    clock: Clock,
    active: StoredVersion,
    draft_id: UUID,
    *,
    expected_version: int,
    by: UUID,
) -> Any:
    """docs/11 §5: a BACKTESTED draft enters shadow. ACTIVE + the draft becomes a SHADOW KB
    version (parent: ACTIVE), and the draft is IN_SHADOW. The backtest must be of the current
    revision and against the version that is ACTIVE now (``KB_STALE_PARENT`` otherwise); at most
    one version is in shadow at a time (docs/07 §1). ``expected_version`` is
    the draft version the engineer reviewed: an edit or a backtest since then is a conflict, so
    a click never shadows a revision they did not see (#362)."""
    lifecycle_lock(session)
    row = _row(session, draft_id, lock=True)
    if row.version != expected_version:
        raise VersionConflictError(
            "The draft changed since you loaded it; reload it and review it again."
        )
    if DraftStatus(row.status) is not DraftStatus.BACKTESTED:
        raise DelphiError(
            f"A draft that is {row.status} cannot enter shadow; backtest it first.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    if row.backtested_revision != row.revision:
        raise DelphiError(
            "The backtest is of an earlier revision; backtest the current one first.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    if backtest_is_stale(row, active.id):
        raise DelphiError(
            f"The backtest ran against KB version {backtested_on(row)}, but version "
            f"{active.id} is ACTIVE now; backtest the draft again.",
            code=ProblemCode.KB_STALE_PARENT,
        )
    if shadow_version(session) is not None:
        raise DelphiError(
            "Another KB version is in shadow; promote or reject it first.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    spec = stored_spec(row)
    kb, issues = candidate_kb(active.kb, spec)
    if kb is None or issues:
        raise DraftInvalidError(issues)
    version_id = insert_version(
        session,
        clock,
        kb,
        status=KbStatus.SHADOW,
        change_summary=f"Typology {spec.key}: {spec.name} (draft {draft_id}, revision "
        f"{row.revision})",
        parent_id=active.id,
        created_by=by,
    )
    _transition(
        session,
        clock,
        row,
        by,
        status=DraftStatus.IN_SHADOW.value,
        shadow_kb_version_id=version_id,
    )
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(by),
        action="scout.draft.shadowed",
        entity_type="typology_draft",
        entity_id=str(draft_id),
        payload={"revision": row.revision, "kb_version_id": version_id},
    )
    return _row(session, draft_id)


def promote_draft(
    session: Session,
    clock: Clock,
    draft_id: UUID,
    *,
    by: UUID,
    demo: bool,
    model_hypotheses: ModelHypotheses,
) -> Any:
    """docs/11 §6: the draft's SHADOW version becomes ACTIVE, approved by someone who never
    edited any revision of it (four-eyes, even for an ADMIN), once it has enough shadow
    evaluations, its parent is still ACTIVE and its KB-only typologies keep the open-mass sum
    (docs/06 §11, under ``model_hypotheses``). The draft is PROMOTED, so its cluster's items
    leave the unexplained queue while ACTIVE has its typology (docs/11 §1, §6)."""
    lifecycle_lock(session)  # before the draft is read; `promote` takes it again (re-entrant)
    row = _row(session, draft_id, lock=True)
    if DraftStatus(row.status) is not DraftStatus.IN_SHADOW or row.shadow_kb_version_id is None:
        raise DelphiError(
            f"A draft that is {row.status} cannot be promoted; put it in shadow first.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    promoted = promote(
        session,
        clock,
        row.shadow_kb_version_id,
        by=by,
        demo=demo,
        model_hypotheses=model_hypotheses,
        not_by=row.editors,
    )
    _transition(session, clock, row, by, status=DraftStatus.PROMOTED.value, approved_by=by)
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(by),
        action="scout.draft.promoted",
        entity_type="typology_draft",
        entity_id=str(draft_id),
        payload={"kb_version_id": promoted.id},
    )
    return _row(session, draft_id)


SUPERSEDED_BY_REBASE = "superseded by rebase"  # docs/07 §1: the stale version's reason


def rebase_draft(
    session: Session, clock: Clock, active: StoredVersion, draft_id: UUID, *, by: UUID
) -> Any:
    """docs/07 §1 "Recreate on current ACTIVE" for a draft IN_SHADOW whose SHADOW version was
    built on a version that is no longer ACTIVE (a rollback or another promotion since, #352).
    The draft's revision is applied again to ACTIVE as a new SHADOW version (parent: ACTIVE);
    the stale one is REJECTED with the reason ``superseded by rebase``, and the draft stays
    IN_SHADOW on the new one, whose shadow evaluations start from none. The caller holds the
    lifecycle lock and read ``active`` under it. 409 unless the draft is IN_SHADOW on a stale
    parent; 422 with the issues if the draft breaks a KB rule against the new ACTIVE."""
    lifecycle_lock(session)  # re-entrant: before the draft row, as every lifecycle change
    row = _row(session, draft_id, lock=True)
    if DraftStatus(row.status) is not DraftStatus.IN_SHADOW or row.shadow_kb_version_id is None:
        raise DelphiError(
            f"A draft that is {row.status} has no shadow to recreate.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    stale = get_version(session, row.shadow_kb_version_id)
    if stale is None or stale.status is not KbStatus.SHADOW:
        raise DelphiError(
            f"KB version {row.shadow_kb_version_id} is no longer in shadow.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    if stale.parent_id == active.id:
        raise DelphiError(
            f"KB version {stale.id} is built on the ACTIVE version {active.id}; nothing to "
            "recreate.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    spec = stored_spec(row)
    kb, issues = candidate_kb(active.kb, spec)
    if kb is None or issues:
        raise DraftInvalidError(issues)
    # First: at most one SHADOW (a partial unique index).
    reject(session, clock, stale.id, by=by, reason=SUPERSEDED_BY_REBASE)
    version_id = insert_version(
        session,
        clock,
        kb,
        status=KbStatus.SHADOW,
        change_summary=f"Typology {spec.key}: {spec.name} (draft {draft_id}, revision "
        f"{row.revision}, rebased from version {stale.id})",
        parent_id=active.id,
        created_by=by,
    )
    _transition(session, clock, row, by, shadow_kb_version_id=version_id)
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(by),
        action="scout.draft.rebased",
        entity_type="typology_draft",
        entity_id=str(draft_id),
        payload={
            "revision": row.revision,
            "kb_version_id": version_id,
            "superseded": stale.id,
            "parent_id": active.id,
        },
    )
    return _row(session, draft_id)


REJECTABLE = EDITABLE | {DraftStatus.IN_SHADOW}


def reject_draft(session: Session, clock: Clock, draft_id: UUID, *, by: UUID, reason: str) -> Any:
    """docs/11 §2: reject a draft, with a reason. One in shadow takes its SHADOW version with
    it (REJECTED, docs/07 §1)."""
    if not reason.strip():
        raise DelphiError("A rejection needs a reason.", code=ProblemCode.VALIDATION_FAILED)
    # Before the draft row, as every change that touches kb_versions: the demo reset takes it
    # before its table locks, so the two queue instead of deadlocking (#352).
    lifecycle_lock(session)
    row = _row(session, draft_id, lock=True)
    if DraftStatus(row.status) not in REJECTABLE:
        raise DelphiError(
            f"A draft that is {row.status} cannot be rejected.",
            code=ProblemCode.INVALID_STATE_TRANSITION,
        )
    if DraftStatus(row.status) is DraftStatus.IN_SHADOW and row.shadow_kb_version_id is not None:
        reject(session, clock, row.shadow_kb_version_id, by=by, reason=reason)
    _transition(session, clock, row, by, status=DraftStatus.REJECTED.value, rejected_reason=reason)
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(by),
        action="scout.draft.rejected",
        entity_type="typology_draft",
        entity_id=str(draft_id),
        payload={"reason": reason},
    )
    return _row(session, draft_id)
