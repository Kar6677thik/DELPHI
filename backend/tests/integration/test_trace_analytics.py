"""Investigator trace analytics (docs/09 §5, docs/12 §6, FR-NAV-08, #122): a worked example of
two cases with every figure computed by hand, the window, and `GET /learning/trace-analytics`
with its 60 s cache."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from delphi.api.routers import learning
from delphi.api.security import Principal
from delphi.engine import entropy_bits
from delphi.kb.store import get_version
from delphi.navigator.api import CaseRecord, get_case, trace_analytics
from delphi.navigator.tables import evidence_records
from delphi.navigator.trace_analytics import WORK_MEM

from .test_cases import (  # noqa: F401 - pytest fixtures
    BROWSER,
    T0,
    _dispose,
    _held_case,
    env,
    writer,
)
from .test_guardian_store import Env

OUTREACH = "CUSTOMER_OUTREACH_CALL"  # needs a recorded outcome, so the example doesn't ask for it


def _eligible(client: TestClient, case: CaseRecord) -> list[str]:
    shown = client.get(f"/api/v1/cases/{case.id}").json()["next_best_evidence"]
    return [r["source_key"] for r in shown if r["eligible"]]


def _ask(client: TestClient, case: CaseRecord, *, top: bool) -> tuple[str, int]:
    """Request the console's first eligible source (or a lower one); return it and its rank."""
    ranked = _eligible(client, case)
    choices = [k for k in ranked if k != OUTREACH]
    source = choices[0] if top else choices[1]
    response = client.post(
        f"/api/v1/cases/{case.id}/evidence-requests",
        json={"source_key": source},
        headers={"Idempotency-Key": str(uuid4()), **BROWSER},
    )
    assert response.status_code == 200, response.text
    return source, ranked.index(source) + 1


def _view(client: TestClient, case: CaseRecord, e: Env) -> None:
    response = client.post(
        f"/api/v1/cases/{case.id}/trace-events",
        json={"events": [{"type": "CASE_VIEWED", "at": e.clock.now().isoformat()}]},
        headers=BROWSER,
    )
    assert response.status_code == 200, response.text


def _close(client: TestClient, case: CaseRecord, e: Env) -> None:
    current = get_case(e.sessions(), case.id)
    assert current is not None
    decision = client.get(f"/api/v1/cases/{case.id}").json()["recommended_decision"]
    body = {
        "decision": decision,
        "typology": "APP_DIGITAL_ARREST" if decision == "CONFIRM_FRAUD" else None,
        "confidence": 3,
    }
    response = _dispose(client, current, body)
    assert response.status_code == 200, response.text


def _expected_uncertainty(e: Env) -> tuple[int, float, float]:
    """Σ entropy reduction and Σ expected minutes over the requested records, by hand."""
    with e.sessions() as s:
        kb = get_version(s, e.kb_version_id)
        assert kb is not None
        rows = s.execute(
            select(
                evidence_records.c.source_key,
                evidence_records.c.posterior_before,
                evidence_records.c.posterior_after,
            ).where(evidence_records.c.requested_by.is_not(None))
        ).all()

    def h(p: dict[str, float]) -> float:
        return entropy_bits(np.array(list(p.values()), dtype=np.float64))

    bits = sum(h(before) - h(after) for _, before, after in rows)
    minutes = sum(kb.kb.sources[key].expected_minutes or 0.0 for key, _, _ in rows)
    return len(rows), bits, minutes


def _story(e: Env, client: TestClient) -> dict[str, Any]:
    """Two cases opened at T0 (the engine's CASE_OPENED has no user):

    - A: at 0 a lower-ranked source, at 2 min the top one, at 13 min the top one again (its
      third request), a view and the disposition. The 11 minutes between 2 and 13 are a stall.
    - B: untouched for 13 minutes (queue time, not a stall), then the top source at 13 min and
      at 16 min, and the disposition: 3 minutes apart, no stall.
    """
    a, b = _held_case(e, "HOLD_FOR_REVIEW"), _held_case(e, "HOLD_FOR_REVIEW")
    asked: list[tuple[UUID, str, int]] = []

    def ask(case: CaseRecord, *, top: bool) -> None:
        source, rank = _ask(client, case, top=top)
        asked.append((case.id, source, rank))

    ask(a, top=False)
    e.clock.advance(timedelta(minutes=2))
    ask(a, top=True)
    e.clock.advance(timedelta(minutes=11))
    ask(a, top=True)
    _view(client, a, e)
    _close(client, a, e)
    ask(b, top=True)
    e.clock.advance(timedelta(minutes=3))
    ask(b, top=True)
    _close(client, b, e)
    return {"a": a, "b": b, "asked": asked}


