"""``PROBE_YIELD_DAILY``, ``probe_yield_daily`` and ``GET /learning/probe-yield`` on a real
database (docs/12 §5, FR-LRN-05, #356).

The job runs as the worker would run it: the scheduler enqueues it on the platform clock and a
worker claims it. Its "today" and every run's day come from that clock, so advancing it is how
sim-days pass (the owner's third answer on #356).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import DBAPIError

from delphi.api.app import create_app
from delphi.api.security import Permission, Principal, current_principal
from delphi.kb.model import KnowledgeBase
from delphi.learning.dirichlet import LearningParams
from delphi.learning.drift import ALERT, DriftConfig
from delphi.learning.jobs import (
    publish_gauge,
    register_learning_jobs,
    restore_probe_yield_gauge,
)
from delphi.learning.probe_yield import (
    STATEMENT_TIMEOUT,
    WORK_MEM,
    probe_yield_daily,
    range_start,
    refresh,
    window_start,
)
from delphi.platform.db import current_revision, migration_head
from delphi.platform.jobs import JobQueue, JobRegistry, JobType, jobs
from delphi.platform.locks import PROBE_YIELD_LOCK_KEY
from delphi.platform.metrics import PROBE_YIELD_DEGRADED
from delphi.platform.scheduler import Scheduler
from delphi.platform.settings import Settings
from delphi.platform.wiring import Platform
from delphi.platform.worker import run_job

from ._db import MIGRATIONS_DIR, OWN_DATABASE, engine_as, upgrade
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
    with env.owner.connect() as conn:  # built CONCURRENTLY, and valid
        valid = conn.execute(
            text(
                "SELECT i.indisvalid FROM pg_index i"
                " WHERE i.indexrelid = 'delphi.probe_runs_completed_idx'::regclass"
            )
        ).scalar_one()
    assert valid is True


def test_a_failed_index_build_leaves_0030_retryable(create_database: Callable[[], str]) -> None:
    """#388 review: the concurrent build commits what precedes it, so 0030 builds the index before
    it creates the table. A failed build then leaves no table, and the retry goes through."""
    url = create_database()
    upgrade(url, "0029")
    engine = engine_as(url)
    try:
        with engine.begin() as conn:  # a relation of that name that isn't an index: DROP fails
            conn.execute(text("CREATE SEQUENCE delphi.probe_runs_completed_idx"))
        with pytest.raises(DBAPIError, match="is not an index"):
            upgrade(url, "0030")
        with engine.begin() as conn:
            assert current_revision(conn) == "0029"
            assert not inspect(conn).has_table("probe_yield_daily", schema="delphi")
            conn.execute(text("DROP SEQUENCE delphi.probe_runs_completed_idx"))
        upgrade(url, "0030")  # the Job's retry
        with engine.connect() as conn:
            assert current_revision(conn) == "0030"
    finally:
        engine.dispose()


def test_0030_replaces_an_invalid_index_left_by_a_failed_build(
    create_database: Callable[[], str],
) -> None:
    """#388 review: a concurrent build that fails leaves an INVALID index of its name behind.
    0030's retry drops it and builds the real one."""
    url = create_database()
    upgrade(url, "0029")
    engine = engine_as(url)
    try:
        with engine.begin() as conn:  # index names are per schema: any table of delphi will do
            conn.execute(
                text("CREATE TABLE delphi.scratch AS SELECT 1 AS x FROM generate_series(1, 2)")
            )
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            with pytest.raises(DBAPIError, match="could not create unique index"):
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX CONCURRENTLY probe_runs_completed_idx"
                        " ON delphi.scratch (x)"
                    )
                )
            invalid = conn.execute(
                text(
                    "SELECT NOT indisvalid FROM pg_index"
                    " WHERE indexrelid = 'delphi.probe_runs_completed_idx'::regclass"
                )
            ).scalar_one()
        assert invalid  # what a failed concurrent build leaves
        upgrade(url, "0030")
        with engine.connect() as conn:
            valid, definition = conn.execute(
                text(
                    "SELECT i.indisvalid, pg_get_indexdef(i.indexrelid) FROM pg_index i"
                    " WHERE i.indexrelid = 'delphi.probe_runs_completed_idx'::regclass"
                )
            ).one()
        assert valid
        assert definition.startswith("CREATE INDEX probe_runs_completed_idx ON delphi.probe_runs")
    finally:
        engine.dispose()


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
    assert ALERT not in {a["code"] for a in summary["alerts"]}
    assert ALERT not in summary["alerts_not_tracked"]


