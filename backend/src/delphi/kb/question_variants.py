"""Question variants drafted in the app and their review (docs/07 §9, docs/15, FR-KB-05, #110).

The in-app route for new wordings and translations of a question probe:

1. ``LLM_QUESTION_VARIANTS`` (``QuestionVariantsJob``) asks the model, through ``LlmService``,
   for one variant per language wanted, from the ACTIVE KB's canonical English variant (the
   lowest ``variant_id``). Each variant that passes docs/15 §5 is stored as PENDING_REVIEW. With
   no model (the kill switch, the budget, or every output failing validation), no variant is
   drafted: ``QUESTION_VARIANTS`` has no template.
2. An FDE reviews each one (``review``): APPROVE, optionally with an edited question text, or
   REJECT. Only PENDING_REVIEW variants can be reviewed, and every review is audited. An
   APPROVED variant that no KB version holds yet can be withdrawn (WITHDRAW, with a reason): it
   becomes REJECTED, so a batch it would break can go ahead without it.
3. "Approve batch" (``approve_batch``) adds every APPROVED variant not yet included to the
   ACTIVE KB's question bank, as APPROVED, and stores the result as a CANDIDATE KB version
   (parent = ACTIVE), validated as any KB version is. When the result breaks a KB rule, the
   422 names the variants at fault by id, for the FDE to withdraw.
4. An FDE promotes that CANDIDATE straight to ACTIVE (``kb.question_promotion``, #522).

Nothing in ``question_variants`` is ever served: the Guardian serves only the question bank of
the KB version a session is pinned to, so a variant reaches a customer only once a reviewed KB
version holding it is ACTIVE (FR-KB-05, docs/15 §1).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, cast, get_args
from uuid import UUID

from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    MetaData,
    Table,
    Text,
    and_,
    any_,
    bindparam,
    or_,
    select,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session, sessionmaker

from delphi.kb.issues import Issue
from delphi.kb.model import (
    KnowledgeBase,
    Language,
    QuestionBankEntry,
    QuestionOption,
    QuestionVariant,
)
from delphi.kb.store import (
    KbStatus,
    active_version,
    active_version_id,
    insert_version,
    kb_versions,
)
from delphi.kb.validate import validate_kb
from delphi.llm.port import Purpose
from delphi.llm.schemas import VARIANT_MAX_CHARS, QuestionVariants
from delphi.llm.service import LlmService
from delphi.llm.validators import variant_text_issues
from delphi.platform.audit import ActorType, record
from delphi.platform.clock import Clock
from delphi.platform.errors import (
    DelphiError,
    InvalidStateTransitionError,
    NotFoundError,
    ProblemCode,
)
from delphi.platform.ids import uuid7
from delphi.platform.jobs import JobContext, JobRegistry, JobType
from delphi.platform.logging import get_logger

log = get_logger(__name__)

metadata = MetaData(schema="delphi")

question_variants = Table(
    "question_variants",
    metadata,
    Column("id", PG_UUID(as_uuid=True), primary_key=True),
    Column("probe_key", Text, nullable=False),
    Column("language", Text, nullable=False),
    Column("text", Text, nullable=False),
    Column("options", JSONB, nullable=False),
    Column("status", Text, nullable=False),
    Column("generated_by", Text, nullable=False),
    Column("llm_call_id", PG_UUID(as_uuid=True)),
    Column("job_id", PG_UUID(as_uuid=True)),
    Column("reviewed_by", PG_UUID(as_uuid=True)),
    Column("reviewed_at", DateTime(timezone=True)),
    Column("included_in_kb_version", Integer),
    Column("created_at", DateTime(timezone=True), nullable=False),
    # The question drafted from (``source_sha256``); null for a variant drafted before 0032.
    Column("source_sha256", Text),
)

LANGUAGES: tuple[Language, ...] = get_args(Language)
CANONICAL_LANGUAGE: Language = "en"
APPROVED: Literal["APPROVED"] = "APPROVED"
_NUMBERED = re.compile(r"^(?P<prefix>.+)-(?P<lang>[a-z]{2})-(?P<n>\d+)$")
# How many of a batch's variant ids its response and its audit entry list, oldest first. Both
# carry the count too; the KB version holds every variant, and each variant records the version.
BATCH_IDS_SHOWN = 100


class VariantStatus(StrEnum):
    PENDING_REVIEW = "PENDING_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class GeneratedBy(StrEnum):
    HUMAN = "HUMAN"
    LLM = "LLM"


class Decision(StrEnum):
    APPROVE = "APPROVE"  # a PENDING_REVIEW variant
    REJECT = "REJECT"  # a PENDING_REVIEW variant
    WITHDRAW = "WITHDRAW"  # an APPROVED variant no KB version holds yet, with a reason


@dataclass(frozen=True, slots=True)
class VariantRecord:
    id: UUID
    probe_key: str
    language: Language
    text: str
    options: list[dict[str, str]]
    status: VariantStatus
    generated_by: GeneratedBy
    llm_call_id: UUID | None
    reviewed_by: UUID | None
    reviewed_at: datetime | None
    included_in_kb_version: int | None
    created_at: datetime

    @staticmethod
    def of(row: Any) -> VariantRecord:
        return VariantRecord(
            id=row.id,
            probe_key=row.probe_key,
            language=cast(Language, row.language),
            text=row.text,
            options=list(row.options),
            status=VariantStatus(row.status),
            generated_by=GeneratedBy(row.generated_by),
            llm_call_id=row.llm_call_id,
            reviewed_by=row.reviewed_by,
            reviewed_at=row.reviewed_at,
            included_in_kb_version=row.included_in_kb_version,
            created_at=row.created_at,
        )


@dataclass(frozen=True, slots=True)
class Batch:
    """What "approve batch" made: the CANDIDATE KB version, how many variants it holds, and the
    first ``BATCH_IDS_SHOWN`` of their ids, oldest first."""

    kb_version_id: int
    variant_count: int
    variant_ids: list[UUID]


def _active_kb(session: Session) -> tuple[int, KnowledgeBase]:
    active = active_version(session)
    if active is None:
        raise DelphiError("There is no ACTIVE KB version.", code=ProblemCode.NOT_INITIALISED)
    return active.id, active.kb


def canonical_variant(kb: KnowledgeBase, probe_key: str) -> QuestionVariant:
    """The probe's source for drafting and review: its APPROVED English variant with the lowest
    ``variant_id`` ("variant 1", docs/07 §9). 404 for a probe the question bank lacks."""
    entry = kb.question_bank.get(probe_key)
    english = sorted(
        (
            v
            for v in (entry.variants if entry is not None else ())
            if v.language == CANONICAL_LANGUAGE and v.status == APPROVED
        ),
        key=lambda v: v.variant_id,
    )
    if not english:
        raise NotFoundError(f"The question bank has no question probe {probe_key!r}.")
    return english[0]


def source_sha256(source: QuestionVariant) -> str:
    """The revision of a canonical question a variant is drafted from (#376): its text and its
    options' keys and meanings. A KB that rewords any of them gives another hash."""
    content = {"text": source.text, "options": [[o.key, o.text] for o in source.options]}
    canonical = json.dumps(content, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _current_source(kb: KnowledgeBase, probe_key: str) -> str | None:
    """``source_sha256`` of the probe's canonical question in ``kb``; None when it has none
    (the batch's KB validation names that variant)."""
    try:
        return source_sha256(canonical_variant(kb, probe_key))
    except NotFoundError:
        return None


def _payload(source: QuestionVariant, probe_key: str, languages: Sequence[str]) -> dict[str, Any]:
    return {
        "probe_key": probe_key,
        "text": source.text,
        "options": [{"key": o.key, "text": o.text} for o in source.options],
        "languages": list(languages),
    }


def store_drafts(
    session: Session,
    clock: Clock,
    *,
    probe_key: str,
    languages: Sequence[str],
    drafted: QuestionVariants,
    llm_call_id: UUID,
    job_id: UUID | None,
    source: str,
) -> list[UUID]:
    """Store the model's variants as PENDING_REVIEW: the first one for each language asked for,
    others dropped, each with ``source``, the ``source_sha256`` of the question drafted from.
    In the caller's transaction."""
    now = clock.now()
    wanted = set(languages)
    ids: list[UUID] = []
    for v in drafted.variants:
        if v.language not in wanted:
            continue
        wanted.discard(v.language)
        variant_id = uuid7()
        session.execute(
            question_variants.insert().values(
                id=variant_id,
                probe_key=probe_key,
                language=v.language,
                text=v.text,
                options=[{"key": o.key, "text": o.text} for o in v.options],
                status=VariantStatus.PENDING_REVIEW.value,
                generated_by=GeneratedBy.LLM.value,
                llm_call_id=llm_call_id,
                job_id=job_id,
                created_at=now,
                source_sha256=source,
            )
        )
        ids.append(variant_id)
    if ids:
        record(
            session,
            clock,
            actor_type=ActorType.SYSTEM,
            actor_id=None,
            action="question_variants.drafted",
            entity_type="question_probe",
            entity_id=probe_key,
            payload={"variant_ids": [str(i) for i in ids], "llm_call_id": str(llm_call_id)},
        )
    return ids


@dataclass(frozen=True, slots=True)
class QuestionVariantsJob:
    """``LLM_QUESTION_VARIANTS`` (``POST /question-bank/generate``, docs/04 §5.4): params
    ``{probe_key, languages}``. The model call runs outside any transaction. Idempotent: a retry
    finds the variants an earlier attempt committed (by ``job_id``), and the drafts are written
    only while this attempt still holds the job, so an attempt that lost its lease during the
    model call doesn't add a second set beside its successor's (#307 review). Nor are they
    written when the ACTIVE KB changed during the call, as a demo reset that deleted the version
    they were drafted from does (#372): they would be built from a question no longer asked."""

    sessions: sessionmaker[Session]
    clock: Clock
    llm: LlmService

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        probe_key = str(ctx.job.params["probe_key"])
        languages = [str(lang) for lang in ctx.job.params["languages"]]
        with self.sessions() as session:
            done = list(
                session.execute(
                    select(question_variants.c.id).where(question_variants.c.job_id == ctx.job.id)
                ).scalars()
            )
            if done:
                return {"drafted": len(done), "variant_ids": [str(i) for i in done]}
            drafted_from, kb = _active_kb(session)
            source = canonical_variant(kb, probe_key)
        generated = self.llm.generate(
            Purpose.QUESTION_VARIANTS, _payload(source, probe_key, languages)
        )
        if generated.parsed is None or not generated.call_ids:
            log.warning("kb.question_variants_none", probe_key=probe_key, languages=languages)
            return {"drafted": 0, "reason": "no model output passed validation"}
        with self.sessions.begin() as session:
            if not ctx.owns(session):
                return None  # the lease was lost: the attempt that holds the job drafts
            # The reset locks this table until it commits (docs/14 §10): take the drafts' lock
            # first, so the check below reads the ACTIVE KB after any reset in flight (#372).
            session.execute(sql_text("LOCK TABLE delphi.question_variants IN ROW EXCLUSIVE MODE"))
            if active_version_id(session) != drafted_from:
                log.info(
                    "kb.question_variants_kb_changed", probe_key=probe_key, kb_version=drafted_from
                )
                return {"drafted": 0, "reason": "the ACTIVE KB changed during the model call"}
            ids = store_drafts(
                session,
                self.clock,
                probe_key=probe_key,
                languages=languages,
                drafted=cast(QuestionVariants, generated.parsed),
                llm_call_id=generated.call_ids[-1],
                job_id=ctx.job.id,
                source=source_sha256(source),
            )
        return {"drafted": len(ids), "variant_ids": [str(i) for i in ids]}


def get_variant(session: Session, variant_id: UUID) -> VariantRecord | None:
    row = session.execute(
        select(question_variants).where(question_variants.c.id == variant_id)
    ).one_or_none()
    return VariantRecord.of(row) if row is not None else None


def list_variants(
    session: Session,
    *,
    status: VariantStatus | None,
    probe_key: str | None,
    limit: int,
    after: tuple[datetime, UUID] | None = None,
    included: bool | None = None,
) -> list[VariantRecord]:
    """Oldest first, keyset-paged on ``(created_at, id)``. ``included=False`` with
    ``status=APPROVED`` is what "Approve batch" would take."""
    q = question_variants.c
    query = select(question_variants).order_by(q.created_at, q.id).limit(limit)
    if status is not None:
        query = query.where(q.status == status.value)
    if included is not None:
        has_version = q.included_in_kb_version.is_not(None)
        query = query.where(has_version if included else ~has_version)
    if probe_key is not None:
        query = query.where(q.probe_key == probe_key)
    if after is not None:
        query = query.where(
            or_(q.created_at > after[0], and_(q.created_at == after[0], q.id > after[1]))
        )
    return [VariantRecord.of(r) for r in session.execute(query)]


def review(
    session: Session,
    clock: Clock,
    variant_id: UUID,
    decision: Decision,
    *,
    reviewer: UUID,
    edited_text: str | None = None,
    reason: str | None = None,
) -> VariantRecord:
    """APPROVE (optionally with an edited question text) or REJECT a PENDING_REVIEW variant, or
    WITHDRAW an APPROVED one that no KB version holds yet, with a reason; audited. 404 for an
    unknown variant, 409 for a variant in any other state, 422 for an edit on anything but an
    approval, an edited text that breaks docs/15 §5 rule 6, or a withdrawal without a reason (a
    reason goes with a withdrawal only)."""
    if edited_text is not None and decision is not Decision.APPROVE:
        raise DelphiError("Only an approval can edit the text.", code=ProblemCode.VALIDATION_FAILED)
    if (reason is not None) != (decision is Decision.WITHDRAW):
        raise DelphiError(
            "A withdrawal needs a reason, and only a withdrawal takes one.",
            code=ProblemCode.VALIDATION_FAILED,
        )
    q = question_variants.c
    row = session.execute(
        select(question_variants).where(q.id == variant_id).with_for_update()
    ).one_or_none()
    if row is None:
        raise NotFoundError(f"No question variant {variant_id}.")
    if reason is not None:
        return _withdraw(session, clock, row, by=reviewer, reason=reason)
    if row.status != VariantStatus.PENDING_REVIEW.value:
        raise InvalidStateTransitionError(f"The variant is already {row.status}.")
    text = row.text
    if edited_text is not None:
        text = edited_text.strip()
        issues = variant_text_issues(text)
        if not text or len(text) > VARIANT_MAX_CHARS:
            issues.append(f"must be 1 to {VARIANT_MAX_CHARS} characters")
        if issues:
            raise DelphiError(
                f"The edited text {', and '.join(issues)}.", code=ProblemCode.VALIDATION_FAILED
            )
    status = VariantStatus.APPROVED if decision is Decision.APPROVE else VariantStatus.REJECTED
    now = clock.now()
    session.execute(
        question_variants.update()
        .where(q.id == variant_id)
        .values(status=status.value, text=text, reviewed_by=reviewer, reviewed_at=now)
    )
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(reviewer),
        action="question_variant.reviewed",
        entity_type="question_variant",
        entity_id=str(variant_id),
        payload={
            "decision": decision.value,
            "probe_key": row.probe_key,
            "language": row.language,
            "edited": text != row.text,
            **({"original_text": row.text} if text != row.text else {}),
        },
    )
    reviewed = get_variant(session, variant_id)
    assert reviewed is not None
    return reviewed


def _withdraw(session: Session, clock: Clock, row: Any, *, by: UUID, reason: str) -> VariantRecord:
    """APPROVED → REJECTED, for a variant that no KB version holds yet: the FDE takes the
    approval back, so the next batch can go ahead without it (docs/07 §9, #307 review). The
    audit entry keeps what was approved: the text, who approved it, and when. ``row`` is locked."""
    if not reason.strip():
        raise DelphiError("A withdrawal needs a reason.", code=ProblemCode.VALIDATION_FAILED)
    if row.status != VariantStatus.APPROVED.value:
        raise InvalidStateTransitionError(
            f"Only an APPROVED variant can be withdrawn, and this one is {row.status}."
        )
    if row.included_in_kb_version is not None:
        raise InvalidStateTransitionError(
            f"The variant is in KB version {row.included_in_kb_version}. Reject that version "
            "instead: the variant then waits for the next batch, and can be withdrawn."
        )
    session.execute(
        question_variants.update()
        .where(question_variants.c.id == row.id)
        .values(status=VariantStatus.REJECTED.value, reviewed_by=by, reviewed_at=clock.now())
    )
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(by),
        action="question_variant.withdrawn",
        entity_type="question_variant",
        entity_id=str(row.id),
        payload={
            "reason": reason.strip(),
            "probe_key": row.probe_key,
            "language": row.language,
            "text": row.text,
            "approved_by": str(row.reviewed_by) if row.reviewed_by is not None else None,
            "approved_at": row.reviewed_at.isoformat() if row.reviewed_at is not None else None,
        },
    )
    withdrawn = get_variant(session, row.id)
    assert withdrawn is not None
    return withdrawn


