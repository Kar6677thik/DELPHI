"""Evaluations on a real database (docs/22 §1 step 8, docs/16, #125): an admin queues one on the
bank's `test` dataset, the worker's `RUN_EVALUATION` regenerates it in memory and stores the
run, and anyone reads the metrics with their CIs and the markdown report."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select

from delphi.api.app import create_app
from delphi.api.security import Permission, Principal, current_principal
from delphi.evaluation.jobs import register_evaluation_jobs
from delphi.evaluation.store import evaluations
from delphi.kb.model import KnowledgeBase
from delphi.kb.store import ensure_kb_v1
from delphi.platform.clock import FixedClock
from delphi.platform.db import make_session_factory, migration_head
from delphi.platform.jobs import JobQueue, JobRegistry, JobStatus, JobType, QueueConfig, enqueue
from delphi.platform.settings import Settings
from delphi.platform.tables import jobs, users
from delphi.platform.wiring import Platform
from delphi.platform.worker import run_job
from delphi.sim.catalog import READY, datasets

from ._db import MIGRATIONS_DIR, engine_as, upgrade

ADMIN = Principal(UUID(int=10), frozenset(Permission))
VIEWER = Principal(UUID(int=11), frozenset({Permission.VIEW}))
T0 = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)
BROWSER = {"X-Delphi-Csrf": "1", "Origin": "http://testserver"}
URL = "/api/v1/evaluations"
WORKER = "worker-1"


@dataclass
class Env:
    platform: Platform
    client: TestClient
    queue: JobQueue
    registry: JobRegistry

    def as_user(self, principal: Principal) -> None:
        self.client.app.dependency_overrides[current_principal] = lambda: principal  # type: ignore[attr-defined]

    def post(self, body: dict[str, Any]) -> Any:
        return self.client.post(URL, json=body, headers={"Idempotency-Key": str(uuid4())})

    def add_dataset(self, profile: str = "test") -> UUID:
        """The bank's dataset row as GENERATE_DATASET leaves it, without the personas."""
        dataset_id = uuid4()
        with self.platform.sessions.begin() as s:
            job = enqueue(
                s,
                self.platform.clock,
                JobType.GENERATE_DATASET,
                idempotency_key=f"seed-{profile}",
                params={"profile": profile, "personas": False},
            )
            s.execute(
                datasets.insert().values(
                    id=dataset_id,
                    job_id=job.job_id,
                    profile=profile,
                    seed=1,
                    generator_version=1,
                    status=READY,
                    stats={},
                    created_at=T0,
                )
            )
        return dataset_id

    def run_next(self) -> UUID:
        job = self.queue.claim(WORKER, frozenset({JobType.RUN_EVALUATION}))
        assert job is not None
        run_job(self.queue, self.registry, job, WORKER)
        return job.id

    def count(self) -> int:
        with self.platform.sessions() as s:
            return int(s.execute(select(func.count()).select_from(evaluations)).scalar_one())


@pytest.fixture
def env(create_database: Callable[[], str], kb: KnowledgeBase) -> Iterator[Env]:
    url = create_database()
    upgrade(url)
    engine: Engine = engine_as(url, "delphi_app")
    clock = FixedClock(T0)
    sessions = make_session_factory(engine)
    with sessions.begin() as s:
        ensure_kb_v1(s, clock, kb)
        for n, principal in enumerate((ADMIN, VIEWER)):
            s.execute(
                users.insert().values(
                    id=principal.user_id,
                    username=f"user{n}",
                    display_name=f"User {n}",
                    password_hash="unused",
                    role="ADMIN" if principal is ADMIN else "VIEWER",
                    disabled=False,
                    created_at=T0,
                    version=1,
                )
            )
    platform = Platform(
        settings=Settings(database_url=url, migrations_dir=MIGRATIONS_DIR),
        engine=engine,
        sessions=sessions,
        clock=clock,
        started_at=T0,
        migration_head=migration_head(MIGRATIONS_DIR),
    )
    registry = JobRegistry()
    register_evaluation_jobs(registry, sessions=sessions, clock=clock, workers=1, git_sha="abc1234")
    app = create_app(platform)
    client = TestClient(app, headers=BROWSER)
    env = Env(platform, client, JobQueue(sessions, clock, QueueConfig()), registry)
    env.as_user(ADMIN)
    yield env
    engine.dispose()


def test_an_admin_runs_an_evaluation_and_anyone_reads_it(env: Env) -> None:
    dataset_id = env.add_dataset()
    queued = env.post({"dataset_id": str(dataset_id), "policies": ["B1", "B2", "DELPHI"]})
    assert queued.status_code == 202, queued.text
    assert queued.json()["type"] == "RUN_EVALUATION"
    assert env.post({"dataset_id": str(dataset_id)}).status_code == 409  # one at a time

    job_id = env.run_next()
    with env.platform.sessions() as s:
        job = s.execute(select(jobs).where(jobs.c.id == job_id)).mappings().one()
    assert job["status"] == JobStatus.SUCCEEDED.value, job["error"]
    evaluation_id = job["result"]["evaluation_id"]

    env.as_user(VIEWER)
    listed = env.client.get(URL).json()["items"]
    assert [e["id"] for e in listed] == [evaluation_id]
    view = env.client.get(f"{URL}/{evaluation_id}").json()
    assert view["policies"] == ["B1", "B2", "DELPHI"] and view["seed"] == 7
    assert set(view["metrics"]) == {"B1", "B2", "DELPHI"}  # three policies (E2E-S5)
    recall = view["metrics"]["DELPHI"]["fraud_recall_count"]
    assert set(recall) == {"value", "low", "high"}
    assert isinstance(recall["value"], float) and recall["low"] <= recall["value"] <= recall["high"]
    # An unresolved hold makes a resolution time +∞, carried as "inf" (JSON has no infinity).
    bounds = [
        v
        for metrics in view["metrics"].values()
        for e in metrics.values()
        for v in e.values()
        if isinstance(v, str)
    ]
    assert set(bounds) <= {"inf"}

    report = env.client.get(f"{URL}/{evaluation_id}/report")
    assert report.status_code == 200
    assert report.headers["content-type"].startswith("text/markdown")
    assert "evaluation-2026-11-29.md" in report.headers["content-disposition"]
    assert report.text.startswith("# Evaluation report, 2026-11-29")
    assert f"Dataset: `{dataset_id}`" in report.text and "Code: `abc1234`" in report.text


def test_what_cannot_be_evaluated_is_refused_and_queues_nothing(env: Env) -> None:
    assert env.post({"dataset_id": str(uuid4())}).status_code == 409  # no dataset yet
    dataset_id = env.add_dataset("demo")
    assert env.post({"dataset_id": str(dataset_id)}).status_code == 422  # no window
    assert env.post({"dataset_id": str(uuid4())}).status_code == 422  # not the bank's
    bad = env.post({"dataset_id": str(dataset_id), "policies": ["B3"]})
    assert bad.status_code == 422
    with env.platform.sessions() as s:
        queued = s.execute(
            select(func.count()).where(jobs.c.type == JobType.RUN_EVALUATION.value)
        ).scalar_one()
    assert queued == 0 and env.count() == 0


def test_only_an_admin_runs_one_and_an_unknown_run_is_404(env: Env) -> None:
    dataset_id = env.add_dataset()
    env.as_user(VIEWER)
    assert env.post({"dataset_id": str(dataset_id)}).status_code == 403
    assert env.client.get(f"{URL}/{uuid4()}").status_code == 404
    assert env.client.get(f"{URL}/{uuid4()}/report").status_code == 404
