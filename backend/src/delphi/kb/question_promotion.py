"""Promoting a question-bank batch's CANDIDATE straight to ACTIVE (docs/07 §1 and §9, #522).

A batch may skip shadow because it changes no belief: it only adds wordings, each one approved by
an FDE. The guard checks exactly that, against the stored versions rather than how the batch
was made: the version differs from its parent only in variants added to existing questions, and
each added variant is one a review approved, word for word, and the version passes every KB rule
(``validate_kb``), as ``approve_batch`` checked when it made the version (#551).

The stale-parent rule is checked first, under the lifecycle lock. Sessions pin the ACTIVE
version when they start (docs/08 §2), so the next session can serve the new variants; a running
one keeps the version it started with.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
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
from delphi.kb.model import KnowledgeBase, QuestionVariant
from delphi.kb.question_variants import (
    APPROVED,
    BATCH_IDS_SHOWN,
    VariantStatus,
    question_variants,
)
from delphi.kb.store import KbStatus, StoredVersion, get_version
from delphi.kb.validate import validate_kb
from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, ProblemCode

Wording = tuple[str, str, str, tuple[tuple[str, str], ...]]  # probe, language, text, options


def _wording(probe_key: str, language: str, text: str, options: Iterable[Any]) -> Wording:
    return probe_key, language, text, tuple((o["key"], o["text"]) for o in options)


def added_variants(
    parent: KnowledgeBase, version: KnowledgeBase
) -> list[tuple[str, QuestionVariant]] | None:
    """The variants ``version`` appends to ``parent``'s questions, with their probe; None when it
    differs from ``parent`` in anything else."""
    if version.model_copy(update={"question_bank": parent.question_bank}) != parent:
        return None
    if version.question_bank.keys() != parent.question_bank.keys():
        return None
    added: list[tuple[str, QuestionVariant]] = []
    for probe_key, before in parent.question_bank.items():
        after = version.question_bank[probe_key]
        kept = len(before.variants)
        if after.model_copy(update={"variants": after.variants[:kept]}) != before:
            return None
        added += [(probe_key, v) for v in after.variants[kept:]]
    return added


def _refused(version_id: int, why: str) -> DelphiError:
    return DelphiError(
        f"KB version {version_id} cannot be promoted as a question-bank batch: {why}. Reject it "
        "and approve the batch again.",
        code=ProblemCode.KB_VALIDATION_FAILED,
    )


def promote_question_batch(
    session: Session,
    clock: Clock,
    version_id: int,
    *,
    by: UUID,
    model_hypotheses: ModelHypotheses,
    classifiers: frozenset[str],
) -> StoredVersion | None:
    """CANDIDATE → ACTIVE for a question-bank batch's version: 409 ``KB_STALE_PARENT`` once its
    parent is no longer ACTIVE, then 422 ``KB_VALIDATION_FAILED`` unless it only adds variants a
    review approved and passes every KB rule. None when no batch made the version, or when it is
    no longer CANDIDATE: the caller promotes it the usual way."""
    lifecycle_lock(session)
    version = get_version(session, version_id)
    if version is None or version.status is not KbStatus.CANDIDATE or version.parent_id is None:
        return None
    q = question_variants.c
    rows = session.execute(
        select(q.id, q.probe_key, q.language, q.text, q.options, q.status)
        .where(q.included_in_kb_version == version_id)
        .order_by(q.created_at, q.id)
    ).all()
    if not rows:
        return None
    require_active_parent(session, version_id)
    parent = get_version(session, version.parent_id)
    assert parent is not None  # ACTIVE, checked above
    added = added_variants(parent.kb, version.kb)
    if added is None:
        raise _refused(
            version_id, "it changes more than the variants added to its parent's questions"
        )
    in_version = Counter(
        _wording(probe, v.language, v.text, [{"key": o.key, "text": o.text} for o in v.options])
        for probe, v in added
        if v.status == APPROVED
    )
    approved = Counter(
        _wording(r.probe_key, r.language, r.text, r.options)
        for r in rows
        if r.status == VariantStatus.APPROVED.value
    )
    if in_version != approved or in_version.total() != len(added):
        raise _refused(version_id, "its added variants are not exactly the ones approved for it")
    issues = validate_kb(version.kb, classifiers)
    if issues:  # such as a variant_id used twice (QUESTION_VARIANT_DUPLICATE_ID)
        raise _refused(version_id, "it breaks a KB rule: " + "; ".join(map(str, issues[:5])))
    return activate_candidate(
        session,
        clock,
        version_id,
        by=by,
        model_hypotheses=model_hypotheses,
        audit={
            "question_variant_count": len(rows),
            "question_variant_ids": [str(r.id) for r in rows[:BATCH_IDS_SHOWN]],
        },
    )