def _next_variant_id(entry: QuestionBankEntry, language: str) -> str:
    """The next id in the entry's ``<prefix>-<language>-<n>`` series (``PQ-te-1`` after none)."""
    prefix = entry.probe_key
    numbers = [0]
    for v in entry.variants:
        m = _NUMBERED.match(v.variant_id)
        if m is None:
            continue
        prefix = m["prefix"]
        if m["lang"] == language:
            numbers.append(int(m["n"]))
    return f"{prefix}-{language}-{max(numbers) + 1}"


def with_variants(
    kb: KnowledgeBase, approved: Sequence[VariantRecord]
) -> tuple[KnowledgeBase, dict[UUID, str]]:
    """``kb`` with each approved variant appended, APPROVED, to its probe's question bank, and
    the ``variant_id`` each one was given. 422 ``KB_VALIDATION_FAILED`` naming the variants
    whose probe the question bank lacks."""
    bank = dict(kb.question_bank)
    missing = [v for v in approved if v.probe_key not in bank]
    if missing:
        raise DelphiError(
            "The ACTIVE KB has no question probe for these variants, so no version was made. "
            f"Withdraw them and approve the batch again: {_named(missing)}.",
            code=ProblemCode.KB_VALIDATION_FAILED,
        )
    given: dict[UUID, str] = {}
    for v in approved:
        entry = bank[v.probe_key]
        added = QuestionVariant(
            variant_id=_next_variant_id(entry, v.language),
            language=v.language,
            status=APPROVED,
            text=v.text,
            options=tuple(QuestionOption(key=o["key"], text=o["text"]) for o in v.options),
        )
        bank[v.probe_key] = entry.model_copy(update={"variants": (*entry.variants, added)})
        given[v.id] = added.variant_id
    return kb.model_copy(update={"question_bank": bank}), given


