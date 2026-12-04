"""``RUN_LEARNING`` (docs/12 §2, FR-LRN-01/02, #120 part B).

**Input:** every decided Guardian session and every case in ACTIVE's lineage (ACTIVE and its
ancestors) that stored its prior and has a label, with its completed observations. A subject's
label is the one docs/05 §8's precedence ranks first; its subject is the payment (a session, a
payment-hold case) or the account (an account review). An observation already counted by an
earlier run (``learning_contributions``, keyed subject + source) is not counted again, so the
job is idempotent: a second run over the same labels learns nothing new.

**Update:** the latest ``holdout_share`` of the subjects by time are held out; the rest update
ACTIVE's likelihood rows (``delphi.learning.dirichlet``). The held-out subjects are scored under
ACTIVE and under the candidate (mean −ln P(h* | observations) from their stored priors).

**Output:** a CANDIDATE KB version (parent: ACTIVE) with the change summary docs/12 asks for, a
``learning_runs`` row with the diff report, and the contributions of the subjects it learned
from. A run with nothing new to learn stores its report and no version.

A payment case's own evidence counts under the case; its Guardian session's probes count under
the session. A payment case is not scored in the hold-out: its belief opens from its session's
posterior under another profile, which the score does not rebuild.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    Table,
    Text,
    select,
    tuple_,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session

from delphi.engine import CompiledProfile, compile_profile
from delphi.guardian.api import decided_sessions_with_prior, outcomes_by_session
from delphi.kb.store import KbStatus, StoredVersion, active_version, insert_version, kb_versions
from delphi.learning.dirichlet import (
    LabelledSubject,
    LearningParams,
    log_loss,
    split_holdout,
    update,
)
from delphi.navigator.api import case_profile, cases_with_prior, current_outcomes_by_case
from delphi.platform.audit import ActorType, record
from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.ids import uuid7
from delphi.platform.labels import labels
from delphi.sensing.api import label_precedence

GUARDIAN_PROFILE = "GUARDIAN_PAYMENT"
GUARDIAN_SESSION, CASE = "GUARDIAN_SESSION", "CASE"
PAYMENT, ACCOUNT = "PAYMENT", "ACCOUNT"
PAYMENT_HOLD = "PAYMENT_HOLD"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
TOP_ROWS = 20  # docs/12 §2: the rows that changed most
SELECTION_BIAS_NOTE = (
    "Likelihoods are conditional on the hypothesis, so the probe-selection policy does not "
    "bias them. Which subjects get labels does depend on the decisions taken; label coverage "
    "on held decisions keeps that bias small (docs/12 §2, §4)."
)

_meta = MetaData(schema="delphi")
learning_runs = Table(
    "learning_runs",
    _meta,
    Column("id", PG_UUID(as_uuid=True), primary_key=True),
    Column("job_id", PG_UUID(as_uuid=True)),
    Column("parent_kb_version_id", Integer, nullable=False),
    Column("candidate_kb_version_id", Integer),
    Column("report", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
learning_contributions = Table(
    "learning_contributions",
    _meta,
    Column("subject_type", Text, primary_key=True),
    Column("subject_id", PG_UUID(as_uuid=True), primary_key=True),
    Column("source_key", Text, primary_key=True),
    Column(
        "learning_run_id", PG_UUID(as_uuid=True), ForeignKey(learning_runs.c.id), nullable=False
    ),
)


@dataclass(frozen=True, slots=True)
class Gathered:
    subject: LabelledSubject
    profile_key: str | None  # None: not scored in the hold-out (a payment case)


def lineage(session: Session, active: StoredVersion) -> list[int]:
    """ACTIVE and its ancestors, ACTIVE first."""
    ids, parent = [active.id], active.parent_id
    k = kb_versions.c
    while parent is not None and parent not in ids:
        ids.append(parent)
        parent = session.execute(select(k.parent_id).where(k.id == parent)).scalar_one_or_none()
    return ids


def _labels(
    session: Session, subjects: Iterable[tuple[str, UUID]]
) -> dict[tuple[str, UUID], tuple[str, str]]:
    """Each subject's (hypothesis, label source) by docs/05 §8's precedence."""
    rank = {source: i for i, source in enumerate(label_precedence())}
    lb = labels.c
    wanted = list(dict.fromkeys(subjects))
    best: dict[tuple[str, UUID], tuple[int, str, str]] = {}
    for i in range(0, len(wanted), 1_000):
        chunk = wanted[i : i + 1_000]
        rows = session.execute(
            select(lb.subject_type, lb.subject_id, lb.hypothesis_key, lb.label_source).where(
                tuple_(lb.subject_type, lb.subject_id).in_(chunk)
            )
        )
        for r in rows:
            key = (r.subject_type, r.subject_id)
            score = rank.get(r.label_source, len(rank))
            if key not in best or score < best[key][0]:
                best[key] = (score, r.hypothesis_key, r.label_source)
    return {key: (h, source) for key, (_s, h, source) in best.items()}


def _counted(session: Session, keys: Sequence[tuple[str, UUID]]) -> set[tuple[str, UUID, str]]:
    lc = learning_contributions.c
    found: set[tuple[str, UUID, str]] = set()
    for i in range(0, len(keys), 1_000):
        chunk = keys[i : i + 1_000]
        rows = session.execute(
            select(lc.subject_type, lc.subject_id, lc.source_key).where(
                tuple_(lc.subject_type, lc.subject_id).in_(chunk)
            )
        )
        found.update((r.subject_type, r.subject_id, r.source_key) for r in rows)
    return found


def _case_subject(c: Any) -> tuple[str, UUID] | None:
    """The labelled subject of a case: its payment, else its account (docs/05 §8)."""
    if c.subject_payment_id is not None:
        return (PAYMENT, c.subject_payment_id)
    if c.subject_account_id is not None:
        return (ACCOUNT, c.subject_account_id)
    return None


def gather(session: Session, versions: Sequence[int], *, max_subjects: int) -> list[Gathered]:
    """The labelled sessions and cases of ``versions``, with their observations not yet
    counted. A subject left with no new observation is dropped."""
    decided = decided_sessions_with_prior(
        session, since=EPOCH, limit=max_subjects, kb_version_ids=versions
    )
    case_rows = cases_with_prior(session, since=EPOCH, limit=max_subjects, kb_version_ids=versions)
    outcomes = outcomes_by_session(session, [s.id for s in decided])
    evidence = current_outcomes_by_case(session, [c.id for c in case_rows])
    label_of = _labels(
        session,
        [(PAYMENT, s.payment_id) for s in decided]
        + [k for c in case_rows if (k := _case_subject(c)) is not None],
    )
    candidates: list[
        tuple[str, UUID, tuple[str, str], datetime, list[tuple[str, str]], Any, str | None]
    ] = []
    for s in decided:
        label = label_of.get((PAYMENT, s.payment_id))
        if label is not None:
            candidates.append(
                (
                    GUARDIAN_SESSION,
                    s.id,
                    label,
                    s.decided_at,
                    outcomes.get(s.id, []),
                    s,
                    GUARDIAN_PROFILE,
                )
            )
    for c in case_rows:
        subject = _case_subject(c)
        label = label_of.get(subject) if subject is not None else None
        if label is not None and c.opened_at is not None:
            scored = None if c.type == PAYMENT_HOLD else c.type
            candidates.append((CASE, c.id, label, c.opened_at, evidence.get(c.id, []), c, scored))
    counted = _counted(session, [(t, i) for t, i, *_rest in candidates])
    gathered: list[Gathered] = []
    for subject_type, subject_id, (
        hypothesis,
        source,
    ), at, observed, row, profile_key in candidates:
        fresh = tuple(
            (src, outcome)
            for src, outcome in observed
            if (subject_type, subject_id, src) not in counted
        )
        if not fresh:
            continue
        gathered.append(
            Gathered(
                LabelledSubject(
                    subject_type,
                    subject_id,
                    hypothesis,
                    source,
                    at,
                    fresh,
                    row.p_model,
                    row.anomaly_percentile,
                ),
                profile_key,
            )
        )
    return gathered


def run_learning(
    session: Session,
    clock: Clock,
    *,
    job_id: UUID | None,
    params: LearningParams,
    max_subjects: int,
) -> dict[str, Any]:
    """docs/12 §2 in the caller's transaction. Returns the ``learning_runs`` row's id and its
    report; stores a CANDIDATE version only if anything new was learned."""
    active = active_version(session)
    if active is None:
        raise DelphiError("No ACTIVE KB version.", code=ProblemCode.NOT_INITIALISED)
    gathered = gather(session, lineage(session, active), max_subjects=max_subjects)
    profile_key = {g.subject.subject_id: g.profile_key for g in gathered}
    train, held = split_holdout([g.subject for g in gathered], params.holdout_share)
    learned = update(active.kb, train, params)

    def scorer(kb: Any) -> Any:
        compiled: dict[str, CompiledProfile] = {}

        def profile_for(subject: LabelledSubject) -> CompiledProfile | None:
            key = profile_key.get(subject.subject_id)
            if key is None:
                return None
            if key not in compiled:
                compiled[key] = (
                    compile_profile(kb, key) if key == GUARDIAN_PROFILE else case_profile(kb, key)
                )
            return compiled[key]

        return profile_for

    parent_loss = log_loss(held, scorer(active.kb))
    candidate_loss = log_loss(held, scorer(learned.kb)) if learned.changes else parent_loss
    run_id = uuid7(unix_ms=int(clock.now().timestamp() * 1000))
    report: dict[str, Any] = {
        "subjects": learned.subjects,
        "observations": learned.observations,
        "held_out": len(held),
        "held_out_log_loss": {"parent": parent_loss, "candidate": candidate_loss},
        "rows_changed": len(learned.changes),
        "top_rows": [asdict(r) for r in learned.changes[:TOP_ROWS]],
        "rows": [asdict(r) for r in learned.changes],
        "params": {
            "decay": params.decay,
            "max_ess": params.max_ess,
            "holdout_share": params.holdout_share,
            "weights": dict(params.weights),
        },
        "selection_bias_note": SELECTION_BIAS_NOTE,
    }
    candidate_id = None
    if learned.changes:
        candidate_id = insert_version(
            session,
            clock,
            learned.kb,
            status=KbStatus.CANDIDATE,
            change_summary=(
                f"Learning run {run_id}: {learned.subjects} labelled subjects, "
                f"{learned.observations} observations"
            ),
            parent_id=active.id,
        )
    session.execute(
        learning_runs.insert().values(
            id=run_id,
            job_id=job_id,
            parent_kb_version_id=active.id,
            candidate_kb_version_id=candidate_id,
            report=report,
            created_at=clock.now(),
        )
    )
    contributed = sorted(
        {
            (s.subject_type, s.subject_id, src)
            for s in train
            for src, _o in s.observations
            if s.hypothesis in active.kb.hypotheses
        }
    )
    if contributed:
        session.execute(
            insert(learning_contributions)
            .values(
                [
                    {
                        "subject_type": t,
                        "subject_id": i,
                        "source_key": src,
                        "learning_run_id": run_id,
                    }
                    for t, i, src in contributed
                ]
            )
            .on_conflict_do_nothing()
        )
    record(
        session,
        clock,
        actor_type=ActorType.JOB,
        actor_id="RUN_LEARNING",
        action="learning.run.completed",
        entity_type="learning_run",
        entity_id=str(run_id),
        payload={"candidate_kb_version_id": candidate_id, "rows_changed": len(learned.changes)},
    )
    return {"learning_run_id": str(run_id), "candidate_kb_version_id": candidate_id, **report}
