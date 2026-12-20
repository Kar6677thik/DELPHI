"""``RUN_LEARNING`` (docs/12 §2, FR-LRN-01/02, #120 part B).

**Input:** the decided Guardian sessions and the cases of ACTIVE's lineage (ACTIVE and its
ancestors) that stored their prior, have a completed observation and a label other than
UNEXPLAINED, and that no earlier run has read (``learning_contributions``). The filters run in
SQL, oldest first in keyset batches of ``BATCH``, up to ``max_subjects`` sessions and as many
cases per run, so every run moves through the backlog. A subject's label is the one docs/05
§8's precedence ranks first; its subject is the payment (a session, a payment-hold case) or the
account (an account review).

**Update:** the latest ``holdout_share`` of the subjects by time are held out; the rest update
the **base**: the newest learning candidate still CANDIDATE whose parent is ACTIVE, else ACTIVE
itself, so learning accumulates across runs until a candidate is promoted
(``delphi.learning.dirichlet``). The held-out subjects are scored under ACTIVE and under the new
candidate (mean −ln P(h* | observations) from their stored priors).

**Output:** a CANDIDATE KB version (parent: ACTIVE) that passes ``validate_kb``, with the change
summary docs/12 asks for; a ``learning_runs`` row with the diff report; and a contribution row
per (subject, source) it learned from. A held-out subject is not recorded, so a later run learns
from it. A run with nothing new to learn stores its report and no version.

A payment case's own evidence counts under the case; its Guardian session's probes count under
the session. A payment case is not scored in the hold-out: its belief opens from its session's
posterior under another profile, which the score does not rebuild.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    ColumnElement,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    Table,
    Text,
    and_,
    any_,
    bindparam,
    exists,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, insert
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session

from delphi.engine import CompiledProfile, compile_profile
from delphi.guardian.api import learnable_sessions, outcomes_by_session
from delphi.kb.model import UNEXPLAINED, KnowledgeBase
from delphi.kb.store import (
    KbStatus,
    StoredVersion,
    active_version,
    get_version,
    insert_version,
    kb_versions,
)
from delphi.kb.validate import validate_kb
from delphi.learning.dirichlet import (
    LabelledSubject,
    LearningParams,
    log_loss,
    split_holdout,
    update,
)
from delphi.learning.ope import OpeConfig
from delphi.learning.ope_report import ope_report
from delphi.navigator.api import case_profile, current_outcomes_by_case, learnable_cases
from delphi.platform.audit import ActorType, record
from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.ids import uuid7
from delphi.platform.jobs import Enqueued, JobStatus, JobType, enqueue
from delphi.platform.labels import labels
from delphi.platform.locks import LEARNING_REQUEST_LOCK_KEY, LEARNING_RUN_LOCK_KEY
from delphi.platform.tables import jobs
from delphi.probes.registry import CLASSIFIER_NAMES
from delphi.sensing.api import label_precedence

GUARDIAN_PROFILE = "GUARDIAN_PAYMENT"
GUARDIAN_SESSION, CASE = "GUARDIAN_SESSION", "CASE"
PAYMENT, ACCOUNT = "PAYMENT", "ACCOUNT"
PAYMENT_HOLD = "PAYMENT_HOLD"
TOP_ROWS = 20  # docs/12 §2: the rows that changed most
BATCH = 2_000  # subjects per keyset read
WRITE_BATCH = 5_000  # contribution rows per INSERT: 4 parameters each, under psycopg's 65,535
ID_CHUNK = 1_000  # ids per `= ANY(:ids)` label read
# The run is one transaction; each statement is bounded the way the recurring jobs' are (#263).
STATEMENT_TIMEOUT = "60s"
WORK_MEM = "64MB"
_ACTIVE_JOB = (JobStatus.QUEUED.value, JobStatus.RUNNING.value)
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
    Column("base_kb_version_id", Integer, nullable=False),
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

# A subject a run read but could not learn from under this ACTIVE (its label names a hypothesis
# the KB lacks, or none of its observations has a row): not read again until ACTIVE changes.
learning_skips = Table(
    "learning_skips",
    _meta,
    Column("subject_type", Text, primary_key=True),
    Column("subject_id", PG_UUID(as_uuid=True), primary_key=True),
    Column("active_kb_version_id", Integer, primary_key=True),
    Column(
        "learning_run_id", PG_UUID(as_uuid=True), ForeignKey(learning_runs.c.id), nullable=False
    ),
)


@dataclass(frozen=True, slots=True)
class Gathered:
    subject: LabelledSubject
    profile_key: str | None  # None: not scored in the hold-out (a payment case)


@dataclass(frozen=True, slots=True)
class StoredLearningRun:
    id: UUID
    job_id: UUID | None
    parent_kb_version_id: int
    base_kb_version_id: int
    candidate_kb_version_id: int | None  # None: the run had nothing new to learn
    report: dict[str, Any]
    created_at: datetime


def request_learning_run(
    session: Session, clock: Clock, *, idempotency_key: str, created_by: UUID | None
) -> Enqueued:
    """Queue ``RUN_LEARNING`` in the caller's transaction. A key already used returns that job;
    409 ``JOB_ALREADY_RUNNING`` while a run is queued or running. The check and the enqueue
    hold a lock, so two requests at once cannot both pass it."""
    session.execute(select(func.pg_advisory_xact_lock(LEARNING_REQUEST_LOCK_KEY)))
    known = session.execute(
        select(jobs.c.id).where(jobs.c.idempotency_key == idempotency_key)
    ).scalar_one_or_none()
    if known is not None:
        return Enqueued(known, created=False)
    running = session.execute(
        select(jobs.c.id).where(
            jobs.c.type == JobType.RUN_LEARNING.value, jobs.c.status.in_(_ACTIVE_JOB)
        )
    ).scalar_one_or_none()
    if running is not None:
        raise DelphiError(
            f"A learning run is already queued or running (job {running}).",
            code=ProblemCode.JOB_ALREADY_RUNNING,
        )
    return enqueue(
        session,
        clock,
        JobType.RUN_LEARNING,
        idempotency_key=idempotency_key,
        params={},
        created_by=created_by,
        max_attempts=1,  # a failed run fails the same way again
    )


def get_learning_run(session: Session, run_id: UUID) -> StoredLearningRun | None:
    row = session.execute(select(learning_runs).where(learning_runs.c.id == run_id)).one_or_none()
    if row is None:
        return None
    return StoredLearningRun(
        row.id,
        row.job_id,
        row.parent_kb_version_id,
        row.base_kb_version_id,
        row.candidate_kb_version_id,
        row.report,
        row.created_at,
    )


@dataclass(frozen=True, slots=True)
class LearningRunSummary:
    """One run in the list (docs/16, #520): the report's counts and losses, not its rows."""

    id: UUID
    job_id: UUID | None
    parent_kb_version_id: int
    base_kb_version_id: int
    candidate_kb_version_id: int | None
    candidate_status: KbStatus | None  # the candidate's status now; None without a candidate
    subjects: int
    observations: int
    held_out: int
    rows_changed: int
    parent_log_loss: float | None
    candidate_log_loss: float | None
    created_at: datetime


def list_learning_runs(
    session: Session, *, limit: int, after: tuple[datetime, UUID] | None = None
) -> list[LearningRunSummary]:
    """The runs, newest first; ``after`` is the last one's (created_at, id) of the page before
    (docs/16 §1). The figures are picked out of the reports in SQL: a report holds every changed
    row, so a page of whole reports would be large."""
    lr = learning_runs.c

    def count(key: str) -> ColumnElement[int]:
        column: ColumnElement[int] = lr.report[key].as_integer().label(key)
        return column

    def loss(of: str) -> ColumnElement[float]:
        value = lr.report[("held_out_log_loss", of)].as_float()
        column: ColumnElement[float] = value.label(f"{of}_log_loss")
        return column

    query = select(
        lr.id,
        lr.job_id,
        lr.parent_kb_version_id,
        lr.base_kb_version_id,
        lr.candidate_kb_version_id,
        kb_versions.c.status.label("candidate_status"),
        count("subjects"),
        count("observations"),
        count("held_out"),
        count("rows_changed"),
        loss("parent"),
        loss("candidate"),
        lr.created_at,
    ).outerjoin(kb_versions, kb_versions.c.id == lr.candidate_kb_version_id)
    if after is not None:
        at, last_id = after
        query = query.where(or_(lr.created_at < at, and_(lr.created_at == at, lr.id < last_id)))
    rows = session.execute(query.order_by(lr.created_at.desc(), lr.id.desc()).limit(limit))
    return [
        LearningRunSummary(
            **{
                **r._mapping,
                "candidate_status": KbStatus(r.candidate_status) if r.candidate_status else None,
            }
        )
        for r in rows
    ]


@dataclass(frozen=True, slots=True)
class OpeTable:
    """The newest learning run's off-policy evaluation (docs/12 §3)."""

    learning_run_id: UUID
    created_at: datetime
    table: dict[str, Any]


def latest_ope(session: Session) -> OpeTable | None:
    """The OPE table of the newest run that built one, reading only that part of its report;
    None before any has."""
    lr = learning_runs.c
    row = session.execute(
        select(lr.id, lr.created_at, lr.report["ope"].label("ope"))
        .where(lr.report.has_key("ope"))
        .order_by(lr.created_at.desc(), lr.id.desc())
        .limit(1)
    ).one_or_none()
    return None if row is None else OpeTable(row.id, row.created_at, dict(row.ope))


def lineage(session: Session, active: StoredVersion) -> list[int]:
    """ACTIVE and its ancestors, ACTIVE first."""
    ids, parent = [active.id], active.parent_id
    k = kb_versions.c
    while parent is not None and parent not in ids:
        ids.append(parent)
        parent = session.execute(select(k.parent_id).where(k.id == parent)).scalar_one_or_none()
    return ids


def base_version(session: Session, active: StoredVersion) -> StoredVersion:
    """What a run learns on top of: the newest learning candidate still CANDIDATE or SHADOW
    whose parent is ACTIVE, else ACTIVE. A rejected candidate's learning is dropped, and so is
    that of a candidate whose parent stopped being ACTIVE (docs/12 §2)."""
    lr, k = learning_runs.c, kb_versions.c
    newest = session.execute(
        select(lr.candidate_kb_version_id)
        .join(kb_versions, k.id == lr.candidate_kb_version_id)
        .where(
            k.status.in_((KbStatus.CANDIDATE.value, KbStatus.SHADOW.value)),
            k.parent_id == active.id,
        )
        .order_by(lr.created_at.desc(), lr.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    found = get_version(session, newest) if newest is not None else None
    return found if found is not None else active


def _labels(
    session: Session, subjects: Iterable[tuple[str, UUID]], *, known_by: datetime
) -> dict[tuple[str, UUID], tuple[str, str]]:
    """Each subject's (hypothesis, label source) by docs/05 §8's precedence, among its labels
    known by ``known_by``. UNEXPLAINED is never a label (docs/12 §2)."""
    rank = {source: i for i, source in enumerate(label_precedence())}
    lb = labels.c
    by_type: dict[str, list[UUID]] = {}
    for subject_type, subject_id in dict.fromkeys(subjects):
        by_type.setdefault(subject_type, []).append(subject_id)
    best: dict[tuple[str, UUID], tuple[int, str, str]] = {}
    for subject_type, ids in by_type.items():
        for i in range(0, len(ids), ID_CHUNK):
            chunk = ids[i : i + ID_CHUNK]
            rows = session.execute(
                select(lb.subject_id, lb.hypothesis_key, lb.label_source).where(
                    lb.subject_type == subject_type,
                    lb.subject_id
                    == any_(bindparam("ids", chunk, type_=ARRAY(PG_UUID(as_uuid=True)))),
                    lb.hypothesis_key != UNEXPLAINED,
                    lb.known_at <= known_by,
                )
            )
            for r in rows:
                key = (subject_type, r.subject_id)
                score = rank.get(r.label_source, len(rank))
                if key not in best or score < best[key][0]:
                    best[key] = (score, r.hypothesis_key, r.label_source)
    return {key: (h, source) for key, (_s, h, source) in best.items()}


def _case_subject(c: Any) -> tuple[str, UUID] | None:
    """The labelled subject of a case: its payment, else its account (docs/05 §8)."""
    if c.subject_payment_id is not None:
        return (PAYMENT, c.subject_payment_id)
    if c.subject_account_id is not None:
        return (ACCOUNT, c.subject_account_id)
    return None


def _read_oldest_first(
    read: Callable[[tuple[datetime, UUID] | None, int], list[Any]],
    at: Callable[[Any], datetime],
    cap: int,
) -> list[Any]:
    """Keyset batches of ``BATCH``, oldest first, up to ``cap`` rows."""
    rows: list[Any] = []
    after: tuple[datetime, UUID] | None = None
    while len(rows) < cap:
        want = min(BATCH, cap - len(rows))
        batch = read(after, want)
        rows.extend(batch)
        if len(batch) < want:
            break
        after = (at(batch[-1]), batch[-1].id)
    return rows


def _unread(subject_type: str, active_id: int) -> Callable[[Any], Any]:
    """Not learned from by any run, and not skipped under this ACTIVE."""
    lc, ls = learning_contributions.c, learning_skips.c

    def condition(subject_id: Any) -> Any:
        return and_(
            ~exists().where(lc.subject_type == subject_type, lc.subject_id == subject_id),
            ~exists().where(
                ls.subject_type == subject_type,
                ls.subject_id == subject_id,
                ls.active_kb_version_id == active_id,
            ),
        )

    return condition


def gather(
    session: Session,
    versions: Sequence[int],
    *,
    max_subjects: int,
    known_by: datetime,
) -> list[Gathered]:
    """The sessions and cases of ``versions`` (ACTIVE first) a run can learn from, with their
    labels known by ``known_by`` and their observations: up to ``max_subjects`` of each, oldest
    first."""
    active_id = versions[0]
    decided = _read_oldest_first(
        lambda after, limit: learnable_sessions(
            session,
            kb_version_ids=versions,
            after=after,
            limit=limit,
            known_by=known_by,
            unread=_unread(GUARDIAN_SESSION, active_id),
        ),
        lambda s: s.decided_at,
        max_subjects,
    )
    case_rows = _read_oldest_first(
        lambda after, limit: learnable_cases(
            session,
            kb_version_ids=versions,
            after=after,
            limit=limit,
            known_by=known_by,
            unread=_unread(CASE, active_id),
        ),
        lambda c: c.opened_at,
        max_subjects,
    )
    outcomes = outcomes_by_session(session, [s.id for s in decided])
    evidence = current_outcomes_by_case(session, [c.id for c in case_rows])
    label_of = _labels(
        session,
        [(PAYMENT, s.payment_id) for s in decided]
        + [k for c in case_rows if (k := _case_subject(c)) is not None],
        known_by=known_by,
    )
    gathered: list[Gathered] = []

    def add(
        subject_type: str,
        row: Any,
        *,
        label: tuple[str, str] | None,
        at: datetime,
        observed: list[tuple[str, str]],
        profile_key: str | None,
    ) -> None:
        if label is None or not observed:
            return
        hypothesis, source = label
        gathered.append(
            Gathered(
                LabelledSubject(
                    subject_type,
                    row.id,
                    hypothesis,
                    source,
                    at,
                    tuple(observed),
                    row.p_model,
                    row.anomaly_percentile,
                ),
                profile_key,
            )
        )

    for s in decided:
        add(
            GUARDIAN_SESSION,
            s,
            label=label_of.get((PAYMENT, s.payment_id)),
            at=s.decided_at,
            observed=outcomes.get(s.id, []),
            profile_key=GUARDIAN_PROFILE,
        )
    for c in case_rows:
        subject = _case_subject(c)
        add(
            CASE,
            c,
            label=label_of.get(subject) if subject is not None else None,
            at=c.opened_at,
            observed=evidence.get(c.id, []),
            profile_key=None if c.type == PAYMENT_HOLD else c.type,
        )
    return gathered


def _insert_batched(session: Session, table: Table, rows: Sequence[dict[str, Any]]) -> None:
    """``WRITE_BATCH`` rows per INSERT."""
    for i in range(0, len(rows), WRITE_BATCH):
        session.execute(insert(table).values(rows[i : i + WRITE_BATCH]).on_conflict_do_nothing())


def _existing_run(session: Session, job_id: UUID) -> dict[str, Any] | None:
    lr = learning_runs.c
    row = session.execute(
        select(lr.id, lr.candidate_kb_version_id, lr.report).where(lr.job_id == job_id)
    ).one_or_none()
    if row is None:
        return None
    return {
        "learning_run_id": str(row.id),
        "candidate_kb_version_id": row.candidate_kb_version_id,
        **row.report,
    }


def _scorer(
    kb: KnowledgeBase, profile_key: dict[UUID, str | None]
) -> Callable[[LabelledSubject], CompiledProfile | None]:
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


def _ope(
    session: Session,
    config: OpeConfig,
    now: datetime,
    max_subjects: int,
    run_id: UUID,
    *,
    candidate: KnowledgeBase,
) -> dict[str, Any]:
    def labels_of(payment_ids: Sequence[UUID]) -> dict[UUID, str]:
        found = _labels(session, [(PAYMENT, p) for p in payment_ids], known_by=now)
        return {subject_id: hypothesis for (_t, subject_id), (hypothesis, _s) in found.items()}

    return ope_report(
        session,
        config=config,
        labels_of=labels_of,
        known_by=now,
        max_sessions=max_subjects,
        seed=run_id.int % 2**32,  # the run's own: its CI can be recomputed
        candidate=candidate,  # docs/12 §3: "greedy under candidate KB" re-plans with it
    )


def run_learning(
    session: Session,
    clock: Clock,
    *,
    job_id: UUID | None,
    params: LearningParams,
    max_subjects: int,
    ope: OpeConfig | None = None,
) -> dict[str, Any]:
    """docs/12 §2 in the caller's transaction, one run at a time (``LEARNING_RUN_LOCK_KEY``).
    Returns the ``learning_runs`` row's id and its report; stores a CANDIDATE version only if
    anything new was learned. Raises ``VALIDATION_FAILED`` if the candidate fails
    ``validate_kb``, so the transaction stores nothing. A job's run happens once: a retried job
    returns the run it already stored."""
    session.execute(select(func.pg_advisory_xact_lock(LEARNING_RUN_LOCK_KEY)))
    # After the lock: the timeout bounds the run's statements, not the wait for the run before.
    session.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
    session.execute(text(f"SET LOCAL work_mem = '{WORK_MEM}'"))
    if job_id is not None and (done := _existing_run(session, job_id)) is not None:
        return done
    active = active_version(session)
    if active is None:
        raise DelphiError("No ACTIVE KB version.", code=ProblemCode.NOT_INITIALISED)
    base = base_version(session, active)
    now = clock.now()
    gathered = gather(session, lineage(session, active), max_subjects=max_subjects, known_by=now)
    profile_key = {g.subject.subject_id: g.profile_key for g in gathered}
    # A label naming a hypothesis ACTIVE lacks teaches nothing and scores nothing: it neither
    # trains nor takes a held-out place.
    usable = [g.subject for g in gathered if g.subject.hypothesis in active.kb.hypotheses]
    train, held = split_holdout(usable, params.holdout_share)
    learned = update(base.kb, train, params)
    contributed = sorted(set(learned.accepted))
    taught = {(t, i) for t, i, _src in contributed}
    held_ids = {(s.subject_type, s.subject_id) for s in held}
    skipped = sorted(
        {(g.subject.subject_type, g.subject.subject_id) for g in gathered} - taught - held_ids
    )
    parent_loss = log_loss(held, _scorer(active.kb, profile_key))
    candidate_loss = log_loss(held, _scorer(learned.kb, profile_key))
    run_id = uuid7(unix_ms=int(clock.now().timestamp() * 1000))
    report: dict[str, Any] = {
        # docs/12 §3 (#521): built here, in the worker, so no request runs the bootstrap.
        **(
            {"ope": _ope(session, ope, now, max_subjects, run_id, candidate=learned.kb)}
            if ope is not None
            else {}
        ),
        "subjects": learned.subjects,
        "observations": learned.observations,
        "held_out": len(held),
        "skipped": len(skipped),
        "held_out_log_loss": {"parent": parent_loss, "candidate": candidate_loss},
        "base_kb_version_id": base.id,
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
        issues = validate_kb(learned.kb, CLASSIFIER_NAMES)
        if issues:
            raise DelphiError(
                "The learned KB fails validation: "
                + "; ".join(f"{i.path}: {i.code}" for i in issues[:10]),
                code=ProblemCode.VALIDATION_FAILED,
            )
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
            base_kb_version_id=base.id,
            candidate_kb_version_id=candidate_id,
            report=report,
            created_at=clock.now(),
        )
    )
    # Only what the update counted is recorded as learned. A subject it could not learn from is
    # skipped under this ACTIVE, so the next runs move on; the held-out ones are left for them.
    _insert_batched(
        session,
        learning_contributions,
        [
            {"subject_type": t, "subject_id": i, "source_key": src, "learning_run_id": run_id}
            for t, i, src in contributed
        ],
    )
    _insert_batched(
        session,
        learning_skips,
        [
            {
                "subject_type": t,
                "subject_id": i,
                "active_kb_version_id": active.id,
                "learning_run_id": run_id,
            }
            for t, i in skipped
        ],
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