def _listed(items: Sequence[str]) -> str:
    """The first ``BATCH_IDS_SHOWN`` of ``items``, and how many more there are."""
    shown = "; ".join(items[:BATCH_IDS_SHOWN])
    more = len(items) - BATCH_IDS_SHOWN
    return f"{shown}; and {more} more" if more > 0 else shown


def _named(variants: Sequence[VariantRecord]) -> str:
    return _listed([f"{v.id} ({v.probe_key}, {v.language})" for v in variants])


def _offending(
    issues: Sequence[Issue], approved: Sequence[VariantRecord], given: Mapping[UUID, str]
) -> str:
    """The 422's detail: each issue under the variant it is about, by the variant's id (the
    FDE withdraws by it), not the ``variant_id`` the batch gave it (``PQ-te-1``)."""
    by_path = {f"question_bank/{v.probe_key}.yaml:{given[v.id]}": v for v in approved}
    found: list[str] = []
    for issue in issues:
        v = by_path.get(issue.path)
        about = f"variant {v.id} ({v.probe_key}, {v.language})" if v is not None else issue.path
        found.append(f"{about}: [{issue.code}] {issue.message}")
    return (
        "The approved variants break a KB rule, so no version was made. Withdraw the variants "
        f"named and approve the batch again: {_listed(found)}."
    )


