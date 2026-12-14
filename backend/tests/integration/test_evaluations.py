"""Evaluations on a real database (docs/22 §1 step 8, docs/16, #125): an admin queues one on the
`test` profile, the worker's `RUN_EVALUATION` generates it in memory and stores the run, and
anyone reads the metrics with their CIs and the markdown report. The bank is never touched."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select

from delphi.api.app import create_app
from delphi.api.security import Permission, Principal, current_principal
from delphi.evaluation import jobs as jobs_module
from delphi.evaluation.jobs import RunEvaluationJob, register_evaluation_jobs
from delphi.evaluation.store import evaluations
from delphi.kb.model import KnowledgeBase
from delphi.kb.store import ensure_kb_v1
from delphi.platform.clock import FixedClock
from delphi.platform.db import make_session_factory, migration_head
from delphi.platform.jobs import (
    JobQueue,
    JobRegistry,
    JobStatus,
    JobType,
    QueueConfig,
    enqueue,
)
from delphi.platform.settings import Settings
from delphi.platform.tables import jobs, users
from delphi.platform.wiring import Platform
from delphi.platform.worker import run_job
from delphi.sim.catalog import datasets

from ._db import MIGRATIONS_DIR, engine_as, upgrade

ADMIN = Principal(UUID(int=10), frozenset(Permission))
VIEWER = Principal(UUID(int=11), frozenset({Permission.VIEW}))
OTHER_ADMIN = Principal(UUID(int=12), frozenset(Permission))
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

    def post(self, body: dict[str, Any], key: UUID | None = None) -> Any:
        return self.client.post(URL, json=body, headers={"Idempotency-Key": str(key or uuid4())})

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
        for n, principal in enumerate((ADMIN, VIEWER, OTHER_ADMIN)):
            s.execute(
                users.insert().values(
                    id=principal.user_id,
                    username=f"user{n}",
                    display_name=f"User {n}",
                    password_hash="unused",
                    role="VIEWER" if principal is VIEWER else "ADMIN",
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
    register_evaluation_jobs(registry, sessions=sessions, clock=clock, git_sha="abc1234")
    app = create_app(platform)
    client = TestClient(app, headers=BROWSER)
    env = Env(platform, client, JobQueue(sessions, clock, QueueConfig()), registry)
    env.as_user(ADMIN)
    yield env
    engine.dispose()


def test_an_admin_runs_an_evaluation_and_anyone_reads_it(env: Env) -> None:
    queued = env.post({"profile": "test", "policies": ["B1", "B2", "DELPHI"]})
    assert queued.status_code == 202, queued.text
    assert queued.json()["type"] == "RUN_EVALUATION"
    assert env.post({"profile": "test"}).status_code == 409  # one at a time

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
    assert (view["profile"], view["dataset_seed"]) == ("test", 1)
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
    assert "evaluation-test-2026-11-29.md" in report.headers["content-disposition"]
    assert report.text.startswith("# Evaluation report, 2026-11-29")
    assert "test profile (seed 1)" in report.text and "Code: `abc1234`" in report.text
    with env.platform.sessions() as s:  # the bank was never touched
        assert s.execute(select(func.count()).select_from(datasets)).scalar_one() == 0


def test_what_cannot_be_evaluated_is_refused_and_queues_nothing(env: Env) -> None:
    """`demo` has no evaluation window; a profile this deployment does not generate, an unknown
    policy, and an empty list are refused (422)."""
    assert env.post({"profile": "demo"}).status_code == 422
    assert env.post({"profile": "test", "policies": ["B3"]}).status_code == 422
    assert env.post({"profile": "test", "policies": []}).status_code == 422
    with env.platform.sessions() as s:
        queued = s.execute(
            select(func.count()).where(jobs.c.type == JobType.RUN_EVALUATION.value)
        ).scalar_one()
    assert queued == 0 and env.count() == 0


def test_a_deployment_without_eval_refuses_it(env: Env) -> None:
    """docs/23 §4: the home server's DELPHI_DATASET_PROFILES leaves `eval` out (its memory)."""
    settings = env.platform.settings.model_copy(update={"dataset_profiles": "test,demo"})
    env.client.app.state.platform = replace(env.platform, settings=settings)  # type: ignore[attr-defined]
    refused = env.post({"profile": "eval"})
    assert refused.status_code == 422 and "DELPHI_DATASET_PROFILES" in refused.json()["detail"]


