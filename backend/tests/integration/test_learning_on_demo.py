"""A learning run on the `demo` dataset does not worsen the held-out log loss (docs/25 M7 exit
criterion, docs/12 §2, FR-LRN-01/02, #516).

A freshly seeded `demo` bank has no labelled Guardian session: its history payments have
labels but no sessions, and the live background payments get sessions but no labels. So this
test makes the sessions and the labels the way the deployed demo would, then learns from them:

1. **Seed.** The real ``GENERATE_DATASET`` job writes `demo`, and the ``TRAIN_SENSING`` job it
   queues trains the sensing prior and the mule scorer.
2. **Decide.** ``N_DRAWS`` background payments (``make_background_payment``, drawn at the
   generator's rates, docs/14 §4, §8), each decided by the worker's Guardian runner (AUTOPLAY,
   ``LiveCustomer`` answering from the response models) on the service the worker builds
   (``delphi.cli._guardian_service``: the trained sensing prior and the simulated passive
   adapters, at their production timeouts). One payment at a time, ``BACKGROUND_EVERY`` apart:
   the answers move the fixed clock, so two sessions at once would move it for each other.
3. **Label.** Each decided payment's labels come from the simulator's label arrival model
   (``delphi.sim.labels.schedule_payment_labels``, docs/14 §7), given its scenario and the
   Guardian's decision, are scheduled in ``sim_truth.label_schedule`` and delivered by the real
   ``LABEL_DELIVERY`` job once the clock has passed them (``known_at`` = their due time). A held
   or declined payment gets no label here: the model labels it only when outreach or an
   investigator resolves it, and this test runs neither (selective labels, docs/14 §7).
4. **Learn.** The real ``RUN_LEARNING`` job, with the settings' defaults (docs/12 §2: the last
   20% of labelled subjects by time held out and scored).

It prints the run's numbers and why the loss moved (they show in the nightly log), and checks
the criterion: a CANDIDATE is stored, and its held-out log loss is at most the parent's.

**Known failure (TD-16).** The candidate's loss is higher. Every held-out subject is GENUINE
(fraud is about 1% of the draws, and a held fraud gets no label here). Learning moves the GENUINE
rows, KB v1's at an ESS of 20, to the background traffic's outcome mix: BENEFICIARY_INTEL from
[0.005, 0.025, 0.55, 0.42] to about [0.002, 0.002, 0.93, 0.07]. A genuine payment to a
CLEAN_UNKNOWN payee (about 7%) then loses about 0.2 nats instead of 0.04, while the
CLEAN_KNOWN_ENTITY majority, already near 0, gains almost nothing. The fraud rows, with a
handful of labels, barely move. So the test is ``xfail(strict=True)``: when it passes, remove the
marker.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any
from uuid import UUID, uuid5

import pytest
from sqlalchemy import Engine, exists, func, select
from sqlalchemy.orm import Session, sessionmaker

from delphi.cli import _guardian_service
from delphi.engine import compile_profile
from delphi.guardian.api import worker_guardian
from delphi.guardian.store import SessionStatus
from delphi.guardian.tables import guardian_sessions, probe_runs
from delphi.kb.model import KnowledgeBase
from delphi.kb.store import active_version, ensure_kb_v1, get_version
from delphi.learning.dirichlet import LabelledSubject, LearningParams, log_loss, split_holdout
from delphi.learning.drift import DriftConfig
from delphi.learning.jobs import register_learning_jobs
from delphi.learning.run import (
    GUARDIAN_PROFILE,
    gather,
    get_learning_run,
    lineage,
    request_learning_run,
)
from delphi.platform.clock import FixedClock
from delphi.platform.db import make_session_factory, migration_head
from delphi.platform.jobs import JobQueue, JobRegistry, JobStatus, JobType, QueueConfig, enqueue
from delphi.platform.labels import labels
from delphi.platform.settings import Settings
from delphi.platform.tables import jobs
from delphi.platform.wiring import Platform
from delphi.platform.worker import run_job
from delphi.sensing.jobs import register_sensing_jobs
from delphi.sensing.mule_scores import MuleSweepLimits
from delphi.sim.background import BACKGROUND_ID_NAMESPACE, make_background_payment
from delphi.sim.customer import LiveCustomer
from delphi.sim.generator_config import load_generator_config
from delphi.sim.jobs import register_sim_jobs
from delphi.sim.labels import (
    PaymentDecision,
    PaymentOutcome,
    ScheduledLabel,
    load_label_config,
    schedule_payment_labels,
)
from delphi.sim.response_models import load_config, load_response_models
from delphi.sim.rng import keyed_rng
from delphi.sim.scenarios import ScenarioType
from delphi.sim.truth import label_schedule

from ._db import MIGRATIONS_DIR, engine_as, upgrade

DEMO_CREATED_AT = datetime(2026, 11, 1, tzinfo=UTC)  # `demo` ends its history at the seed's now
PROFILE = "demo"
WORKER = "worker-1"
# Background payments drawn; a draw that cannot become a payment makes none (docs/14 §8). At
# docs/14 §4's rates about 1 in 90 is a fraud.
N_DRAWS = 4_000
# After the seed: room for an ATO's login and payee leads after the seed's marker.
FIRST_PAYMENT_AFTER = timedelta(hours=1)
BACKGROUND_EVERY = timedelta(seconds=20)  # generator.yaml demo_background.mean_interval_s
DECIDE_WITHIN_S = 120.0  # wall-clock seconds one session may take on a busy runner
# Below this many scored held-out subjects the comparison says little; the test fails rather
# than pass on a handful.
MIN_HELD_OUT = 30
TOP_SUBJECTS, TOP_ROWS = 8, 10  # in the printed breakdown
# docs/14 §7: the Guardian's decisions as the label model sees them.
DECISION = {
    "RELEASE": PaymentDecision.RELEASED,
    "HOLD_FOR_REVIEW": PaymentDecision.HELD,
    "PROTECTIVE_HOLD": PaymentDecision.HELD,
    "DECLINE": PaymentDecision.DECLINED,
}
TERMINAL = (SessionStatus.DECIDED.value, SessionStatus.CANCELLED_BY_CUSTOMER.value)


@dataclass
class Demo:
    """A migrated bank and the worker's handlers for the jobs this test runs
    (``delphi.cli.worker_registry``), on one fixed clock."""

    app: Engine
    sim: Engine
    clock: FixedClock
    sessions: sessionmaker[Session]
    platform: Platform
    registry: JobRegistry
    queue: JobQueue
    params: LearningParams

    def run(self, job_type: JobType) -> Any:
        """Claim the queued job of ``job_type``, run it as the worker does; its result."""
        job = self.queue.claim(WORKER, frozenset({job_type}))
        assert job is not None, job_type
        run_job(self.queue, self.registry, job, WORKER)
        with self.sessions() as s:
            row = s.execute(select(jobs).where(jobs.c.id == job.id)).mappings().one()
        assert row["status"] == JobStatus.SUCCEEDED, row["error"]
        return row["result"]

    def queue_job(self, job_type: JobType, key: str, **params: Any) -> None:
        with self.sessions.begin() as s:
            enqueue(s, self.clock, job_type, idempotency_key=key, params=params)


def _demo(url: str, kb: KnowledgeBase) -> Demo:
    app, sim = engine_as(url, "delphi_app"), engine_as(url, "delphi_sim")
    clock = FixedClock(DEMO_CREATED_AT)
    sessions = make_session_factory(app)
    settings = Settings(database_url="postgresql://unused/db", migrations_dir=MIGRATIONS_DIR)
    with sessions.begin() as s:
        ensure_kb_v1(s, clock, kb)
    params = LearningParams(
        decay=settings.learning_decay,
        max_ess=settings.learning_max_ess,
        holdout_share=settings.learning_holdout_share,
    )
    registry = JobRegistry()
    register_sim_jobs(registry, sim_engine=sim, clock=clock, kb=kb)
    register_sensing_jobs(
        registry,
        engine=app,
        sessions=sessions,
        clock=clock,
        mule_sweep=MuleSweepLimits.of(settings),
    )
    register_learning_jobs(
        registry,
        sessions=sessions,
        clock=clock,
        params=params,
        max_subjects=settings.learning_max_subjects,
        drift=DriftConfig.of(settings),
    )
    platform = Platform(
        settings=settings,
        engine=app,
        sessions=sessions,
        clock=clock,
        started_at=DEMO_CREATED_AT,
        migration_head=migration_head(MIGRATIONS_DIR),
    )
    queue = JobQueue(sessions, clock, QueueConfig())
    return Demo(app, sim, clock, sessions, platform, registry, queue, params)


def _wait_decided(sessions: sessionmaker[Session], session_id: UUID) -> Any:
    deadline = time.monotonic() + DECIDE_WITHIN_S
    g = guardian_sessions.c
    while True:
        with sessions() as s:
            row = s.execute(
                select(g.id, g.status, g.decision, g.terminal_reason, g.decided_at).where(
                    g.id == session_id
                )
            ).one()
        if row.status in TERMINAL:
            return row
        assert time.monotonic() < deadline, f"session {session_id} still {row.status}"
        time.sleep(0.02)


@dataclass
class Decided:
    scenario: ScenarioType
    session: Any  # the session's id, status, decision, terminal reason and decided_at


def _decide_background(demo: Demo, kb: KnowledgeBase) -> dict[UUID, Decided]:
    """``N_DRAWS`` background draws, one at a time, each payment decided by the worker's
    Guardian runner on the service the worker builds."""
    clock = demo.clock

    async def answer_after(seconds: float) -> None:  # the customer's time, on the clock
        clock.advance(timedelta(seconds=seconds))

    service, free_threads = _guardian_service(demo.platform, kb)
    customer = LiveCustomer(demo.sim, load_response_models(), kb.config.classifiers)
    guardian = worker_guardian(service, customer, demo.sessions, clock, wait=answer_after)
    config, responses = load_generator_config(), load_config()
    rng = keyed_rng(config.profiles[PROFILE].seed, "learning-on-demo")
    out: dict[UUID, Decided] = {}
    clock.advance(FIRST_PAYMENT_AFTER)
    guardian.start()
    try:
        for n in range(N_DRAWS):
            clock.advance(BACKGROUND_EVERY)
            with demo.sim.begin() as conn:
                payment = make_background_payment(
                    conn,
                    rng,
                    payment_id=uuid5(BACKGROUND_ID_NAMESPACE, f"learning-on-demo:{n}"),
                    at=clock.now(),
                    config=config,
                    targets=responses.telemetry_targets,
                    thresholds=kb.config.classifiers,
                    coached_share=responses.coached_victims.share,
                )
            if payment is not None:
                session_id = guardian.submit(payment.payment_id)
                out[payment.payment_id] = Decided(
                    payment.scenario, _wait_decided(demo.sessions, session_id)
                )
    finally:
        guardian.stop()
        free_threads()
    return out


def _label(demo: Demo, decided: dict[UUID, Decided]) -> None:
    """Schedule each decided payment's labels by the label arrival model, move the clock past
    the last, and deliver them with ``LABEL_DELIVERY``."""
    spec = load_generator_config().profiles[PROFILE]
    label_config = load_label_config()
    scheduled: list[ScheduledLabel] = []
    for payment_id, d in decided.items():
        if d.session.status != SessionStatus.DECIDED.value:
            continue  # cancelled by the customer: the payment is never made
        outcome = PaymentOutcome(
            str(payment_id), d.scenario, DECISION[d.session.decision], d.session.decided_at
        )
        scheduled += schedule_payment_labels(
            outcome, label_config, seed=spec.seed, maturity_days=spec.maturity_days
        )
    assert scheduled, "no decided payment gets a label"
    with demo.sim.begin() as conn:
        conn.execute(
            label_schedule.insert(),
            [
                {
                    "subject_type": label.subject_type.value,
                    "subject_id": UUID(label.subject_id),
                    "hypothesis_key": label.hypothesis_key,
                    "label_source": label.label_source.value,
                    "due_at": label.due_at,
                }
                for label in scheduled
            ],
        )
    last_due = max(label.due_at for label in scheduled)
    demo.clock.advance(last_due - demo.clock.now() + timedelta(minutes=1))
    # A LABEL_DELIVERY run stops after a bounded number of batches: run it until it is done.
    for n in count():
        demo.queue_job(JobType.LABEL_DELIVERY, f"labels-{n}")
        if demo.run(JobType.LABEL_DELIVERY).get("more") is False:
            return


def _summary(demo: Demo, decided: dict[UUID, Decided]) -> str:
    """What the sessions decided, how they were labelled and what they observed."""
    ids = list(decided)
    with demo.sessions() as s:
        given = Counter(
            f"{r.hypothesis_key}/{r.label_source}"
            for r in s.execute(
                select(labels.c.hypothesis_key, labels.c.label_source).where(
                    labels.c.subject_type == "PAYMENT", labels.c.subject_id.in_(ids)
                )
            )
        )
        probes = s.execute(
            select(func.count())
            .select_from(probe_runs)
            .join(guardian_sessions, guardian_sessions.c.id == probe_runs.c.session_id)
            .where(guardian_sessions.c.payment_id.in_(ids), probe_runs.c.outcome.is_not(None))
        ).scalar_one()
        g, pr = guardian_sessions.c, probe_runs.c
        observed = exists().where(pr.session_id == g.id, pr.outcome.is_not(None))
        # What a learning run needs of a session (docs/12 §2): its stored prior components and
        # a completed observation.
        kinds = Counter(
            f"{r.terminal_reason}{'' if r.prior else ', no prior'}{'' if r.seen else ', no probe'}"
            for r in s.execute(
                select(
                    g.terminal_reason,
                    (g.p_model.is_not(None) & g.anomaly_percentile.is_not(None)).label("prior"),
                    observed.label("seen"),
                ).where(g.payment_id.in_(ids))
            )
        )
    scenarios = Counter(d.scenario.value for d in decided.values())
    decisions = Counter(d.session.decision or d.session.status for d in decided.values())
    return (
        f"{len(decided)} payments from {N_DRAWS} draws {dict(scenarios)},"
        f" decisions {dict(decisions)}, sessions {dict(kinds)}, {probes} completed probes,"
        f" labels {dict(given)}"
    )


def _breakdown(
    gathered: list[LabelledSubject],
    params: LearningParams,
    parent: KnowledgeBase,
    candidate: KnowledgeBase,
    report: dict[str, Any],
) -> str:
    """Why the held-out loss moved: the rows that changed most, and the held-out subjects' loss
    by label and the subjects it moved most, rebuilt from what the run read."""
    usable = [s for s in gathered if s.hypothesis in parent.hypotheses]  # as the run does
    _, held = split_holdout(usable, params.holdout_share)
    profiles = (
        compile_profile(parent, GUARDIAN_PROFILE),
        compile_profile(candidate, GUARDIAN_PROFILE),
    )
    scored = []
    for subject in held:
        before, after = (log_loss([subject], lambda _s, p=p: p) for p in profiles)
        assert before is not None and after is not None
        scored.append((subject, before, after))
    by_label: dict[str, list[tuple[float, float]]] = {}
    for subject, before, after in scored:
        by_label.setdefault(subject.hypothesis, []).append((before, after))
    labels_part = ", ".join(
        f"{h}: {len(v)} subjects, parent {sum(b for b, _ in v) / len(v):.5f},"
        f" candidate {sum(a for _, a in v) / len(v):.5f}"
        for h, v in sorted(by_label.items())
    )
    moved = sorted(scored, key=lambda t: -abs(t[2] - t[1]))[:TOP_SUBJECTS]
    moved_part = "; ".join(
        f"{s.hypothesis} {dict(s.observations)} parent {b:.4f} candidate {a:.4f}"
        for s, b, a in moved
    )
    rows_part = "; ".join(
        f"{r['source']}|{r['hypothesis']} +{r['observations_added']}:"
        f" {[round(x, 3) for x in r['old_mean']]} -> {[round(x, 3) for x in r['new_mean']]}"
        for r in report["top_rows"][:TOP_ROWS]
    )
    return (
        f"held out by label: {labels_part}\n  moved most: {moved_part}\n"
        f"  rows changed most: {rows_part}"
    )


@pytest.mark.slow  # the nightly runs `-m slow`; conftest skips it without DELPHI_RUN_SLOW=1
@pytest.mark.xfail(
    strict=True,
    reason=(
        "TD-16 (#516): every held-out subject is GENUINE; learning sharpens GENUINE's rows to"
        " the background mix (BENEFICIARY_INTEL CLEAN_KNOWN_ENTITY 0.55 -> 0.93), so the ~7%"
        " CLEAN_UNKNOWN genuine payments lose more than the rest gain"
    ),
)
def test_a_learning_run_on_demo_does_not_worsen_the_held_out_log_loss(
    create_database: Callable[[], str], kb: KnowledgeBase, capsys: pytest.CaptureFixture[str]
) -> None:
    started = time.monotonic()
    url = create_database()
    upgrade(url)
    demo = _demo(url, kb)
    try:
        # 1. Seed `demo`, then train the sensing models on it.
        demo.queue_job(JobType.GENERATE_DATASET, "seed", profile=PROFILE)
        demo.run(JobType.GENERATE_DATASET)
        demo.run(JobType.TRAIN_SENSING)
        seeded_at = time.monotonic()
        with demo.sessions() as s:
            active = active_version(s)
        assert active is not None
        # 2. Background payments the worker's Guardian decides; 3. their labels.
        decided = _decide_background(demo, active.kb)
        decided_at = time.monotonic()
        _label(demo, decided)
        # 4. The learning run, requested as the API requests it. What it will read, first, to
        # explain its result.
        with demo.sessions() as s:
            gathered = [
                g.subject
                for g in gather(
                    s,
                    lineage(s, active),
                    max_subjects=demo.platform.settings.learning_max_subjects,
                    known_by=demo.clock.now(),
                )
            ]
        with demo.sessions.begin() as s:
            request_learning_run(s, demo.clock, idempotency_key="learn", created_by=None)
        result = demo.run(JobType.RUN_LEARNING)
        with demo.sessions() as s:
            run = get_learning_run(s, UUID(result["learning_run_id"]))
            assert run is not None and run.candidate_kb_version_id is not None, result
            candidate = get_version(s, run.candidate_kb_version_id)
        assert candidate is not None
        summary = _summary(demo, decided)
        why = _breakdown(gathered, demo.params, active.kb, candidate.kb, run.report)
    finally:
        demo.app.dispose()
        demo.sim.dispose()
    assert run is not None
    report = run.report
    loss = report["held_out_log_loss"]
    with capsys.disabled():  # in the nightly log whether the test passes or not
        print(
            f"\n[#516] learning on demo: KB v{active.id} (sha256 {active.content_sha256[:12]});"
            f" {summary}; run {run.id}: {report['subjects']} subjects learned"
            f" ({report['observations']} observations), {report['held_out']} held out,"
            f" {report['skipped']} skipped, {report['rows_changed']} rows changed;"
            f" held-out log loss parent {loss['parent']} candidate {loss['candidate']};"
            f" candidate KB v{run.candidate_kb_version_id};"
            f" seed+train {seeded_at - started:.0f}s, sessions {decided_at - seeded_at:.0f}s,"
            f" total {time.monotonic() - started:.0f}s;"
            f" {len(gathered)} subjects gathered\n  {why}"
        )
    assert report["held_out"] >= MIN_HELD_OUT, report["held_out"]
    assert loss["parent"] is not None and loss["candidate"] is not None
    assert loss["candidate"] <= loss["parent"]