def _refuse_reworded(rows: Sequence[Any], kb: KnowledgeBase) -> None:
    """422 when a variant was drafted from another revision of its question than the ACTIVE
    KB's (#376, docs/07 §9): its approval was given against wording the KB no longer has, even
    though its probe and option keys still match. It names each one, for the FDE to withdraw."""
    current = {p: _current_source(kb, p) for p in {r.probe_key for r in rows}}
    reworded = [
        f"variant {r.id} ({r.probe_key}, {r.language})"
        for r in rows
        if r.source_sha256 is not None
        and current[r.probe_key] is not None
        and r.source_sha256 != current[r.probe_key]
    ]
    if reworded:
        raise DelphiError(
            "The ACTIVE KB has reworded the question these approved variants were drafted from,"
            " so no version was made. Withdraw the variants named, draft them again from the"
            f" current question, and approve the batch again: {_listed(reworded)}.",
            code=ProblemCode.KB_VALIDATION_FAILED,
        )


def release_rejected(session: Session, kb_version_id: int) -> int:
    """The variants a rejected KB version included wait for the next batch again: their
    ``included_in_kb_version`` is cleared (docs/07 §9, "never lost silently"). The caller
    rejects the version in the same transaction, holding its row lock: the versions before the
    variants, as ``approve_batch`` and the demo reset lock them. Returns how many it released."""
    released = session.execute(
        question_variants.update()
        .where(question_variants.c.included_in_kb_version == kb_version_id)
        .values(included_in_kb_version=None)
    )
    return int(released.rowcount)  # type: ignore[attr-defined]


