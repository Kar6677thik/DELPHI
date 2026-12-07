"""``PROBE_YIELD_DAILY``, ``probe_yield_daily`` and ``GET /learning/probe-yield`` on a real
database (docs/12 §5, FR-LRN-05, #356).

The job runs as the worker would run it: the scheduler enqueues it on the platform clock and a
worker claims it. Its "today" and every run's day come from that clock, so advancing it is how
sim-days pass (the owner's third answer on #356).
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import inspect, select, text

from delphi.api.app import create_app
from delphi.api.security import Permission, Principal, current_principal
from delphi.kb.model import KnowledgeBase
from delphi.learning.dirichlet import LearningParams
from delphi.learning.drift import ALERT, DriftConfig
from delphi.learning.jobs import register_learning_jobs
from delphi.learning.probe_yield import probe_yield_daily
from delphi.platform.db import migration_head
from delphi.platform.jobs import JobQueue, JobRegistry, JobType, jobs
from delphi.platform.scheduler import Scheduler
from delphi.platform.settings import Settings
from delphi.platform.wiring import Platform
from delphi.platform.worker import run_job

from ._db import MIGRATIONS_DIR
from .test_guardian_store import T0, Env, env  # noqa: F401 - the env fixture
from .test_yield_drift_coaching import CONFIG, PROBE, N, _stream

VIEWER = Principal(UUID(int=12), frozenset({Permission.VIEW}))
WORKER = "w1"
SETTINGS = Settings(database_url="postgresql://unused/db", migrations_dir=MIGRATIONS_DIR)
RUN_AT = time(19, 0)  # after 00:15 IST (18:45 UTC), so each UTC day has its own slot
Run = tuple[str, datetime, float | None, str]  # probe_key, completed_at, bits, status


def _at(day: date, at: time = time(12, 0)) -> datetime:
    return datetime.combine(day, at, tzinfo=UTC)


def _sessions(e: Env, n: int) -> list[UUID]:
    """``n`` Guardian sessions, each on a payment of its own: a run is one per session and
    source, so the drift stream needs thousands. Inserted in one statement."""
    payment = e.payment()
    with e.owner.begin() as conn:
        payer, payee = conn.execute(
            text("SELECT payer_account_id, payee_account_id FROM bank.payments WHERE id = :p"),
            {"p": payment},
        ).one()
        return list(
            conn.execute(
                text(
                    "WITH p AS (INSERT INTO bank.payments (id, payer_account_id,"
                    " payee_account_id, amount_paise, channel, initiated_at, status, origin)"
                    " SELECT gen_random_uuid(), :a, :b, 100, 'UPI_PUSH', :t,"
                    " 'PENDING_GUARDIAN', 'DEMO' FROM generate_series(1, :n) RETURNING id)"
                    " INSERT INTO delphi.guardian_sessions (id, payment_id, status, kb_version_id,"
                    " mode, runner, rng_seed, started_at)"
                    " SELECT gen_random_uuid(), p.id, 'CREATED', :kb, 'LIVE', 'API', 7, :t FROM p"
                    " RETURNING id"
                ),
                {"a": payer, "b": payee, "t": T0, "n": n, "kb": e.kb_version_id},
            ).scalars()
        )


def _runs(e: Env, runs: Sequence[Run]) -> None:
    rows = [
        {
            "id": uuid4(),
            "s": session,
            "k": key,
            "st": status,
            "b": bits,
            "t": at,
        }
        for session, (key, at, bits, status) in zip(_sessions(e, len(runs)), runs, strict=True)
    ]
    with e.owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO delphi.probe_runs (id, session_id, seq, probe_key, mode, status,"
                " info_yield_bits, outcome, started_at, completed_at)"
                " VALUES (:id, :s, 1, :k, 'PASSIVE', :st, :b, 'OBSERVED', :t, :t)"
            ),
            rows,
        )


def _job(e: Env, config: DriftConfig = CONFIG) -> dict[str, Any]:
    """One PROBE_YIELD_DAILY on today's slot: enqueued by the scheduler, run by a worker."""
    registry = JobRegistry()
    register_learning_jobs(
        registry,
        sessions=e.sessions,
        clock=e.clock,
        params=LearningParams(),
        max_subjects=10,
        drift=config,
    )
    Scheduler(e.sessions, e.clock, registry).tick()
    queue = JobQueue(e.sessions, e.clock)
    job = queue.claim(WORKER, frozenset({JobType.PROBE_YIELD_DAILY}))
    assert job is not None
    run_job(queue, registry, job, WORKER)
    with e.sessions() as s:
        row = s.execute(select(jobs).where(jobs.c.id == job.id)).mappings().one()
    assert row["status"] == "SUCCEEDED", row["error"]
    return dict(row["result"])


def _rows(e: Env) -> list[tuple[str, date, int, float]]:
    t = probe_yield_daily.c
    with e.owner.connect() as conn:
        return [
            (r.source_key, r.day, r.n, round(r.mean_info_yield_bits, 9))
            for r in conn.execute(
                select(t.source_key, t.day, t.n, t.mean_info_yield_bits).order_by(
                    t.source_key, t.day
                )
            )
        ]


def _to(e: Env, day: date) -> None:
    e.clock.advance(_at(day, RUN_AT) - e.clock.now())


@pytest.fixture
def client(env: Env) -> Iterator[TestClient]:  # noqa: F811
    platform = Platform(
        settings=SETTINGS,
        engine=env.owner,
        sessions=env.sessions,
        clock=env.clock,
        started_at=T0,
        migration_head=migration_head(MIGRATIONS_DIR),
    )
    app = create_app(platform)
    app.dependency_overrides[current_principal] = lambda: VIEWER
    yield TestClient(app)


