"""Sensing artifacts on a real database (docs/13 §4, §7, FR-SNS-06, #88): the gate rules, the
`TRAIN_SENSING` job with stand-in trainers, and `POST /admin/sensing/train`."""

from __future__ import annotations

import io
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import joblib
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.exc import IntegrityError
from structlog.testing import capture_logs

from delphi.api.app import create_app
from delphi.api.security import Permission, Principal, current_principal
from delphi.platform.clock import FixedClock
from delphi.platform.db import make_session_factory, migration_head
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.jobs import JobContext, JobQueue, JobStatus, JobType, enqueue
from delphi.platform.settings import Settings
from delphi.platform.tables import jobs, outbox_events, users
from delphi.platform.wiring import Platform
from delphi.sensing.api import retrain_obsolete
from delphi.sensing.artifacts import (
    ArtifactIntegrityError,
    ArtifactKind,
    ArtifactStatus,
    TrainedModel,
    active_artifacts,
    load_blob,
    model_artifacts,
    store_artifact,
)
from delphi.sensing.jobs import LeaseLostError, NoDatasetError, TrainingRequest, TrainSensingJob
from delphi.sensing.trainers import train_prior_artifact
from delphi.sim.catalog import READY, datasets
from delphi.sim.generator_config import load_generator_config

from ._db import MIGRATIONS_DIR, engine_as, upgrade

T0 = datetime(2026, 11, 11, 6, 0, tzinfo=UTC)
CUTOFF = T0 - timedelta(days=60)
HISTORY_END = load_generator_config().fixed_history_end  # the `test` profile's
ADMIN = Principal(UUID(int=10), frozenset(Permission))
BROWSER = {"X-Delphi-Csrf": "1", "Origin": "http://testserver"}


def _model(kind: ArtifactKind, *, passed: bool, blob: bytes = b"model") -> TrainedModel:
    return TrainedModel(
        kind=kind,
        blob=blob,
        metrics={"auc": 0.9 if passed else 0.5},
        feature_list=("a", "b"),
        training_cutoff=CUTOFF,
        gate_passed=passed,
        gate_reasons=() if passed else ("AUC 0.5 < 0.85",),
    )


@dataclass
class Env:
    platform: Platform
    clock: FixedClock
    client: TestClient

    def store(self, model: TrainedModel) -> ArtifactStatus:
        with self.platform.sessions.begin() as s:
            return store_artifact(s, self.clock, model, dataset_id=None, job_id=None).status

    def statuses(self, kind: ArtifactKind) -> list[tuple[int, str, bool]]:
        a = model_artifacts.c
        with self.platform.sessions() as s:
            rows = s.execute(
                select(a.version, a.status, a.gate_passed)
                .where(a.kind == kind.value)
                .order_by(a.version)
            )
            return [(r.version, r.status, r.gate_passed) for r in rows]

    def add_dataset(self) -> UUID:
        dataset_id = uuid4()
        with self.platform.sessions.begin() as s:
            job = enqueue(s, self.clock, JobType.GENERATE_DATASET, idempotency_key="seed")
            s.execute(
                datasets.insert().values(
                    id=dataset_id,
                    job_id=job.job_id,
                    profile="test",
                    seed=1,
                    generator_version=1,
                    status=READY,
                    stats={},
                    created_at=T0,
                )
            )
        return dataset_id

    def train_job(self) -> JobContext:
        """A TRAIN_SENSING job claimed by a worker, as the job loop hands it to the handler."""
        with self.platform.sessions.begin() as s:
            enqueue(s, self.clock, JobType.TRAIN_SENSING, idempotency_key=str(uuid4()))
        queue = JobQueue(self.platform.sessions, self.clock)
        job = queue.claim("w1", frozenset({JobType.TRAIN_SENSING}))
        assert job is not None
        return JobContext(job=job, queue=queue, worker_id="w1")


