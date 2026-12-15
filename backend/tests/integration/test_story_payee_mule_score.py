"""Kamala's S-1 payee scores p_mule < 0.5 under the trained mule scorer (docs/14 §6, docs/13 §6,
docs/tech-debt TD-9, #489).

The payee is a 3-day-old XBK2 account with no money through it. If the scorer rated it at or
above the KB's ``mule_score_high`` (0.50), S-1's BENEFICIARY_INTEL would read HIGH_MULE_SCORE
instead of CLEAN_UNKNOWN (docs/08 §5), and the story's passive outcomes (ENG-S1) would break.
The `demo` seed is the one the story runs on.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta

import pytest
from sqlalchemy import select

from delphi.kb.model import KnowledgeBase
from delphi.kb.store import ensure_kb_v1
from delphi.platform.clock import FixedClock
from delphi.platform.db import make_session_factory
from delphi.platform.jobs import JobQueue, JobRegistry, JobStatus, JobType, QueueConfig, enqueue
from delphi.platform.tables import jobs
from delphi.platform.worker import run_job
from delphi.sensing.artifacts import ArtifactKind, active_artifacts
from delphi.sensing.jobs import register_sensing_jobs
from delphi.sensing.mule_scores import MuleScores, MuleSweepLimits
from delphi.sim.history import IST
from delphi.sim.jobs import register_sim_jobs
from delphi.sim.persona_config import load_persona_config
from delphi.sim.personas import load_manifest
from delphi.sim.truth import persona_manifests

from ._db import engine_as, upgrade

DEMO_CREATED_AT = datetime(2026, 11, 1, tzinfo=UTC)  # `demo` ends its history at the seed's now
WORKER = "worker-1"


@pytest.mark.slow
@pytest.mark.skipif(
    os.environ.get("DELPHI_RUN_SLOW") != "1", reason="slow: set DELPHI_RUN_SLOW=1 to run"
)
def test_kamalas_payee_scores_below_half_on_the_demo_seed(
    create_database: Callable[[], str], kb: KnowledgeBase
) -> None:
    url = create_database()
    upgrade(url)
    app, sim = engine_as(url, "delphi_app"), engine_as(url, "delphi_sim")
    try:
        clock = FixedClock(DEMO_CREATED_AT)
        sessions = make_session_factory(app)
        with sessions.begin() as s:
            ensure_kb_v1(s, clock, kb)
        registry = JobRegistry()
        register_sim_jobs(registry, sim_engine=sim, clock=clock, kb=kb)
        sweep = MuleSweepLimits(batch=500, max_per_run=10**9)  # no sweep runs here
        register_sensing_jobs(
            registry, engine=app, sessions=sessions, clock=clock, mule_sweep=sweep
        )
        queue = JobQueue(sessions, clock, QueueConfig())
        # Seed `demo` with its personas, then run the TRAIN_SENSING job the seed queues.
        with sessions.begin() as s:
            enqueue(
                s,
                clock,
                JobType.GENERATE_DATASET,
                idempotency_key="seed",
                params={"profile": "demo"},
            )
        for job_type in (JobType.GENERATE_DATASET, JobType.TRAIN_SENSING):
            job = queue.claim(WORKER, frozenset({job_type}))
            assert job is not None, job_type
            run_job(queue, registry, job, WORKER)
            with sessions() as s:
                row = s.execute(select(jobs).where(jobs.c.id == job.id)).mappings().one()
            assert row["status"] == JobStatus.SUCCEEDED, row["error"]
        with app.connect() as conn:
            assert ArtifactKind.MULE in active_artifacts(conn)
        with sim.connect() as conn:
            stored = conn.execute(select(persona_manifests.c.manifest)).scalar_one()
        manifest = load_manifest(stored, load_persona_config())
        payee, story = manifest.story_payees["S1"], manifest.stories["S1"]
        # The story's T: the first day after the history, at S-1's scripted 23:40 IST.
        day = (DEMO_CREATED_AT + timedelta(days=1)).astimezone(IST).date()
        hours, minutes = (int(x) for x in (story.local_time or "12:00").split(":"))
        at = datetime.combine(day, time(hours, minutes), tzinfo=IST).astimezone(UTC)
        scores = MuleScores(app, FixedClock(at))
        p_at_story = scores.p_mule(payee, at)
        # The earliest a sweep could have cached its score: the end of the history, when the
        # account is youngest.
        p_at_history_end = scores.p_mule(payee, DEMO_CREATED_AT)
    finally:
        app.dispose()
        sim.dispose()
    print(f"S-1 payee p_mule: {p_at_story:.4f} at T, {p_at_history_end:.4f} at the history's end")
    high = kb.config.classifiers.mule_score_high  # HIGH_MULE_SCORE from here (docs/08 §5)
    assert p_at_story < high
    assert p_at_history_end < high