def test_a_first_run_rebuilds_the_baselines_the_endpoint_reads(env: Env) -> None:  # noqa: F811
    """#388 review: the endpoint reads back to ``range_start`` (70 days) so an earlier day's alert
    has its whole baseline, and the job rebuilds all of it, not only today's 35-day window."""
    today = T0.date() + timedelta(days=80)
    first = range_start(today, CONFIG)
    assert first == window_start(window_start(today, CONFIG) - timedelta(days=1), CONFIG)
    assert (today - first).days + 1 == 2 * (CONFIG.recent_days + CONFIG.baseline_days)
    _runs(
        env,
        [
            ("CALL_STATUS", _at(first - timedelta(days=1)), 0.1, "COMPLETED"),  # before the range
            ("CALL_STATUS", _at(first), 0.2, "COMPLETED"),  # the range's first day
            ("CALL_STATUS", _at(window_start(today, CONFIG) - timedelta(days=1)), 0.3, "COMPLETED"),
        ],
    )
    _to(env, today)
    _job(env)
    assert _rows(env) == [
        ("CALL_STATUS", first, 1, 0.2),
        ("CALL_STATUS", window_start(today, CONFIG) - timedelta(days=1), 1, 0.3),
    ]


def test_the_endpoint_reports_an_alert_day_with_no_runs(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    """#388 review: every calendar day of the window is evaluated. Today has no runs, but its 7
    days hold yesterday's 30 weak runs and its baseline the 30 strong ones of a week ago."""
    today = T0.date() + timedelta(days=60)
    strong, weak = today - timedelta(days=7), today - timedelta(days=1)
    _runs(
        env,
        [("CALL_STATUS", _at(strong), 1.0, "COMPLETED")] * CONFIG.min_baseline_count
        + [("CALL_STATUS", _at(weak), 0.1, "COMPLETED")] * CONFIG.min_recent_count,
    )
    _to(env, today)
    assert _job(env)["degraded"] == ["CALL_STATUS"]
    body = client.get("/api/v1/learning/probe-yield").json()
    assert [(a["source_key"], a["day"]) for a in body["alerts"]] == [
        ("CALL_STATUS", today.isoformat())
    ]
    summary = client.get("/api/v1/metrics/summary").json()
    assert ALERT in {a["code"] for a in summary["alerts"]}


def test_a_refresh_already_running_is_skipped(env: Env) -> None:  # noqa: F811
    """#388 review: one refresh at a time, tried, not waited for: a second one changes nothing."""
    _runs(env, [("CALL_STATUS", _at(T0.date() + timedelta(days=1)), 0.5, "COMPLETED")])
    _to(env, T0.date() + timedelta(days=1))
    with env.owner.connect() as other, other.begin():
        other.execute(select(func.pg_advisory_xact_lock(PROBE_YIELD_LOCK_KEY)))
        assert _job(env) == {"skipped": "another probe-yield refresh is running"}
    assert _rows(env) == []
    _to(env, T0.date() + timedelta(days=2))
    assert _job(env)["rows"] == 1  # the lock is free again


def test_the_gauge_is_set_while_the_refresh_holds_its_lock(
    env: Env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#388 review: two worker slots can refresh one after the other. The gauge is set before
    the lock is released, so an earlier refresh can't overwrite a later one's."""
    held: list[bool] = []

    class Spy:
        def collect(self) -> list[Any]:  # publish_gauge's first step
            with env.owner.connect() as conn:
                held.append(
                    conn.execute(
                        text(
                            f"SELECT count(*) > 0 FROM pg_locks WHERE {OWN_DATABASE}"
                            " AND locktype = 'advisory'"
                            " AND granted AND classid = 0 AND objid = :k"
                        ),
                        {"k": PROBE_YIELD_LOCK_KEY},
                    ).scalar_one()
                )
            return []

        def labels(self, **_: str) -> Spy:
            return self

        def set(self, _: float) -> None:
            pass

    monkeypatch.setattr("delphi.learning.jobs.PROBE_YIELD_DEGRADED", Spy())
    _to(env, T0.date() + timedelta(days=1))
    _job(env)
    assert held == [True]


def test_the_refresh_bounds_its_statements(env: Env) -> None:  # noqa: F811
    """#388 review: after the lock, the refresh's statements have a timeout and a work_mem."""
    with env.sessions.begin() as session:
        assert refresh(session, T0.date(), CONFIG) == []
        timeout = session.execute(text("SHOW statement_timeout")).scalar_one()
        work_mem = session.execute(text("SHOW work_mem")).scalar_one()
    assert (timeout, work_mem) == (STATEMENT_TIMEOUT, WORK_MEM)


def _gauge(source: str) -> float | None:
    return REGISTRY.get_sample_value("delphi_probe_yield_degraded", {"source_key": source})


def test_the_gauge_is_set_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    """#406: each source's series is set where it stands and only a source that is gone is
    removed. Clearing first would leave a scrape a moment with no series at all."""
    publish_gauge({"CALL_STATUS": 0, "GONE_SOURCE": 1})

    def no_clear() -> None:
        raise AssertionError("the gauge was cleared")

    monkeypatch.setattr(PROBE_YIELD_DEGRADED, "clear", no_clear)
    publish_gauge({"CALL_STATUS": 1})
    assert (_gauge("CALL_STATUS"), _gauge("GONE_SOURCE")) == (1.0, None)


def test_rows_older_than_the_range_are_deleted(env: Env) -> None:  # noqa: F811
    """#406: nothing reads a day before the range, so the job deletes it, and the table stays at
    most one row per source and day of the range."""
    d1 = T0.date() + timedelta(days=1)
    _runs(env, [("CALL_STATUS", _at(d1), 0.5, "COMPLETED")])
    _to(env, d1)
    _job(env)
    assert _rows(env) == [("CALL_STATUS", d1, 1, 0.5)]
    later = d1 + timedelta(days=2 * (CONFIG.recent_days + CONFIG.baseline_days))
    assert range_start(later, CONFIG) > d1
    _to(env, later)
    _job(env)
    assert _rows(env) == []


def test_a_backlog_gives_one_row_per_source_and_day(env: Env) -> None:  # noqa: F811
    """#406: a day with a large backlog of runs is one row, aggregated in SQL."""
    d1 = T0.date() + timedelta(days=1)
    _runs(env, [("CALL_STATUS", _at(d1), 0.25, "COMPLETED")] * 2_000)
    _to(env, d1)
    assert _job(env)["rows"] == 1
    assert _rows(env) == [("CALL_STATUS", d1, 2_000, 0.25)]


def test_the_summary_alert_lags_runs_completed_after_the_refresh(
    env: Env,  # noqa: F811
    client: TestClient,
) -> None:
    """#406, docs/12 §5: the Overview reads the stored rows, so weak runs that complete after the
    day's refresh raise the alert at the next one."""
    today = T0.date() + timedelta(days=40)
    _runs(env, [("CALL_STATUS", _at(today - timedelta(days=10)), 1.0, "COMPLETED")] * 30)
    _to(env, today)
    assert _job(env)["degraded"] == []
    _runs(env, [("CALL_STATUS", _at(today), 0.1, "COMPLETED")] * CONFIG.min_recent_count)

    def summary_alerts() -> set[str]:
        return {a["code"] for a in client.get("/api/v1/metrics/summary").json()["alerts"]}

    assert ALERT not in summary_alerts()
    _to(env, today + timedelta(days=1))
    assert _job(env)["degraded"] == ["CALL_STATUS"]
    assert ALERT in summary_alerts()


def test_a_starting_worker_restores_the_gauge_from_the_rows(env: Env) -> None:  # noqa: F811
    """#406: the gauge is process-local. A worker that starts after the day's refresh sets it
    from the stored rows, under the refresh's lock, and leaves it to a refresh holding the lock."""
    today = T0.date() + timedelta(days=40)
    _runs(
        env,
        [("CALL_STATUS", _at(today - timedelta(days=7)), 1.0, "COMPLETED")] * 30
        + [("CALL_STATUS", _at(today - timedelta(days=1)), 0.1, "COMPLETED")] * 30,
    )
    _to(env, today)
    _job(env)
    PROBE_YIELD_DEGRADED.clear()  # a new worker process
    with env.owner.connect() as other, other.begin():
        other.execute(select(func.pg_advisory_xact_lock(PROBE_YIELD_LOCK_KEY)))
        assert restore_probe_yield_gauge(env.sessions, env.clock, CONFIG) is False
    assert _gauge("CALL_STATUS") is None
    assert restore_probe_yield_gauge(env.sessions, env.clock, CONFIG) is True
    assert _gauge("CALL_STATUS") == 1.0