def test_the_table_matches_its_migration(env: Env) -> None:  # noqa: F811
    reflected = inspect(env.owner).get_columns("probe_yield_daily", schema="delphi")
    assert [c["name"] for c in reflected] == [c.name for c in probe_yield_daily.columns]


def test_completed_runs_give_daily_rows_and_a_rerun_changes_nothing(env: Env) -> None:  # noqa: F811
    d1 = T0.date() + timedelta(days=1)
    d2 = d1 + timedelta(days=1)
    _runs(
        env,
        [
            ("CALL_STATUS", _at(d1, time(0, 0)), 0.2, "COMPLETED"),
            ("CALL_STATUS", _at(d1, time(23, 59, 59)), 0.4, "COMPLETED"),
            ("CALL_STATUS", _at(d2, time(0, 0)), 0.9, "COMPLETED"),  # the next UTC day
            ("PURPOSE_QUESTION", _at(d2), 1.5, "COMPLETED"),
            ("PURPOSE_QUESTION", _at(d2), None, "TIMED_OUT"),  # not an observation
            ("DEVICE_POSTURE", _at(d2 + timedelta(days=1)), 0.3, "COMPLETED"),  # after today
        ],
    )
    _to(env, d2)
    result = _job(env)
    expected = [
        ("CALL_STATUS", d1, 2, 0.3),
        ("CALL_STATUS", d2, 1, 0.9),
        ("PURPOSE_QUESTION", d2, 1, 1.5),
    ]
    assert _rows(env) == expected
    assert result == {"day": d2.isoformat(), "rows": 3, "degraded": []}
    # The same day again (a retried job, or a second slot): the same rows.
    with env.owner.begin() as conn:
        conn.execute(text("DELETE FROM delphi.jobs"))
    _job(env)
    assert _rows(env) == expected


def test_the_job_follows_the_clock_and_drops_rows_of_deleted_runs(env: Env) -> None:  # noqa: F811
    """The owner's third answer on #356: "today" and each run's day come from the clock."""
    d1 = T0.date() + timedelta(days=1)
    d2 = d1 + timedelta(days=1)
    _runs(
        env,
        [("CALL_STATUS", _at(d1), 0.5, "COMPLETED"), ("CALL_STATUS", _at(d2), 0.7, "COMPLETED")],
    )
    _to(env, d1)
    _job(env)
    assert _rows(env) == [("CALL_STATUS", d1, 1, 0.5)]  # d2 hasn't happened yet
    _to(env, d2)  # a sim-day passes
    _job(env)
    assert _rows(env) == [("CALL_STATUS", d1, 1, 0.5), ("CALL_STATUS", d2, 1, 0.7)]
    with env.owner.begin() as conn:  # d1's run goes (as a demo reset deletes its session)
        conn.execute(
            text("DELETE FROM delphi.probe_runs WHERE completed_at < :t"), {"t": _at(d2, time())}
        )
    _to(env, d2 + timedelta(days=1))
    _job(env)
    assert _rows(env) == [("CALL_STATUS", d2, 1, 0.7)]


def test_coaching_raises_the_alert_within_seven_sim_days(
    env: Env,  # noqa: F811
    client: TestClient,
    kb: KnowledgeBase,
) -> None:
    """docs/25 M7: the coaching-adaptation switch (docs/14 §5.3) triggers PROBE_YIELD_DEGRADED
    within 7 sim-days. #121's fast ramp (shift 1.0 over 7 days; docs/12 §5 explains why the
    default ramp takes until day N + 15), played day by day: the job runs each sim-day, and the
    Overview, the gauge and the Learning page show the alert."""
    stream = _stream(kb, shift=1.0, ramp_days=7, days=N + 8)
    base = T0.date() + timedelta(days=1)
    first = stream[0].day
    _runs(
        env,
        [
            (o.source_key, _at(base + (o.day - first)), o.info_yield_bits, "COMPLETED")
            for o in stream
        ],
    )
    raised: int | None = None
    for day in range(N - 1, N + 8):
        _to(env, base + timedelta(days=day))
        _job(env)
        summary = client.get("/api/v1/metrics/summary").json()
        codes = {a["code"]: a for a in summary["alerts"]}
        assert ALERT not in summary["alerts_not_tracked"]
        gauge = REGISTRY.get_sample_value("delphi_probe_yield_degraded", {"source_key": PROBE})
        if ALERT in codes:
            assert gauge == 1 and PROBE in codes[ALERT]["message"] and codes[ALERT]["count"] == 1
            raised = day
            break
        assert gauge == 0
    assert raised is not None and N < raised <= N + 7
    body = client.get("/api/v1/learning/probe-yield").json()
    today = base + timedelta(days=raised)
    assert body["today"] == today.isoformat()
    window = CONFIG.recent_days + CONFIG.baseline_days
    assert body["first_day"] == (today - timedelta(days=window - 1)).isoformat()
    assert len(body["days"]) == window and {r["source_key"] for r in body["days"]} == {PROBE}
    assert [r["day"] for r in body["days"]] == sorted(r["day"] for r in body["days"])
    last = body["alerts"][-1]
    assert (last["alert"], last["source_key"], last["day"]) == (ALERT, PROBE, today.isoformat())
    assert last["recent_mean"] < CONFIG.ratio * last["baseline_mean"]
    assert last["recent_count"] >= CONFIG.min_recent_count


def test_the_endpoint_with_no_runs_is_empty(env: Env, client: TestClient) -> None:  # noqa: F811
    body = client.get("/api/v1/learning/probe-yield").json()
    assert body["today"] == T0.date().isoformat()
    assert body["days"] == [] and body["alerts"] == []
    summary = client.get("/api/v1/metrics/summary").json()
    assert summary["alerts"] == [] and ALERT not in summary["alerts_not_tracked"]
