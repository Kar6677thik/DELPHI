"""#341: what an evaluation job checks before it runs, and the worker slot's liveness while a long
job runs (docs/22 §1, docs/04 §5.4). The retry's admission needs the database: it is in
tests/integration/test_evaluations.py."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest

from delphi.evaluation.jobs import RunEvaluationJob
from delphi.evaluation.store import unrunnable
from delphi.platform.clock import FixedClock
from delphi.platform.jobs import (
    Job,
    JobContext,
    JobQueue,
    JobRegistry,
    JobStatus,
    JobType,
    QueueConfig,
)
from delphi.platform.worker import Heartbeats, run_job

ALL = frozenset({"test", "eval"})
T0 = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)
OK = {"profile": "test", "policies": ["B1", "DELPHI"], "seed": 7}


def test_params_this_release_knows_are_runnable() -> None:
    assert unrunnable(OK, ALL) == []


@pytest.mark.parametrize(
    ("params", "reason"),
    [
        (OK | {"window_days": 30}, "unknown params: window_days"),
        ({"profile": "test", "policies": ["B1"]}, "missing params: seed"),
        (OK | {"policies": ["B1", "DELPHI-v2"]}, "unknown policies: DELPHI-v2"),
        (OK | {"policies": []}, "policies must be a non-empty list"),
        (OK | {"profile": "demo"}, "profile 'demo' has no evaluation window"),
        (OK | {"profile": "eval"}, "profile 'eval' is not in DELPHI_DATASET_PROFILES"),
        (OK | {"seed": "7"}, "seed '7' is not an integer"),
    ],
)
def test_params_another_release_queued_are_named(params: Mapping[str, Any], reason: str) -> None:
    """A run queued by a newer release, then rolled back, may carry what this one does not
    know; the reasons say what."""
    assert reason in unrunnable(params, frozenset({"test"}))


def test_an_unrunnable_job_fails_before_it_generates_anything() -> None:
    """The job raises at once, naming the release and the reasons; it never opens a session."""
    sessions = cast(Any, lambda: pytest.fail("the job must not read the database"))
    handler = RunEvaluationJob(
        sessions, FixedClock(T0), git_sha="abc1234", allowed_profiles={"test"}
    )
    job = SimpleNamespace(id=uuid4(), params=OK | {"profile": "eval", "window_days": 30})
    ctx = SimpleNamespace(job=job, report=lambda _p: pytest.fail("no progress to report"))
    with pytest.raises(ValueError, match=r"abc1234.*window_days.*'eval'"):
        handler(cast(JobContext, ctx))


@dataclass
class FakeQueue:
    """The queue calls run_job makes, without a database."""

    config: QueueConfig
    renewals: int = 0
    fail_first: bool = False
    outcome: str | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def heartbeat(self, job: Job, worker_id: str, progress: float | None = None) -> bool:
        with self._lock:
            self.renewals += 1
            if self.fail_first and self.renewals == 1:
                raise ConnectionError("database blip")
        return True

    def succeed(self, job: Job, worker_id: str, result: Mapping[str, Any] | None) -> bool:
        self.outcome = "SUCCEEDED"
        return True

    def fail(self, job: Job, worker_id: str, error: str) -> JobStatus | None:
        self.outcome = error
        return JobStatus.FAILED


def _job() -> Job:
    return Job(
        id=uuid4(),
        type=JobType.RUN_EVALUATION,
        status=JobStatus.RUNNING,
        params={},
        attempts=1,
        max_attempts=1,
        idempotency_key="k",
        locked_by="w",
        locked_until=None,
    )


def _run(queue: FakeQueue, beats: Heartbeats, seconds: float) -> None:
    registry = JobRegistry()

    def handler(_ctx: JobContext) -> Mapping[str, Any]:
        time.sleep(seconds)
        return {}

    registry.register(JobType.RUN_EVALUATION, handler)
    beats.beat("default-0")
    run_job(
        cast(JobQueue, queue),
        registry,
        _job(),
        "w",
        alive=lambda: beats.beat("default-0"),
        alive_every_s=beats.max_age_s / 3,
    )


def test_a_slot_running_a_long_job_stays_alive() -> None:
    """#341: the handler holds the slot's thread far longer than the liveness window; the lease
    thread beats for the slot, so /health would stay 200 throughout."""
    beats = Heartbeats(max_age_s=0.3)
    queue = FakeQueue(QueueConfig(lease=timedelta(seconds=0.9)))
    stale: list[list[str]] = []
    watching = threading.Event()

    def watch() -> None:
        while not watching.wait(0.05):
            stale.append(beats.stale())

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    _run(queue, beats, seconds=1.5)
    watching.set()
    watcher.join()
    assert queue.outcome == "SUCCEEDED"
    assert stale and not any(stale)  # never stale while the job ran
    assert queue.renewals >= 3  # the lease is still renewed, every third of it


def test_a_failed_renewal_does_not_stop_the_next() -> None:
    """A database blip in one renewal does not end the lease thread (it used to die with the
    exception, and the lease then expired under a running job)."""
    beats = Heartbeats(max_age_s=0.3)
    queue = FakeQueue(QueueConfig(lease=timedelta(seconds=0.6)), fail_first=True)
    _run(queue, beats, seconds=1.0)
    assert queue.outcome == "SUCCEEDED" and queue.renewals >= 3