def test_only_an_admin_runs_one_and_an_unknown_run_is_404(env: Env) -> None:
    env.as_user(VIEWER)
    assert env.post({"profile": "test"}).status_code == 403
    assert env.client.get(f"{URL}/{uuid4()}").status_code == 404
    assert env.client.get(f"{URL}/{uuid4()}/report").status_code == 404


def test_a_key_is_the_users_own(env: Env) -> None:
    """#330 review: the job's key carries the user. Replaying a request gives back its job;
    another admin sending the same key starts their own request, which waits its turn (409),
    instead of being handed the first admin's job."""
    key = uuid4()
    first = env.post({"profile": "test", "policies": ["B1"]}, key)
    assert first.status_code == 202, first.text
    again = env.post({"profile": "test", "policies": ["B1"]}, key)
    assert again.status_code == 202 and again.json()["id"] == first.json()["id"]
    env.as_user(OTHER_ADMIN)
    theirs = env.post({"profile": "test", "policies": ["B2"]}, key)
    assert theirs.status_code == 409, theirs.text  # their own request, refused while one runs
    with env.platform.sessions() as s:
        queued = s.execute(
            select(func.count()).where(jobs.c.type == JobType.RUN_EVALUATION.value)
        ).scalar_one()
    assert queued == 1


def _stored_run(env: Env, n: int) -> UUID:
    """A stored run, as RUN_EVALUATION leaves one, without running the replay."""
    run_id = UUID(int=1_000 + n)
    with env.platform.sessions.begin() as s:
        job = enqueue(
            s, env.platform.clock, JobType.RUN_EVALUATION, idempotency_key=f"test:{n}", params={}
        )
        s.execute(
            evaluations.insert().values(
                id=run_id,
                job_id=job.job_id,
                profile="test",
                dataset_seed=1,
                policies=["B1"],
                seed=7,
                metrics={},
                report="# Evaluation report",
                created_at=T0 + timedelta(minutes=n // 2),  # pairs share an instant
            )
        )
    return run_id


def test_the_runs_are_listed_a_page_at_a_time(env: Env) -> None:
    """docs/16 §1: keyset paging, newest first, through runs created at the same instant."""
    made = [_stored_run(env, n) for n in range(5)]
    newest_first = sorted(made, key=lambda i: ((i.int - 1_000) // 2, i.int), reverse=True)
    env.as_user(VIEWER)
    seen: list[str] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = env.client.get(URL, params=params).json()
        seen += [e["id"] for e in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [str(i) for i in newest_first]
    assert env.client.get(URL, params={"cursor": "not-a-cursor"}).status_code == 422


@pytest.mark.parametrize("lost_at", [1, 2])
def test_a_run_whose_lease_was_lost_stores_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch, lost_at: int
) -> None:
    """#330 review: when the worker loses the job's lease (`report` says False), after the
    dataset or after the replay, the run stops and stores no evaluation."""
    reports: list[float] = []

    def report(progress: float) -> bool:
        reports.append(progress)
        return len(reports) < lost_at

    if lost_at == 2:  # the replay itself is not under test here
        monkeypatch.setattr(jobs_module, "evaluate_dataset", lambda *a, **kw: None)
    job = SimpleNamespace(id=uuid4(), params={"profile": "test", "policies": ["B1"], "seed": 7})
    handler = RunEvaluationJob(env.platform.sessions, env.platform.clock, git_sha="abc1234")
    assert handler(SimpleNamespace(job=job, report=report)) is None  # type: ignore[arg-type]
    assert len(reports) == lost_at and env.count() == 0


def _failed_run(env: Env, profile: str = "test", key: str = "failed") -> UUID:
    """A RUN_EVALUATION that FAILED, as the worker leaves one."""
    with env.platform.sessions.begin() as s:
        job = enqueue(
            s,
            env.platform.clock,
            JobType.RUN_EVALUATION,
            idempotency_key=key,
            params={"profile": profile, "policies": ["B1"], "seed": 7},
            max_attempts=1,
        )
        s.execute(
            jobs.update()
            .where(jobs.c.id == job.job_id)
            .values(status=JobStatus.FAILED.value, attempts=1, error="boom", finished_at=T0)
        )
    return job.job_id


def _status(env: Env, job_id: UUID) -> str:
    with env.platform.sessions() as s:
        return str(s.execute(select(jobs.c.status).where(jobs.c.id == job_id)).scalar_one())


def test_a_retried_run_passes_the_same_checks_as_a_new_one(env: Env) -> None:
    """#341: POST /jobs/{id}/retry on a FAILED RUN_EVALUATION is refused while another
    evaluation is queued (409 JOB_ALREADY_RUNNING), then queued again once none is."""
    failed = _failed_run(env)
    other = env.post({"profile": "test", "policies": ["B1"]})
    assert other.status_code == 202, other.text
    refused = env.client.post(f"/api/v1/jobs/{failed}/retry")
    assert refused.status_code == 409 and refused.json()["code"] == "JOB_ALREADY_RUNNING"
    assert _status(env, failed) == JobStatus.FAILED.value

    with env.platform.sessions.begin() as s:  # the other run ends
        s.execute(
            jobs.update()
            .where(jobs.c.id == UUID(other.json()["id"]))
            .values(status=JobStatus.CANCELLED.value)
        )
    retried = env.client.post(f"/api/v1/jobs/{failed}/retry")
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "QUEUED" and _status(env, failed) == "QUEUED"
    again = env.client.post(f"/api/v1/jobs/{failed}/retry")  # no longer FAILED
    assert again.status_code == 409 and again.json()["code"] == "INVALID_STATE_TRANSITION"


def test_a_run_is_not_retried_onto_a_deployment_without_its_profile(env: Env) -> None:
    """#341: an `eval` run that failed is not queued again where DELPHI_DATASET_PROFILES leaves
    `eval` out (422, as POST /evaluations)."""
    failed = _failed_run(env, profile="eval")
    settings = env.platform.settings.model_copy(update={"dataset_profiles": "test,demo"})
    env.client.app.state.platform = replace(env.platform, settings=settings)  # type: ignore[attr-defined]
    refused = env.client.post(f"/api/v1/jobs/{failed}/retry")
    assert refused.status_code == 422 and "DELPHI_DATASET_PROFILES" in refused.json()["detail"]
    assert _status(env, failed) == JobStatus.FAILED.value


def test_a_run_another_release_queued_fails_clearly(env: Env) -> None:
    """#341, docs/22 §1: a run carrying a param this release does not know (queued by a newer
    one, then rolled back) fails at once, naming the release and the param, and stores
    nothing."""
    with env.platform.sessions.begin() as s:
        enqueue(
            s,
            env.platform.clock,
            JobType.RUN_EVALUATION,
            idempotency_key="newer",
            params={"profile": "test", "policies": ["B1"], "seed": 7, "window_days": 10},
            max_attempts=1,
        )
    job_id = env.run_next()
    with env.platform.sessions() as s:
        job = s.execute(select(jobs).where(jobs.c.id == job_id)).mappings().one()
    assert job["status"] == JobStatus.FAILED.value
    assert "abc1234" in job["error"] and "unknown params: window_days" in job["error"]
    assert env.count() == 0