def test_the_four_figures_on_a_worked_example(
    env: Env,  # noqa: F811 - the imported fixture
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    story = _story(env, client)
    a, b, asked = story["a"], story["b"], story["asked"]
    ranks = [rank for _, _, rank in asked]
    assert 0 < ranks.count(1) < len(ranks)  # the example has both kinds of request
    now = env.clock.now()

    with env.sessions() as s:
        result = trace_analytics(
            s,
            since=T0 - timedelta(days=1),
            until=now + timedelta(seconds=1),
            stall_minutes=10.0,
            heatmap_positions=8,
            stall_list_limit=10,
        )

    # Agreement: the share of requests for the console's first source.
    assert result.agreement.requests == 5
    assert result.agreement.top_ranked == ranks.count(1)
    assert result.agreement.rate == ranks.count(1) / 5

    # The order heatmap: each source at its place in its case.
    expected: dict[tuple[str, int], int] = {}
    for case_id in (a.id, b.id):
        mine = [source for cid, source, _ in asked if cid == case_id]
        for position, source in enumerate(mine, start=1):
            expected[(source, position)] = expected.get((source, position), 0) + 1
    assert {(c.source_key, c.position): c.requests for c in result.order_heatmap} == expected

    # Stalls: A waited 11 minutes between two of its requests; B's 13 minutes in the queue
    # before anyone touched it don't count.
    assert (result.stalls.cases, result.stalls.stalled, result.stalls.share) == (2, 1, 0.5)
    assert [(s.case_id, s.longest_gap_minutes) for s in result.stalls.longest] == [(a.id, 11.0)]

    # Time to disposition: A after 13 minutes, B after 16: the median is 14.5.
    assert [(d.case_type, d.disposed, d.median_minutes) for d in result.time_to_disposition] == [
        ("PAYMENT_HOLD", 2, 14.5)
    ]

    # Uncertainty reduced per investigator minute.
    records, bits, minutes = _expected_uncertainty(env)
    u = result.uncertainty
    assert u.records == records == 5
    assert abs(u.entropy_reduced_bits - bits) < 1e-9
    assert u.evidence_minutes == minutes > 0
    assert u.bits_per_minute is not None and abs(u.bits_per_minute - bits / minutes) < 1e-12


def test_the_window_counts_only_its_events_but_positions_count_the_whole_case(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    story = _story(env, client)
    b, asked = story["b"], story["asked"]
    with env.sessions() as s:
        late = trace_analytics(  # only B's second request and its disposition, at 16 minutes
            s,
            since=T0 + timedelta(minutes=15),
            until=env.clock.now() + timedelta(seconds=1),
            stall_minutes=10.0,
            heatmap_positions=8,
            stall_list_limit=10,
        )
        pooled = trace_analytics(  # A's third request pools into position 2
            s,
            since=T0,
            until=env.clock.now() + timedelta(seconds=1),
            stall_minutes=10.0,
            heatmap_positions=2,
            stall_list_limit=0,
        )
    b_second = [source for cid, source, _ in asked if cid == b.id][1]
    assert late.agreement.requests == 1
    assert [(c.source_key, c.position, c.requests) for c in late.order_heatmap] == [
        (b_second, 2, 1)  # B's second request, though its first is before the window
    ]
    assert (late.stalls.cases, late.stalls.stalled) == (1, 0)
    assert late.uncertainty.records == 1
    assert max(c.position for c in pooled.order_heatmap) == 2
    assert sum(c.requests for c in pooled.order_heatmap if c.position == 2) == 3
    assert pooled.stalls.stalled == 1 and pooled.stalls.longest == []


def test_reads_after_a_disposition_are_not_stalls(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """The owner's review of #344: A is disposed at 13 minutes, and the next day someone reads its
    DD pack and the console sends a view. Neither is work on the case: A's longest gap stays
    11 minutes, and a window that holds only those reads has no case in it."""
    client, _ = writer
    a = _story(env, client)["a"]
    env.clock.advance(timedelta(hours=23))
    response = client.get(f"/api/v1/cases/{a.id}/dd-pack")
    assert response.status_code == 200, response.text
    _view(client, a, env)
    until = env.clock.now() + timedelta(seconds=1)
    with env.sessions() as s:
        whole = trace_analytics(
            s,
            since=T0,
            until=until,
            stall_minutes=10.0,
            heatmap_positions=8,
            stall_list_limit=10,
        )
        reads_only = trace_analytics(
            s,
            since=env.clock.now() - timedelta(hours=1),
            until=until,
            stall_minutes=10.0,
            heatmap_positions=8,
            stall_list_limit=10,
        )
    assert (whole.stalls.cases, whole.stalls.stalled, whole.stalls.share) == (2, 1, 0.5)
    assert [(x.case_id, x.longest_gap_minutes) for x in whole.stalls.longest] == [(a.id, 11.0)]
    assert (reads_only.stalls.cases, reads_only.stalls.stalled) == (0, 0)
    assert reads_only.stalls.share is None


def test_an_empty_window_has_no_rates(env: Env) -> None:  # noqa: F811
    with env.sessions() as s:
        result = trace_analytics(
            s,
            since=T0,
            until=T0 + timedelta(days=1),
            stall_minutes=10.0,
            heatmap_positions=8,
            stall_list_limit=10,
        )
    assert result.agreement.rate is None
    assert result.order_heatmap == []
    assert (result.stalls.cases, result.stalls.share) == (0, None)
    assert result.time_to_disposition == []
    assert result.uncertainty.records == 0 and result.uncertainty.bits_per_minute is None


def test_a_refresh_is_bounded_by_the_timeout_and_work_mem(env: Env) -> None:  # noqa: F811
    with env.sessions() as s:
        trace_analytics(
            s,
            since=T0,
            until=T0 + timedelta(days=1),
            stall_minutes=10.0,
            heatmap_positions=8,
            stall_list_limit=10,
            statement_timeout_ms=1234,
        )
        # SET LOCAL: for the rest of this transaction only.
        assert s.execute(text("SHOW statement_timeout")).scalar_one() == "1234ms"
        assert s.execute(text("SHOW work_mem")).scalar_one() == WORK_MEM


def test_the_api_serves_the_analytics_and_caches_them_for_60_s(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    story = _story(env, client)
    env.clock.advance(timedelta(seconds=1))  # the window is [now - days, now), like /metrics
    first = client.get("/api/v1/learning/trace-analytics")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["window_days"] == 30
    assert body["agreement"]["requests"] == 5
    assert body["stalls"]["stalled"] == 1 and body["stalls"]["stall_minutes"] == 10.0
    assert body["stalls"]["longest"] == [
        {"case_id": str(story["a"].id), "longest_gap_minutes": 11.0}
    ]
    assert body["heatmap_positions"] == 8
    assert body["time_to_disposition"] == [
        {"case_type": "PAYMENT_HOLD", "disposed": 2, "median_minutes": 14.5}
    ]
    assert body["uncertainty"]["records"] == 5

    # A new request within 60 s is served from the cache; after 60 s it is recomputed.
    third = _held_case(env, "HOLD_FOR_REVIEW")
    _ask(client, third, top=True)
    assert client.get("/api/v1/learning/trace-analytics").json() == body
    env.clock.advance(timedelta(seconds=61))
    fresh = client.get("/api/v1/learning/trace-analytics").json()
    assert fresh["agreement"]["requests"] == 6
    assert fresh["as_of"] != body["as_of"]

    assert client.get("/api/v1/learning/trace-analytics?days=0").status_code == 422
    assert client.get("/api/v1/learning/trace-analytics?days=366").status_code == 422


class _WatchedLock:
    """A lock that notes the threads that tried to take it (each request's event loop), so the
    test can let go once every request waits."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen = threading.Condition()
        self.tried: set[int] = set()
        self.from_a_worker = False

    def hold(self) -> None:
        self._lock.acquire()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # a worker thread: waiting here would hold one
            self.from_a_worker = True
        with self._seen:
            self.tried.add(threading.get_ident())
            self._seen.notify_all()
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()

    def wait_for_waiters(self, n: int) -> bool:
        with self._seen:
            return self._seen.wait_for(lambda: len(self.tried) >= n, timeout=10)


def test_a_refresh_reads_one_snapshot(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CodeRabbit's review: every query of a refresh sees one snapshot, so the stall count and
    the stall list can't disagree. The transaction is read-only REPEATABLE READ."""
    client, _ = writer
    seen: list[tuple[str, str]] = []
    real = learning.trace_analytics

    def watched(session: Any, **kwargs: Any) -> Any:
        isolation = session.execute(text("SHOW transaction_isolation")).scalar_one()
        read_only = session.execute(text("SHOW transaction_read_only")).scalar_one()
        seen.append((isolation, read_only))
        return real(session, **kwargs)

    monkeypatch.setattr(learning, "trace_analytics", watched)
    assert client.get("/api/v1/learning/trace-analytics").status_code == 200
    assert seen == [("repeatable read", "on")]


def test_one_refresh_at_a_time_and_a_bounded_wait(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = writer
    app = cast(FastAPI, client.app)
    url = "/api/v1/learning/trace-analytics"
    assert client.get(url).status_code == 200  # the 30-day view, cached
    env.clock.advance(timedelta(seconds=61))  # and now expired
    computed: list[int] = []
    real = learning.trace_analytics

    def counted(*args: Any, **kwargs: Any) -> Any:
        computed.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(learning, "trace_analytics", counted)
    lock = _WatchedLock()
    app.state.trace_analytics.refreshing = lock
    platform = app.state.platform

    def wait_at_most(seconds: float) -> None:
        settings = platform.settings.model_copy(update={"trace_analytics_wait_s": seconds})
        app.state.platform = replace(platform, settings=settings)

    # Another refresh is running: a request that waits too long for it is told to come back.
    lock.hold()
    wait_at_most(0.05)
    busy = client.get(url)
    assert busy.status_code == 429
    assert busy.json()["code"] == "RATE_LIMITED"
    assert busy.headers["Retry-After"] == "1"
    assert computed == []

    # Two requests wait for it, outside the worker threads; when it ends, one computes and the
    # other takes its view.
    wait_at_most(10.0)
    lock.tried.clear()
    with ThreadPoolExecutor(max_workers=2) as pool:
        waiting = [pool.submit(client.get, url) for _ in range(2)]
        assert lock.wait_for_waiters(2)
        lock.release()
        responses = [w.result() for w in waiting]
    assert [r.status_code for r in responses] == [200, 200]
    assert responses[0].json() == responses[1].json()
    assert computed == [1]
    assert not lock.from_a_worker  # every request waited in its event loop


def test_a_waiting_request_takes_the_view_another_refresh_cached(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """#358: while another refresh holds the lock, a waiting request takes the view for its
    window as soon as one is cached, instead of waiting for the lock and then a 429."""
    client, _ = writer
    app = cast(FastAPI, client.app)
    url = "/api/v1/learning/trace-analytics"
    view = client.get(url).json()
    state = app.state.trace_analytics
    cached = state.cache[30]
    env.clock.advance(timedelta(seconds=61))  # the view expires
    lock = _WatchedLock()
    state.refreshing = lock
    lock.hold()  # another refresh runs, and keeps the lock past this request's wait
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(client.get, url)
        assert lock.wait_for_waiters(1)
        # That refresh caches its view; it has not released the lock yet.
        state.cache[30] = replace(cached, expires_at=env.clock.now() + timedelta(seconds=60))
        reply = waiting.result(timeout=30)
    lock.release()
    assert reply.status_code == 200, reply.text
    assert reply.json() == view


def test_a_failed_refresh_serves_the_last_view_and_backs_off(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#358: a refresh that fails serves the window's last view, with its own ``as_of``, and
    the next attempt waits another 60 s. With no view yet, the request fails."""
    client, _ = writer
    url = "/api/v1/learning/trace-analytics"
    view = client.get(url).json()
    attempts: list[int] = []

    def failing(*_: Any, **__: Any) -> Any:
        attempts.append(1)
        raise RuntimeError("the database is away")

    monkeypatch.setattr(learning, "trace_analytics", failing)
    env.clock.advance(timedelta(seconds=61))
    stale = client.get(url)
    assert stale.status_code == 200, stale.text
    assert stale.json() == view  # its own as_of says how old it is
    env.clock.advance(timedelta(seconds=30))
    assert client.get(url).json() == view
    assert attempts == [1]  # backed off: no second attempt within the 60 s
    env.clock.advance(timedelta(seconds=31))
    assert client.get(url).json() == view
    assert attempts == [1, 1]
    assert client.get(f"{url}?days=7").status_code == 500  # no view to fall back on


def test_the_backoff_counts_from_the_failure(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#358 (#440 review): a refresh that takes 45 s to fail still pauses the next attempt a
    full 60 s from the failure, not 15 s from when it started. The view keeps its as_of."""
    client, _ = writer
    url = "/api/v1/learning/trace-analytics"
    view = client.get(url).json()
    attempts: list[int] = []

    def slow_failure(*_: Any, **__: Any) -> Any:
        attempts.append(1)
        env.clock.advance(timedelta(seconds=45))
        raise RuntimeError("the database is away")

    monkeypatch.setattr(learning, "trace_analytics", slow_failure)
    env.clock.advance(timedelta(seconds=61))
    assert client.get(url).json() == view  # its own as_of, from before the failure
    env.clock.advance(timedelta(seconds=30))  # 75 s after the refresh began, 30 s after it failed
    assert client.get(url).json() == view
    assert attempts == [1]
    env.clock.advance(timedelta(seconds=31))
    client.get(url)
    assert attempts == [1, 1]


def test_a_figure_that_is_not_finite_is_null() -> None:
    """#358: a pinned source with ``expected_minutes`` near zero gives inf bits per minute,
    which JSON can't carry: the endpoint would answer 500."""
    assert learning._round(float("inf")) is None
    assert learning._round(float("nan")) is None
    assert learning._round(1.23456789) == round(1.23456789, learning.DECIMALS)
