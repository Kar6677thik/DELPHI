"""The ``RUN_SCOUT`` job and its auto-trigger (docs/11 §2, FR-SCT-02, #117).

A run takes the unexplained queue's items of the last ``scout.lookback_days`` and, as the
reference, the sessions of the same period attributed to a known typology. For each item it
loads what the Scout sees (``ScoutItem``):
- its observed outcomes: a session's completed probe runs, a case's current evidence records;
- the doc 13 §3 `scout` payment features, as of the payment's initiation (a case about an account
  has no payment, so its features sit at the mean);
- the payment channel.

It then runs the clustering core (``delphi.scout.clustering.scout``) with the KB's `scout:`
numbers, each answer weighted by how strongly it points to ∅ (ADR-0019). It stores the run,
one ``scout_clusters`` row per cluster (members as ``{subject_type, subject_id}`` refs, its
size and time span) and one ``typology_drafts`` row per cluster, status CANDIDATE, whose spec
holds the suggested name, the draft likelihood rows and the outcome profile. Each cluster also
queues ``LLM_TYPOLOGY_DESCRIPTION`` for its suggested name and description
(``delphi.scout.descriptions``, #530), which never fails the run.

**Bounds (after #263).** A run loads at most ``scout_max_items`` queue items (the newest of the
lookback) and as many reference sessions, with the sensing config parsed once. The reference
set's argmax is taken in SQL. A retried ``RUN_SCOUT`` (a lost lease) finds its run by ``job_id``
(unique) and returns it. The run's transaction has ``SET LOCAL statement_timeout``/``work_mem``
and takes ``pg_try_advisory_xact_lock(55)``: two runs never overlap (a manual
``POST /scout/runs`` and an automatic one, on a worker that runs two jobs at once); the second
skips and says so. ``SCOUT_AUTO_TRIGGER`` enqueues nothing while a ``RUN_SCOUT`` is QUEUED or
RUNNING, nor for ``DELPHI_SCOUT_FAILURE_BACKOFF_MIN`` after one FAILED, so slow or failing runs
do not pile up.

**Superseded drafts** (the owner's decision on #255). In the same transaction, a run marks the
earlier runs' drafts that are still CANDIDATE as SUPERSEDED, so only the latest candidates are
open, and audits it once, listing the drafts (``scout.drafts.superseded``). A draft past
CANDIDATE is never touched. A run that finds no cluster supersedes them too: its queue is the
newer one, and an older candidate it no longer finds is stale.

**Gap fills (docs/11 §2 is silent):**
- The sensing artifacts store no feature means or standard deviations, so the z-scores use the
  run's own items (queue and reference).

**F3 stages** (the owner's mapping on #255, ``delphi.scout.f3``): each item with a payment gets
the stages its customer's events in the ``scout.f3_window_h`` before it show; they are four 0/1
columns of the matrix.

``SCOUT_AUTO_TRIGGER`` (every 5 min) enqueues a run once ``auto_trigger_new_items`` items have
entered the queue since the last run started (before any run: in the lookback), counted no
further than that threshold, unless one is pending or the last one failed recently. A run whose
re-check found ACTIVE changed (``params.active_changed``) is no checkpoint: it may have left a
cluster to the next run, or missed items a rollback put back, so after it the trigger counts in
the lookback, as before any run (#119, #432 review).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import numpy as np
from sqlalchemy import exists, func, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from delphi.guardian.api import attributed_sessions_query, observed_outcomes
from delphi.kb.model import KnowledgeBase
from delphi.kb.store import active_version
from delphi.navigator.api import current_records
from delphi.platform.audit import ActorType, record
from delphi.platform.clock import Clock
from delphi.platform.events import EventType, publish
from delphi.platform.ids import uuid7
from delphi.platform.jobs import JobContext, JobStatus, JobType, enqueue
from delphi.platform.locks import SCOUT_RUN_LOCK_KEY
from delphi.platform.tables import jobs
from delphi.scout.clustering import Cluster, FeatureSpace, ScoutItem, novelty_weights, scout
from delphi.scout.descriptions import enqueue_description
from delphi.scout.f3 import STAGES, f3_stages
from delphi.scout.queue import (
    QueueItem,
    SubjectType,
    count_queue_items,
    queue_items,
    queued_subjects,
)
from delphi.scout.tables import scout_clusters, scout_runs, typology_drafts
from delphi.sensing.api import FeatureConfig, scout_feature_config, scout_features
from delphi.sim import api as bank

CANDIDATE = "CANDIDATE"
SUPERSEDED = "SUPERSEDED"
# Limits for the run's transaction (docs/23: postgres runs in 1 GiB), as LABEL_DELIVERY's.
STATEMENT_TIMEOUT = "30s"
WORK_MEM = "16MB"
CHANNELS = ("UPI_PUSH", "UPI_COLLECT_APPROVAL", "IMPS", "NEFT")  # customer channels (docs/05)


@dataclass(frozen=True, slots=True)
class _Loaded:
    ref: QueueItem
    item: ScoutItem


def _channel(session: Session, payment_id: UUID | None) -> str:
    if payment_id is None:
        return ""
    payment = bank.get_payment(session, payment_id)
    return payment.channel if payment is not None else ""


def _load(
    session: Session, item: QueueItem, config: FeatureConfig, f3_window: timedelta
) -> ScoutItem:
    if item.subject_type is SubjectType.GUARDIAN_SESSION:
        outcomes = observed_outcomes(session, item.subject_id)
        features = (
            scout_features(session.connection(), item.payment_id, config)
            if item.payment_id
            else None
        )
    else:
        outcomes = {r.source_key: r.outcome for r in current_records(session, item.subject_id)}
        features = None
    return ScoutItem(
        id=str(item.subject_id),
        outcomes=outcomes,
        features=features or {},
        channel=_channel(session, item.payment_id),
        f3_stages=f3_stages(session, item.payment_id, f3_window),
    )


def _space(kb: KnowledgeBase, items: Sequence[ScoutItem]) -> FeatureSpace:
    sources = {k: tuple(s.outcomes) for k, s in kb.sources.items()}
    names = sorted({f for i in items for f in i.features})
    values = {n: np.asarray([i.features[n] for i in items if n in i.features]) for n in names}
    likelihoods = [
        {s: row.probs for s, row in h.likelihoods.items()} for h in kb.hypotheses.values()
    ]
    return FeatureSpace(
        sources=sources,
        feature_means={n: float(v.mean()) for n, v in values.items()},
        feature_stds={n: float(v.std()) for n, v in values.items()},
        channels=CHANNELS,
        f3_stages=STAGES,
        answer_weights=novelty_weights(  # ADR-0019
            sources, likelihoods, min_ratio=kb.config.scout.min_unexplained_ratio
        ),
    )


def _reference(session: Session, *, since: datetime, limit: int) -> list[QueueItem]:
    """The newest ``limit`` sessions attributed to a known typology since ``since``."""
    ref = attributed_sessions_query(since).subquery("ref")
    rows = session.execute(
        select(ref).order_by(ref.c.entered_at.desc(), ref.c.subject_id.desc()).limit(limit)
    )
    return [
        QueueItem(SubjectType.GUARDIAN_SESSION, r.subject_id, r.entered_at, 0.0, r.payment_id)
        for r in rows
    ]


def _run_of_job(session: Session, job_id: UUID | None) -> UUID | None:
    if job_id is None:
        return None
    found: UUID | None = session.execute(
        select(scout_runs.c.id).where(scout_runs.c.job_id == job_id)
    ).scalar()
    return found


def run_scout(
    session: Session,
    clock: Clock,
    kb: KnowledgeBase,
    *,
    max_items: int,
    job_id: UUID | None = None,
) -> UUID:
    """One Scout run (docs/11 §2), in the caller's transaction. Returns the run's id; a job that
    already stored its run (a retry) gets that run back."""
    existing = _run_of_job(session, job_id)
    if existing is not None:
        return existing
    cfg = kb.config.scout
    started = clock.now()
    since = started - timedelta(days=cfg.lookback_days)
    config = scout_feature_config()
    newest = queue_items(session, kb, since=since, limit=max_items, newest_first=True)
    f3_window = timedelta(hours=cfg.f3_window_h)
    queue = [_Loaded(q, _load(session, q, config, f3_window)) for q in reversed(newest)]
    reference = [
        _load(session, r, config, f3_window)
        for r in _reference(session, since=since, limit=max_items)
    ]
    items = [q.item for q in queue]
    space = _space(kb, [*items, *reference])
    result = scout(
        items,
        reference,
        space,
        min_cluster_size=cfg.min_cluster_size,
        min_samples=cfg.min_samples,
        max_ess=kb.config.elicitation.default_ess,
        # No cluster_selection_epsilon (ADR-0019): the weighted distances fall below it, and
        # scikit-learn's epsilon search fails when two clusters closer than it merge at the root.
    )
    by_id = {q.item.id: q.ref for q in queue}
    clusters, active_changed = _still_unassigned(session, kb, result.clusters, by_id)
    run_id = uuid7(unix_ms=int(started.timestamp() * 1000))
    superseded = list(  # the owner's decision on #255: only the latest run's candidates stay
        session.execute(
            update(typology_drafts)
            .where(typology_drafts.c.status == CANDIDATE)
            .values(status=SUPERSEDED, updated_at=started, version=typology_drafts.c.version + 1)
            .returning(typology_drafts.c.id)
        ).scalars()
    )
    params = {
        "lookback_days": cfg.lookback_days,
        "min_cluster_size": cfg.min_cluster_size,
        "min_samples": cfg.min_samples,
        "answer_weights": {  # ADR-0019: the answers that count, from the ACTIVE KB
            f"{source}={outcome}": round(w, 4)
            for source, outcomes in space.sources.items()
            for outcome, w in zip(outcomes, (space.answer_weights or {})[source], strict=True)
            if w > 0
        },
        "n_reference": len(reference),
        "max_items": max_items,
        "active_changed": active_changed,  # no checkpoint for the auto-trigger (#119)
    }
    session.execute(
        scout_runs.insert().values(
            id=run_id,
            job_id=job_id,
            started_at=started,
            finished_at=clock.now(),
            n_items=len(queue),
            n_clusters=len(clusters),
            params=params,
        )
    )
    if superseded:  # a state transition, so audited (docs/17): one record per run
        record(
            session,
            clock,
            actor_type=ActorType.SYSTEM,
            actor_id=None,
            action="scout.drafts.superseded",
            entity_type="scout_run",
            entity_id=str(run_id),
            payload={"draft_ids": sorted(str(d) for d in superseded)},
        )
    for n, cluster in enumerate(clusters, start=1):
        members = [by_id[m] for m in cluster.member_ids]
        cluster_id = uuid7(unix_ms=int(started.timestamp() * 1000) + n)
        times = [m.entered_at for m in members]
        session.execute(
            scout_clusters.insert().values(
                id=cluster_id,
                run_id=run_id,
                size=len(members),
                member_refs=[
                    {"subject_type": m.subject_type.value, "subject_id": str(m.subject_id)}
                    for m in members
                ],
                distinguishing_features={
                    "features": cluster.distinguishing_features,
                    "first_at": min(times).isoformat(),
                    "last_at": max(times).isoformat(),
                },
                outcome_profile=cluster.outcome_profile,
                created_at=started,
            )
        )
        draft_id = uuid7(unix_ms=int(started.timestamp() * 1000) + n)
        session.execute(
            typology_drafts.insert().values(
                id=draft_id,
                cluster_id=cluster_id,
                status=CANDIDATE,
                revision=1,
                spec={
                    "name": cluster.suggested_name,
                    "likelihoods": cluster.draft_likelihoods,
                    "outcome_profile": cluster.outcome_profile,
                },
                editors=[],
                created_at=started,
                updated_at=started,
                version=1,
            )
        )
        publish(
            session,
            EventType.SCOUT_CLUSTER_CREATED,
            str(cluster_id),
            {"run_id": str(run_id), "cluster_id": str(cluster_id), "size": len(members)},
        )
        # Its suggested name and description, written by the worker (docs/15 §1, #530).
        enqueue_description(session, clock, cluster_id, cluster.suggested_name)
    return run_id


def _still_unassigned(
    session: Session,
    kb: KnowledgeBase,
    clusters: Sequence[Cluster],
    by_id: Mapping[str, QueueItem],
) -> tuple[list[Cluster], bool]:
    """The clusters to write, re-checked against ACTIVE just before their drafts are, and
    whether ACTIVE's hypotheses changed since the run read it.

    The run reads ACTIVE once, without the KB lifecycle lock (holding it for the whole run would
    block promotion and rollback that long). A promotion committing between that read and the
    queue read leaves the queue seeing its draft PROMOTED while ``kb`` lacks its key, so the
    cluster's members are not taken out (docs/11 §6), and the run would write a CANDIDATE for a
    typology ACTIVE already has (#119, #424 review). So ACTIVE is read again here, and if its
    hypotheses changed, a cluster with a member it no longer queues is left for the next run.
    A promotion committing after this check is the next run's (it supersedes the candidates).
    A run that saw ACTIVE change does not advance the auto-trigger's checkpoint
    (``last_checkpoint``), so what it left out still counts toward the next automatic run."""
    current = active_version(session)
    if current is None or set(current.kb.hypotheses) == set(kb.hypotheses):
        return list(clusters), False
    members = [by_id[m] for c in clusters for m in c.member_ids]
    queued = {
        (t, i)
        for t in SubjectType
        for i in queued_subjects(
            session, current.kb, t, [m.subject_id for m in members if m.subject_type is t]
        )
    }
    kept = [
        c
        for c in clusters
        if all((by_id[m].subject_type, by_id[m].subject_id) in queued for m in c.member_ids)
    ]
    return kept, True


def begin_run(session: Session) -> bool:
    """Bound this transaction and take the run lock; False if another run holds it."""
    session.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
    session.execute(text(f"SET LOCAL work_mem = '{WORK_MEM}'"))
    return bool(
        session.execute(select(func.pg_try_advisory_xact_lock(SCOUT_RUN_LOCK_KEY))).scalar_one()
    )


@dataclass(frozen=True, slots=True)
class RunScoutJob:
    """``RUN_SCOUT`` (docs/04 §5.4)."""

    sessions: sessionmaker[Session]
    clock: Clock
    max_items: int

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        with self.sessions.begin() as session:
            if not begin_run(session):
                return {"run_id": None, "skipped": "busy"}
            version = active_version(session)
            if version is None:
                return {"run_id": None, "reason": "no ACTIVE KB version"}
            run_id = run_scout(
                session, self.clock, version.kb, max_items=self.max_items, job_id=ctx.job.id
            )
        return {"run_id": str(run_id)}


def last_checkpoint(
    last_started: datetime | None, active_changed: bool, now: datetime, lookback: timedelta
) -> datetime:
    """Where the auto-trigger starts counting: the last run's start, or the lookback when there
    is no run or the last run saw ACTIVE change mid-run. Such a run may have left a cluster to
    the next run, or missed items a rollback put back in the queue, and those entered before it
    started (#119, #432 review)."""
    if last_started is None or active_changed:
        return now - lookback
    return last_started


def new_items_since_last_run(session: Session, kb: KnowledgeBase, now: datetime) -> int:
    """Items that entered since the checkpoint (``last_checkpoint``), counted up to
    ``auto_trigger_new_items``, which is all the trigger needs to know."""
    cfg = kb.config.scout
    last = session.execute(
        select(
            scout_runs.c.started_at,
            scout_runs.c.params["active_changed"].as_boolean().label("active_changed"),
        )
        .order_by(scout_runs.c.started_at.desc(), scout_runs.c.id.desc())
        .limit(1)
    ).first()
    since = last_checkpoint(
        last.started_at if last is not None else None,
        bool(last is not None and last.active_changed),
        now,
        timedelta(days=cfg.lookback_days),
    )
    return count_queue_items(session, kb, since=since, cap=cfg.auto_trigger_new_items)


def failed_recently(session: Session, now: datetime, backoff: timedelta) -> bool:
    """The latest finished RUN_SCOUT FAILED less than ``backoff`` ago."""
    j = jobs.c
    last = session.execute(
        select(j.status, j.finished_at)
        .where(j.type == JobType.RUN_SCOUT.value, j.finished_at.is_not(None))
        .order_by(j.finished_at.desc())
        .limit(1)
    ).first()
    return (
        last is not None
        and last.status == JobStatus.FAILED.value
        and last.finished_at > now - backoff
    )


def run_pending(session: Session) -> bool:
    """A RUN_SCOUT is QUEUED or RUNNING (a retry after a lost lease included)."""
    j = jobs.c
    return bool(
        session.execute(
            select(
                exists().where(
                    j.type == JobType.RUN_SCOUT.value,
                    j.status.in_((JobStatus.QUEUED.value, JobStatus.RUNNING.value)),
                )
            )
        ).scalar()
    )


@dataclass(frozen=True, slots=True)
class ScoutAutoTriggerJob:
    """``SCOUT_AUTO_TRIGGER`` (every 5 min): a run once enough new items are waiting, and none
    is pending."""

    sessions: sessionmaker[Session]
    clock: Clock
    failure_backoff: timedelta

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        now = self.clock.now()
        with self.sessions.begin() as session:
            version = active_version(session)
            if version is None:
                return {"enqueued": False}
            if run_pending(session):
                return {"enqueued": False, "reason": "a run is pending"}
            if failed_recently(session, now, self.failure_backoff):
                return {"enqueued": False, "reason": "the last run failed recently"}
            waiting = new_items_since_last_run(session, version.kb, now)
            if waiting < version.kb.config.scout.auto_trigger_new_items:
                return {"enqueued": False, "new_items": waiting}
            enqueue(
                session,
                self.clock,
                JobType.RUN_SCOUT,
                idempotency_key=f"scout-auto:{ctx.job.id}",
                params={"trigger": "auto"},
            )
        return {"enqueued": True, "new_items": waiting}