@pytest.fixture
def env(create_database: Callable[[], str]) -> Iterator[Env]:
    url = create_database()
    upgrade(url)
    engine: Engine = engine_as(url, "delphi_app")
    clock = FixedClock(T0)
    platform = Platform(
        settings=Settings(database_url=url, migrations_dir=MIGRATIONS_DIR),
        engine=engine,
        sessions=make_session_factory(engine),
        clock=clock,
        started_at=T0,
        migration_head=migration_head(MIGRATIONS_DIR),
    )
    with platform.sessions.begin() as s:
        s.execute(
            users.insert().values(
                id=ADMIN.user_id,
                username="admin",
                display_name="Admin",
                password_hash="unused",
                role="ADMIN",
                disabled=False,
                created_at=T0,
                version=1,
            )
        )
    app = create_app(platform)
    app.dependency_overrides[current_principal] = lambda: ADMIN
    yield Env(platform, clock, TestClient(app, headers=BROWSER))
    engine.dispose()


def _lightgbm(kind: ArtifactKind) -> TrainedModel:
    """An artifact stored before XGBoost replaced LightGBM (ADR-0020)."""
    blob = io.BytesIO()
    payload = {"format": 2 if kind is ArtifactKind.PRIOR else 1, "classes": ["GENUINE", "ATO"]}
    joblib.dump(payload, blob)
    model = _model(kind, passed=True, blob=blob.getvalue())
    return replace(model, training_cutoff=HISTORY_END)


# ------------------------------------------------------------------------------ gate rules


def test_the_first_artifact_activates_even_below_its_gate(env: Env) -> None:
    assert env.store(_model(ArtifactKind.PRIOR, passed=False)) is ArtifactStatus.ACTIVE
    assert env.statuses(ArtifactKind.PRIOR) == [(1, "ACTIVE", False)]
    with env.platform.sessions() as s:
        events = s.execute(select(outbox_events.c.type, outbox_events.c.payload)).all()
    assert [e.type for e in events] == ["artifact.activated"]
    assert events[0].payload["gate_passed"] is False


def test_a_failed_gate_keeps_the_active_artifact(env: Env) -> None:
    env.store(_model(ArtifactKind.MULE, passed=True))
    assert env.store(_model(ArtifactKind.MULE, passed=False)) is ArtifactStatus.FAILED_GATE
    assert env.statuses(ArtifactKind.MULE) == [(1, "ACTIVE", True), (2, "FAILED_GATE", False)]
    with env.platform.sessions() as s:
        assert active_artifacts(s)[ArtifactKind.MULE].version == 1
        activated = s.execute(
            select(func.count()).where(outbox_events.c.type == "artifact.activated")
        ).scalar_one()
    assert activated == 1  # the failed one announced nothing


def test_a_passing_gate_retires_the_previous_artifact(env: Env) -> None:
    env.store(_model(ArtifactKind.ANOMALY, passed=False))
    env.store(_model(ArtifactKind.ANOMALY, passed=True))
    assert env.statuses(ArtifactKind.ANOMALY) == [(1, "RETIRED", False), (2, "ACTIVE", True)]
    env.store(_model(ArtifactKind.PRIOR, passed=True))  # kinds are independent
    with env.platform.sessions() as s:
        active = active_artifacts(s)
    assert {k: a.version for k, a in active.items()} == {
        ArtifactKind.ANOMALY: 2,
        ArtifactKind.PRIOR: 1,
    }


def test_the_database_allows_one_active_artifact_per_kind(env: Env) -> None:
    env.store(_model(ArtifactKind.PRIOR, passed=True))
    env.store(_model(ArtifactKind.PRIOR, passed=True))
    with pytest.raises(IntegrityError), env.platform.sessions.begin() as s:
        s.execute(update(model_artifacts).values(status="ACTIVE"))


def test_an_edited_blob_is_refused(env: Env) -> None:
    env.store(_model(ArtifactKind.PRIOR, passed=True, blob=b"original"))
    with env.platform.sessions() as s:
        artifact = active_artifacts(s)[ArtifactKind.PRIOR]
        assert load_blob(s, artifact.id) == b"original"
    with env.platform.sessions.begin() as s:
        s.execute(text("UPDATE delphi.model_artifacts SET blob = 'tampered'::bytea"))
    with env.platform.sessions() as s, pytest.raises(ArtifactIntegrityError):
        load_blob(s, artifact.id)


# ------------------------------------------------------------------------- TRAIN_SENSING


def _fixed(
    kind: ArtifactKind, calls: list[ArtifactKind]
) -> Callable[[TrainingRequest], TrainedModel]:
    def train(request: TrainingRequest) -> TrainedModel:
        calls.append(kind)
        assert request.dataset.profile == "test"
        return _model(kind, passed=True)

    return train