def approve_batch(
    session: Session, clock: Clock, *, user: UUID, classifiers: frozenset[str]
) -> Batch:
    """docs/07 §9 "Approve batch": every APPROVED variant not yet included goes into a new
    CANDIDATE KB version, parent = ACTIVE, validated as any KB version is. 409 when there is
    none; 422 ``KB_VALIDATION_FAILED`` when the result breaks a KB rule, naming each variant at
    fault by its id."""
    q = question_variants.c
    # The KB versions before the variants, the order the demo reset locks them in: locking the
    # variants first and then waiting to insert the version could deadlock with a reset that
    # holds the versions and waits for the variants (#307 review).
    session.execute(sql_text(f"LOCK TABLE {kb_versions.fullname} IN ROW EXCLUSIVE MODE"))
    # No cap on the batch: every row here was approved one by one by an FDE engineer, so the set
    # is as large as the reviews since the last batch, and the new version must hold them all.
    # What grows with it stays bounded: one array parameter below, and BATCH_IDS_SHOWN ids.
    rows = session.execute(
        select(question_variants)
        .where(q.status == VariantStatus.APPROVED.value, q.included_in_kb_version.is_(None))
        .order_by(q.created_at, q.id)
        .with_for_update()
    ).all()
    if not rows:
        raise InvalidStateTransitionError("No approved variant is waiting for a KB version.")
    approved = [VariantRecord.of(r) for r in rows]
    parent_id, kb = _active_kb(session)
    _refuse_reworded(rows, kb)
    candidate, given = with_variants(kb, approved)
    issues = validate_kb(candidate, classifiers)
    if issues:
        raise DelphiError(
            _offending(issues, approved, given), code=ProblemCode.KB_VALIDATION_FAILED
        )
    probes = sorted({v.probe_key for v in approved})
    version_id = insert_version(
        session,
        clock,
        candidate,
        status=KbStatus.CANDIDATE,
        change_summary=(
            f"{len(approved)} reviewed question variant(s) for {', '.join(probes)}"
            " (question bank, docs/07 §9)"
        ),
        parent_id=parent_id,
        created_by=user,
    )
    ids = [v.id for v in approved]
    # The rows locked above, by id in one array parameter. Not by status: a variant approved
    # since the select is APPROVED and unincluded too, but this version doesn't hold it.
    locked = any_(bindparam("ids", ids, type_=ARRAY(PG_UUID(as_uuid=True))))
    session.execute(
        question_variants.update().where(q.id == locked).values(included_in_kb_version=version_id)
    )
    shown = ids[:BATCH_IDS_SHOWN]
    record(
        session,
        clock,
        actor_type=ActorType.USER,
        actor_id=str(user),
        action="question_variants.batched",
        entity_type="kb_version",
        entity_id=str(version_id),
        payload={"variant_count": len(ids), "variant_ids": [str(i) for i in shown]},
    )
    return Batch(version_id, len(ids), shown)


def register_question_variant_jobs(
    registry: JobRegistry, *, sessions: sessionmaker[Session], clock: Clock, llm: LlmService
) -> None:
    registry.register(JobType.LLM_QUESTION_VARIANTS, QuestionVariantsJob(sessions, clock, llm))