def test_the_job_trains_the_registered_kinds_and_skips_the_rest(env: Env) -> None:
    dataset_id = env.add_dataset()
    calls: list[ArtifactKind] = []
    job = TrainSensingJob(
        env.platform.engine,
        env.platform.sessions,
        env.clock,
        {k: _fixed(k, calls) for k in (ArtifactKind.PRIOR, ArtifactKind.ANOMALY)},
    )
    ctx = env.train_job()
    result = job(ctx)
    assert result is not None
    assert result["dataset_id"] == str(dataset_id)
    assert [a["kind"] for a in result["artifacts"]] == ["PRIOR", "ANOMALY"]
    assert result["skipped"] == ["MULE"]
    again = job(ctx)  # a retried attempt reuses what it stored and trains nothing
    assert again == result and calls == [ArtifactKind.PRIOR, ArtifactKind.ANOMALY]
    with env.platform.sessions() as s:
        stored = s.execute(select(model_artifacts.c.dataset_id, model_artifacts.c.job_id)).all()
    assert set(stored) == {(dataset_id, ctx.job.id)}


def test_a_refused_activation_still_checks_the_lease(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#476 review: when a kind's activation is refused (docs/06 §11), the job reports progress
    before the next kind, so a worker that lost the job meanwhile stores nothing more."""
    env.add_dataset()
    calls: list[ArtifactKind] = []
    job = TrainSensingJob(
        env.platform.engine,
        env.platform.sessions,
        env.clock,
        {k: _fixed(k, calls) for k in (ArtifactKind.PRIOR, ArtifactKind.ANOMALY)},
    )
    ctx = env.train_job()

    def refuse(*_: object, **__: object) -> None:
        with env.platform.sessions.begin() as s:  # another worker took the job meanwhile
            s.execute(update(jobs).where(jobs.c.id == ctx.job.id).values(locked_by="w2"))
        raise DelphiError("it breaks the open-mass sum", code=ProblemCode.KB_VALIDATION_FAILED)

    monkeypatch.setattr("delphi.sensing.jobs.store_artifact", refuse)
    with pytest.raises(LeaseLostError):
        job(ctx)
    assert calls == [ArtifactKind.PRIOR]


def test_the_job_needs_a_dataset(env: Env) -> None:
    job = TrainSensingJob(env.platform.engine, env.platform.sessions, env.clock, {})
    with pytest.raises(NoDatasetError):
        job(env.train_job())


# --------------------------------------------------------------- POST /admin/sensing/train

URL = "/api/v1/admin/sensing/train"


def test_retraining_needs_a_dataset(env: Env) -> None:
    response = env.client.post(URL, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 409 and response.json()["code"] == "INVALID_STATE_TRANSITION"


def test_an_admin_queues_one_training_job_at_a_time(env: Env) -> None:
    dataset_id = env.add_dataset()
    key = str(uuid4())
    first = env.client.post(URL, headers={"Idempotency-Key": key})
    assert first.status_code == 202, first.text
    assert first.json()["type"] == "TRAIN_SENSING" and first.json()["status"] == "QUEUED"
    replay = env.client.post(URL, headers={"Idempotency-Key": key})
    assert replay.json()["id"] == first.json()["id"]
    busy = env.client.post(URL, headers={"Idempotency-Key": str(uuid4())})
    assert busy.status_code == 409 and busy.json()["code"] == "JOB_ALREADY_RUNNING"
    with env.platform.sessions() as s:
        params = s.execute(
            select(jobs.c.params).where(jobs.c.type == JobType.TRAIN_SENSING.value)
        ).scalar_one()
    assert params == {"dataset_id": str(dataset_id)}


def test_a_kind_with_nothing_to_train_is_recorded_not_retried(env: Env) -> None:
    """#162 review: with no labelled payment to learn from, PRIOR is recorded under
    `not_trained` with its reason, the job succeeds, and the next kinds still train."""
    env.add_dataset()  # a dataset row, but no payments and no labels
    calls: list[ArtifactKind] = []
    job = TrainSensingJob(
        env.platform.engine,
        env.platform.sessions,
        env.clock,
        {
            ArtifactKind.PRIOR: train_prior_artifact,
            ArtifactKind.ANOMALY: _fixed(ArtifactKind.ANOMALY, calls),
        },
    )
    result = job(env.train_job())
    assert result is not None
    assert [r["kind"] for r in result["not_trained"]] == ["PRIOR"]
    assert "no labelled payment" in result["not_trained"][0]["reason"]
    assert [a["kind"] for a in result["artifacts"]] == ["ANOMALY"] and calls == [
        ArtifactKind.ANOMALY
    ]
    assert result["cutoff"] == T0.isoformat()  # not the seed's: the clock


# --------------------------------------------------------------- obsolete formats (ADR-0020)


def _training_jobs(env: Env) -> list[dict[str, object]]:
    with env.platform.sessions() as s:
        found = s.execute(select(jobs.c.params).where(jobs.c.type == JobType.TRAIN_SENSING.value))
        return [dict(p) for p in found.scalars()]


def _start_worker(env: Env) -> bool:
    """What the worker does about old models when it starts; whether it queued a new job."""
    with env.platform.sessions.begin() as s:
        queued = retrain_obsolete(s, env.clock)
    return queued is not None and queued.created


@pytest.mark.parametrize("kind", [ArtifactKind.PRIOR, ArtifactKind.MULE])
def test_a_failed_gate_still_replaces_an_obsolete_model(env: Env, kind: ArtifactKind) -> None:
    """Nothing can score with the old one, so keeping it would leave the bank with no model."""
    env.store(_lightgbm(kind))
    assert env.store(_model(kind, passed=False)) is ArtifactStatus.ACTIVE
    assert env.statuses(kind) == [(1, "RETIRED", True), (2, "ACTIVE", False)]


def test_a_worker_retrains_obsolete_models_once(env: Env) -> None:
    dataset = env.add_dataset()
    env.store(_lightgbm(ArtifactKind.PRIOR))
    env.store(_lightgbm(ArtifactKind.MULE))
    assert _start_worker(env)
    assert not _start_worker(env)  # a restart finds the same artifacts and the same job
    assert _training_jobs(env) == [{"dataset_id": str(dataset), "cutoff": "history_end"}]


@pytest.mark.parametrize("status", [JobStatus.FAILED, JobStatus.SUCCEEDED])
def test_a_retrain_that_left_the_old_models_is_reported_at_every_start(
    env: Env, status: JobStatus
) -> None:
    """A FAILED job, or one that finished without a PRIOR (``not_trained``), is not run again:
    the worker says so instead of claiming it queued a retrain."""
    env.add_dataset()
    env.store(_lightgbm(ArtifactKind.PRIOR))
    with capture_logs() as first:
        assert _start_worker(env)
    assert [e["event"] for e in first] == ["sensing.retrain_queued"]
    with capture_logs() as waiting:
        assert not _start_worker(env)  # still QUEUED: nothing new to say
    assert waiting == []
    with env.platform.sessions.begin() as s:
        s.execute(
            update(jobs)
            .where(jobs.c.type == JobType.TRAIN_SENSING.value)
            .values(status=status.value, finished_at=T0)
        )
    with capture_logs() as after:
        assert not _start_worker(env)
    [entry] = after
    assert (entry["event"], entry["log_level"]) == ("sensing.retrain_left_obsolete_models", "error")
    assert entry["kinds"] == ["PRIOR"] and entry["status"] == status.value


def test_a_model_trained_after_the_history_is_replaced_on_every_label_known(env: Env) -> None:
    dataset = env.add_dataset()
    later = replace(_lightgbm(ArtifactKind.PRIOR), training_cutoff=HISTORY_END + timedelta(days=1))
    env.store(later)
    assert _start_worker(env)
    assert _training_jobs(env) == [{"dataset_id": str(dataset)}]


def test_a_worker_leaves_current_damaged_and_missing_models_alone(env: Env) -> None:
    env.add_dataset()
    assert not _start_worker(env)  # nothing trained yet: the seed trains it
    env.store(_model(ArtifactKind.PRIOR, passed=True))  # not a joblib blob at all
    env.store(_model(ArtifactKind.ANOMALY, passed=True))
    assert not _start_worker(env)
    assert _training_jobs(env) == []


def test_a_worker_starts_with_obsolete_models_and_no_dataset(env: Env) -> None:
    env.store(_lightgbm(ArtifactKind.PRIOR))
    assert not _start_worker(env)
