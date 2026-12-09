"""``RUN_BACKTEST`` on a real database (docs/11 §4, FR-SCT-04, #118): a draft is replayed over the
recent sessions under ACTIVE and ACTIVE + the draft, and its report is attached to the draft,
which becomes BACKTESTED; a report for a revision edited since is never written."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import DBAPIError

from delphi.api.routers import scout as scout_router
from delphi.engine import compile_profile
from delphi.guardian.tables import guardian_sessions
from delphi.kb.model import KnowledgeBase
from delphi.kb.store import KbStatus, active_version, insert_version
from delphi.navigator.api import open_case
from delphi.platform.jobs import JobContext
from delphi.platform.labels import LabelRow, replace_label
from delphi.platform.locks import BACKTEST_LOCK_KEY
from delphi.scout import backtest as bt
from delphi.scout import queue as bt_queue
from delphi.scout.api import typology_drafts
from delphi.scout.backtest import (
    LIMITATION,
    BacktestBusyError,
    Item,
    Replayed,
    RunBacktestJob,
    replay,
)

from .test_cases import BROWSER, Env, _investigator, env, writer  # noqa: F401 - fixtures
from .test_scout_drafts import DRAFTS, VALID, _patch, candidate, fde  # noqa: F401 - fixtures

# p_model as a live session stores it (the payment classes with the payer's mule score,
# `with_payer_mule`), evenly, with a high anomaly percentile: the answers decide what leads.
P_MODEL = {
    "GENUINE": 0.2,
    "ATO": 0.2,
    "APP_DIGITAL_ARREST": 0.2,
    "APP_INVESTMENT": 0.2,
    "MULE": 0.2,
}
Q = 0.99


def _store_priors(e: Env) -> list[UUID]:
    with e.owner.begin() as conn:
        conn.execute(update(guardian_sessions).values(p_model=P_MODEL, anomaly_percentile=Q))
        return list(conn.execute(select(guardian_sessions.c.payment_id)).scalars())


def _label(
    e: Env, payment: UUID, hypothesis: str, source: str = "CUSTOMER_COMPLAINT", days: int = 0
) -> None:
    with e.owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO delphi.labels (id, subject_type, subject_id, hypothesis_key,"
                " label_source, known_at) VALUES (gen_random_uuid(), 'PAYMENT', :s, :h,"
                " :src, :at)"
            ),
            {"s": payment, "h": hypothesis, "src": source, "at": e.clock.now() + timedelta(days)},
        )


def _ctx(params: dict[str, Any]) -> Any:
    ctx: Any = JobContext.__new__(JobContext)
    ctx.job = type("J", (), {"id": UUID(int=1), "params": params})()
    return ctx


def _job_record(status: str, result: dict[str, Any]) -> Any:
    return type("JobRecord", (), {"status": status, "result": result})()


def _session_of(e: Env, payment_id: UUID) -> UUID:
    with e.owner.connect() as conn:
        return UUID(
            str(
                conn.execute(
                    select(guardian_sessions.c.id).where(
                        guardian_sessions.c.payment_id == payment_id
                    )
                ).scalar_one()
            )
        )


def _row(e: Env) -> Any:
    with e.owner.connect() as conn:
        return conn.execute(select(typology_drafts)).one()


def test_a_backtest_reports_and_marks_the_draft_backtested(
    env: Env,  # noqa: F811
    fde: TestClient,  # noqa: F811
    candidate: UUID,  # noqa: F811
) -> None:
    payments = _store_priors(env)
    _label(env, payments[0], "APP_COLLECT_REFUND")  # a fraud label on an attributed item
    # A CANDIDATE is not backtested: it is saved as a DRAFT first.
    url = f"{DRAFTS}/{candidate}/backtest"
    refused = fde.post(url, headers={**BROWSER, "Idempotency-Key": str(uuid4())})
    assert refused.status_code == 409
    assert _patch(fde, candidate, VALID, '"1"').status_code == 200
    queued = fde.post(url, headers={**BROWSER, "Idempotency-Key": str(uuid4())})
    assert queued.status_code == 202 and queued.json()["created"] is True
    again = fde.post(url, headers={**BROWSER, "Idempotency-Key": str(uuid4())})
    assert again.json() == {**queued.json(), "created": False}  # one job per revision
    with env.owner.connect() as conn:
        row = conn.execute(
            text("SELECT params, max_attempts FROM delphi.jobs WHERE type = 'RUN_BACKTEST'")
        ).one()
    params, max_attempts = row
    assert params == {"draft_id": str(candidate), "revision": 2}
    # A busy lock is a failed attempt, so it gets more than the platform's 3 (#300 review).
    assert max_attempts == 6  # DELPHI_SCOUT_BACKTEST_MAX_ATTEMPTS

    result = RunBacktestJob(env.sessions, env.clock, max_items=500)(_ctx(params))
    assert result == {
        "draft_id": str(candidate),
        "revision": 2,
        "kb_version_id": env.kb_version_id,
        "written": True,
    }
    row = _row(env)
    assert row.status == "BACKTESTED" and row.backtested_revision == 2 and row.version == 3
    report = row.backtest_report
    assert report["sessions"] == 6 and report["skipped"] == 0
    assert report["new_hypothesis"] == "APP_COLLECT_REFUND"
    assert report["revision"] == 2 and report["limitations"] == [LIMITATION]
    # Under ACTIVE the six queue items lead with UNEXPLAINED; the draft explains all six. The
    # decision stays a protective hold either way.
    assert report["unexplained_rate"]["before"] == 1.0
    assert report["unexplained_rate"]["after"] == 0.0
    assert report["attributed"] == 6
    assert report["attributed_labelled"] == 1 and report["attributed_labelled_precision"] == 1.0
    assert report["decision_changes"] == {"PROTECTIVE_HOLD→PROTECTIVE_HOLD": 6}
    assert report["genuine_disturbed"] == 0
    view = fde.get(f"{DRAFTS}/{candidate}").json()
    assert view["status"] == "BACKTESTED" and view["backtest_report"]["attributed"] == 6
    # #300 review: a second attempt of the same revision (a retried older job) does not replay.
    again_run = RunBacktestJob(env.sessions, env.clock, max_items=500)(_ctx(params))
    assert again_run == {
        "draft_id": str(candidate),
        "revision": 2,
        "kb_version_id": env.kb_version_id,
        "written": False,
        "already_backtested": True,
    }
    assert _row(env).version == 3  # nothing written again
    # Not a "skipped" result, so asking again reuses a job instead of queuing more attempts.
    assert not scout_router._rerunnable(_job_record("SUCCEEDED", again_run))


def _newer_active(e: Env) -> int:
    """Another version becomes ACTIVE (a promotion elsewhere): the old one is RETIRED."""
    with e.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        newer = insert_version(
            s, e.clock, active.kb, status=KbStatus.RETIRED, change_summary="newer"
        )
    with e.owner.begin() as conn:
        conn.execute(
            text("UPDATE delphi.kb_versions SET status = 'RETIRED' WHERE id = :a"),
            {"a": active.id},
        )
        conn.execute(
            text("UPDATE delphi.kb_versions SET status = 'ACTIVE' WHERE id = :n"), {"n": newer}
        )
    return newer


def test_a_backtest_against_an_older_active_runs_again(
    env: Env,  # noqa: F811
    fde: TestClient,  # noqa: F811
    candidate: UUID,  # noqa: F811
) -> None:
    """#119: once ACTIVE moves past the version a report ran against, the report is stale.
    Asking again queues a new attempt of the same revision, and the job replays it."""
    _store_priors(env)
    assert _patch(fde, candidate, VALID, '"1"').status_code == 200
    url = f"{DRAFTS}/{candidate}/backtest"
    first = fde.post(url, headers={**BROWSER, "Idempotency-Key": str(uuid4())}).json()
    params = {"draft_id": str(candidate), "revision": 2}
    ran = RunBacktestJob(env.sessions, env.clock, max_items=500)(_ctx(params))
    assert ran["written"]
    _set_job(env, first["job_id"], "SUCCEEDED", ran)
    older = _row(env).backtest_report["kb_version_id"]

    newer = _newer_active(env)
    again = fde.post(url, headers={**BROWSER, "Idempotency-Key": str(uuid4())}).json()
    assert again["created"] is True and again["job_id"] != first["job_id"]
    result = RunBacktestJob(env.sessions, env.clock, max_items=500)(_ctx(params))
    assert result == {**params, "kb_version_id": newer, "written": True}  # replayed again
    assert (older, _row(env).backtest_report["kb_version_id"]) == (env.kb_version_id, newer)
    # Fresh again: asking once more reuses the job instead of queuing another.
    _set_job(env, again["job_id"], "SUCCEEDED", result)
    reused = fde.post(url, headers={**BROWSER, "Idempotency-Key": str(uuid4())}).json()
    assert reused["created"] is False and reused["job_id"] == again["job_id"]


def _activate(e: Env, version_id: int) -> None:
    """A rollback: ``version_id`` is ACTIVE again and the one that was ACTIVE is RETIRED."""
    with e.owner.begin() as conn:
        conn.execute(
            text("UPDATE delphi.kb_versions SET status = 'RETIRED' WHERE status = 'ACTIVE'")
        )
        conn.execute(
            text("UPDATE delphi.kb_versions SET status = 'ACTIVE' WHERE id = :v"), {"v": version_id}
        )


def test_a_rollback_to_an_earlier_attempts_version_runs_the_backtest_again(
    env: Env,  # noqa: F811
    fde: TestClient,  # noqa: F811
    candidate: UUID,  # noqa: F811
) -> None:
    """#422 review: attempt 1 ran against A, ACTIVE moved to B and attempt 2 wrote the report
    against B, then a rollback restored A. Attempt 1's own result names A, but the report is
    stale, so asking again queues attempt 3, which replays against A; then it is reused."""
    _store_priors(env)
    assert _patch(fde, candidate, VALID, '"1"').status_code == 200
    url = f"{DRAFTS}/{candidate}/backtest"
    params = {"draft_id": str(candidate), "revision": 2}

    def ask() -> dict[str, Any]:
        return fde.post(url, headers={**BROWSER, "Idempotency-Key": str(uuid4())}).json()

    def run(job: dict[str, Any]) -> dict[str, Any]:
        result = RunBacktestJob(env.sessions, env.clock, max_items=500)(_ctx(params))
        _set_job(env, job["job_id"], "SUCCEEDED", result)
        return result

    a = env.kb_version_id
    first = ask()
    assert run(first)["kb_version_id"] == a
    b = _newer_active(env)
    second = ask()
    assert second["created"] is True and run(second)["kb_version_id"] == b
    _activate(env, a)

    third = ask()
    assert third["created"] is True
    assert third["job_id"] not in {first["job_id"], second["job_id"]}
    assert run(third) == {**params, "kb_version_id": a, "written": True}
    assert _row(env).backtest_report["kb_version_id"] == a
    reused = ask()  # fresh again: the latest attempt, 3, is reused (not 1, an old success)
    assert reused["created"] is False and reused["job_id"] == third["job_id"]


def test_a_report_for_an_edited_revision_is_not_written(
    env: Env,  # noqa: F811
    fde: TestClient,  # noqa: F811
    candidate: UUID,  # noqa: F811
) -> None:
    _store_priors(env)
    assert _patch(fde, candidate, VALID, '"1"').status_code == 200
    assert _patch(fde, candidate, {"description": "edited"}, '"2"').status_code == 200  # rev 3
    result = RunBacktestJob(env.sessions, env.clock, max_items=500)(
        _ctx({"draft_id": str(candidate), "revision": 2})
    )
    assert result == {"skipped": "the draft is at revision 3 now"}
    row = _row(env)
    assert row.status == "DRAFT" and row.backtest_report is None


def test_the_replay_rebuilds_the_prior_and_applies_the_observations(env: Env) -> None:  # noqa: F811
    from delphi.engine import compile_profile

    with env.sessions() as s:
        version = active_version(s)
        assert version is not None
    profile = compile_profile(version.kb, "GUARDIAN_PAYMENT")
    alone = replay(profile, P_MODEL, Q, [], amount_paise=100_000, vulnerable=False)
    assert alone.argmax == "UNEXPLAINED"
    skipped = replay(
        profile, P_MODEL, Q, [("NO_SUCH_SOURCE", "X")], amount_paise=100_000, vulnerable=False
    )
    assert skipped == alone  # an observation the profile does not know is skipped


def test_a_payment_case_replays_its_sessions_probes_under_the_guardian_profile(
    env: Env,  # noqa: F811
) -> None:
    """#300 review: a payment case opens with its session's posterior, so its replay applies the
    session's probe outcomes under the Guardian profile (CASE_PAYMENT_HOLD has only evidence
    sources) before its own evidence. Here the case has an informative probe and no evidence."""
    payment = env.payment()
    session_id = env.new_session(payment)
    with env.owner.begin() as conn:  # the device was known: a strong GENUINE signal
        conn.execute(
            text(
                "INSERT INTO delphi.probe_runs (id, session_id, seq, probe_key, mode, status,"
                " outcome, started_at, completed_at) VALUES (gen_random_uuid(), :s, 1,"
                " 'DEVICE_POSTURE', 'PASSIVE', 'COMPLETED', 'KNOWN_DEVICE', :at, :at)"
            ),
            {"s": session_id, "at": env.clock.now()},
        )
    with env.sessions.begin() as s:
        open_case(
            s,
            env.clock,
            decision="PROTECTIVE_HOLD",
            payment_id=payment,
            guardian_session_id=session_id,
            kb_version_id=env.kb_version_id,
            prior_components={"p_model": P_MODEL, "anomaly_percentile": Q},
            unexplained=True,
            posterior={"UNEXPLAINED": 0.6, "GENUINE": 0.4},
            amount_at_stake_paise=100_000,
        )
    with env.sessions() as s:
        version = active_version(s)
        assert version is not None
        items = bt.load_items(s, env.clock, version.kb, days=30, max_items=50)
    [case] = [i for i in items if i.kind == "case"]
    assert case.opening_profile == bt.GUARDIAN_PROFILE and case.observations == []
    assert list(case.inherited) == [("DEVICE_POSTURE", "KNOWN_DEVICE")]
    profile = bt.case_profile(version.kb, case.profile_key)
    guardian = compile_profile(version.kb, bt.GUARDIAN_PROFILE)
    assert "DEVICE_POSTURE" not in profile.sources  # why the old replay skipped it

    def run(inherited: Any) -> Any:
        return bt.replay(
            profile,
            case.p_model,
            case.anomaly_percentile,
            case.observations,
            amount_paise=case.amount_paise,
            vulnerable=case.vulnerable,
            opening=guardian,
            inherited=inherited,
        )

    without = run([])  # what the old replay amounted to: the probe skipped
    replayed = run(case.inherited)
    assert replayed.argmax == "GENUINE" and replayed.decision == "RELEASE"
    assert replayed != without  # the probe moved the replayed belief
    # The report replays the case the same way, under ACTIVE and the candidate alike.
    out = bt.report(version.kb, version.kb, "NO_SUCH_KEY", [case], {})
    assert out["decision_changes"] == {"RELEASE→RELEASE": 1}


def _post(fde: TestClient, url: str) -> dict[str, Any]:  # noqa: F811
    reply = fde.post(url, headers={**BROWSER, "Idempotency-Key": str(uuid4())})
    assert reply.status_code == 202, reply.text
    return dict(reply.json())


def _set_job(e: Env, job_id: str, status: str, result: dict[str, Any] | None) -> None:
    with e.owner.begin() as conn:
        conn.execute(
            text("UPDATE delphi.jobs SET status = :s, result = CAST(:r AS jsonb) WHERE id = :i"),
            {
                "s": status,
                "r": None if result is None else __import__("json").dumps(result),
                "i": job_id,
            },
        )


def test_a_failed_or_skipped_backtest_can_run_again(
    env: Env,  # noqa: F811
    fde: TestClient,  # noqa: F811
    candidate: UUID,  # noqa: F811
) -> None:
    """#300 review: a revision's FAILED, cancelled or skipped run doesn't block it for good."""
    assert _patch(fde, candidate, VALID, '"1"').status_code == 200
    url = f"{DRAFTS}/{candidate}/backtest"
    first = _post(fde, url)
    assert first["created"] is True and first["status"] == "QUEUED"
    assert _post(fde, url) == {**first, "created": False}  # still queued: the same job
    _set_job(env, first["job_id"], "FAILED", None)
    second = _post(fde, url)
    assert second["created"] is True and second["job_id"] != first["job_id"]
    _set_job(env, second["job_id"], "SUCCEEDED", {"skipped": "no ACTIVE KB version"})
    third = _post(fde, url)
    assert third["created"] is True and third["job_id"] != second["job_id"]
    _set_job(env, third["job_id"], "SUCCEEDED", {"written": True})
    done = _post(fde, url)  # a report was written: asking again returns that run
    assert done == {"job_id": third["job_id"], "created": False, "status": "SUCCEEDED"}
    with env.owner.connect() as conn:
        keys = conn.execute(
            text("SELECT idempotency_key FROM delphi.jobs WHERE type = 'RUN_BACKTEST' ORDER BY id")
        ).scalars()
        # Under the fixed clock the jobs share a millisecond, so their ids don't sort by time.
        assert {k.removeprefix(f"RUN_BACKTEST:{candidate}:") for k in keys} == {"2", "2:2", "2:3"}


def test_a_retry_after_the_report_committed_is_reused_not_requeued(
    env: Env,  # noqa: F811
    fde: TestClient,  # noqa: F811
    candidate: UUID,  # noqa: F811
) -> None:
    """#300 review: the worker dies after the report commits and before the job is marked
    done. The retry finds the report and ends SUCCEEDED without ``skipped``, so asking again
    reuses that job instead of queuing attempt after attempt."""
    _store_priors(env)
    assert _patch(fde, candidate, VALID, '"1"').status_code == 200
    url = f"{DRAFTS}/{candidate}/backtest"
    first = _post(fde, url)
    params = {"draft_id": str(candidate), "revision": 2}
    job = RunBacktestJob(env.sessions, env.clock, max_items=500)
    assert job(_ctx(params))["written"] is True  # the report commits; the job stays RUNNING
    _set_job(env, first["job_id"], "RUNNING", None)
    retried = job(_ctx(params))  # the retry, after the lease
    assert "skipped" not in retried and retried["already_backtested"] is True
    _set_job(env, first["job_id"], "SUCCEEDED", retried)
    assert _post(fde, url) == {"job_id": first["job_id"], "created": False, "status": "SUCCEEDED"}
    with env.owner.connect() as conn:
        count = conn.execute(
            text("SELECT count(*) FROM delphi.jobs WHERE type = 'RUN_BACKTEST'")
        ).scalar_one()
    assert count == 1  # no further attempt was queued


def test_a_cancelled_session_does_not_displace_a_decided_one(
    env: Env,  # noqa: F811
    candidate: UUID,  # noqa: F811
) -> None:
    """#300 review: a cancelled session has decided_at too. With limit=1, a newer cancellation
    must not take the older decided session's place in the replay sample."""
    from delphi.guardian.api import decided_sessions_with_prior

    _store_priors(env)
    with env.owner.connect() as conn:
        newest = conn.execute(
            select(guardian_sessions.c.id, guardian_sessions.c.decided_at)
            .where(guardian_sessions.c.status == "DECIDED")
            .order_by(guardian_sessions.c.decided_at.desc(), guardian_sessions.c.id.desc())
        ).first()
    assert newest is not None
    cancelled = env.new_session(env.payment())
    with env.owner.begin() as conn:
        conn.execute(
            update(guardian_sessions)
            .where(guardian_sessions.c.id == cancelled)
            .values(
                status="CANCELLED_BY_CUSTOMER",
                terminal_reason="CUSTOMER_CANCELLED",
                decided_at=newest.decided_at + timedelta(minutes=1),
                p_model=P_MODEL,
                anomaly_percentile=Q,
                unexplained=True,
            )
        )
    since = newest.decided_at - timedelta(days=1)
    with env.sessions() as s:
        [only] = decided_sessions_with_prior(s, since=since, limit=1)
    assert only.id == newest.id


def test_a_concurrently_queued_attempt_reports_its_own_status(
    env: Env,  # noqa: F811
    fde: TestClient,  # noqa: F811
    candidate: UUID,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#300 review: when another request queued this attempt between the lookup and the insert,
    the answer carries that job's status, not QUEUED."""
    assert _patch(fde, candidate, VALID, '"1"').status_code == 200
    url = f"{DRAFTS}/{candidate}/backtest"
    first = _post(fde, url)
    _set_job(env, first["job_id"], "RUNNING", None)
    real = scout_router.job_by_key
    calls = {"n": 0}

    def missed_once(session: Any, key: str) -> Any:
        calls["n"] += 1
        return None if calls["n"] == 1 else real(session, key)  # the race: the lookup misses

    monkeypatch.setattr(scout_router, "job_by_key", missed_once)
    again = _post(fde, url)
    assert again == {"job_id": first["job_id"], "created": False, "status": "RUNNING"}


def test_a_busy_backtest_raises_so_the_job_is_retried(
    env: Env,  # noqa: F811
    fde: TestClient,  # noqa: F811
    candidate: UUID,  # noqa: F811
) -> None:
    """Lock 57: one replay at a time; a second one is retried later, not skipped."""
    _store_priors(env)
    assert _patch(fde, candidate, VALID, '"1"').status_code == 200
    job = RunBacktestJob(env.sessions, env.clock, max_items=500)
    params = {"draft_id": str(candidate), "revision": 2}
    with env.owner.connect() as holder:
        holder.execute(text("SELECT pg_advisory_lock(:k)"), {"k": BACKTEST_LOCK_KEY})
        with pytest.raises(BacktestBusyError):
            job(_ctx(params))
        holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": BACKTEST_LOCK_KEY})
    assert _row(env).status == "DRAFT"
    assert job(_ctx(params))["written"] is True


def test_the_report_is_written_under_the_statement_bounds(
    env: Env,  # noqa: F811
    fde: TestClient,  # noqa: F811
    candidate: UUID,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#309 review: the replay reads from its own snapshot, and the job's transaction, which
    holds lock 57 and writes the report, keeps the statement timeout and work_mem bounds."""
    assert _patch(fde, candidate, VALID, '"1"').status_code == 200
    seen: dict[str, str] = {}
    write = bt.record_backtest

    def record(session: Any, *args: Any, **kwargs: Any) -> bool:
        for setting in ("statement_timeout", "work_mem"):
            seen[setting] = session.execute(text(f"SHOW {setting}")).scalar_one()
        return write(session, *args, **kwargs)

    monkeypatch.setattr(bt, "record_backtest", record)
    params = {"draft_id": str(candidate), "revision": 2}
    assert RunBacktestJob(env.sessions, env.clock, max_items=500)(_ctx(params))["written"]
    assert seen == {"statement_timeout": bt.STATEMENT_TIMEOUT, "work_mem": bt.WORK_MEM}


def test_labels_follow_the_precedence_not_the_latest(env: Env) -> None:  # noqa: F811
    """docs/05 §8: an investigator's GENUINE outranks a registry listing known days later."""
    payment = env.payment()
    _label(env, payment, "GENUINE", "INVESTIGATOR_DISPOSITION", days=2)
    _label(env, payment, "MULE", "REGISTRY_LISTING", days=5)
    other = env.payment()
    _label(env, other, "APP_DIGITAL_ARREST", "CUSTOMER_COMPLAINT", days=1)
    _label(env, other, "GENUINE", "NO_COMPLAINT_60D", days=60)
    with env.sessions() as s:
        found = bt._labels(s, [("PAYMENT", payment), ("PAYMENT", other), ("ACCOUNT", payment)])
    assert found == {("PAYMENT", payment): "GENUINE", ("PAYMENT", other): "APP_DIGITAL_ARREST"}


def test_the_replay_reads_one_snapshot_through_a_label_refresh(env: Env) -> None:  # noqa: F811
    """#309 review: an outreach label refreshed while a backtest runs (``replace_label`` deletes
    the row and inserts the new one) is read as it was when the replay began, never as missing;
    and the replay's snapshot is read-only."""
    payment = env.payment()
    _label(env, payment, "APP_DIGITAL_ARREST", "OUTREACH_CONFIRMED")
    refreshed = LabelRow("PAYMENT", payment, "GENUINE", "OUTREACH_CONFIRMED", env.clock.now())
    with bt.replay_snapshot(env.sessions) as s:
        s.execute(select(1))  # the replay's first read fixes the snapshot
        with env.owner.begin() as conn:
            replace_label(
                conn,
                subject_type="PAYMENT",
                subject_id=payment,
                label_source="OUTREACH_CONFIRMED",
                row=refreshed,
                now=env.clock.now(),
            )
        assert bt._labels(s, [("PAYMENT", payment)]) == {("PAYMENT", payment): "APP_DIGITAL_ARREST"}
        with pytest.raises(DBAPIError, match="read-only transaction"):
            s.execute(text("DELETE FROM delphi.labels"))
    with env.sessions() as s:
        assert bt._labels(s, [("PAYMENT", payment)]) == {("PAYMENT", payment): "GENUINE"}


def test_items_are_capped_take_cases_and_leave_dismissed_ones_out_of_the_queue(
    env: Env,  # noqa: F811
    candidate: UUID,  # noqa: F811
) -> None:
    _store_priors(env)
    with env.owner.connect() as conn:
        sessions = list(
            conn.execute(
                select(guardian_sessions.c.id, guardian_sessions.c.payment_id).order_by(
                    guardian_sessions.c.decided_at.desc(), guardian_sessions.c.id.desc()
                )
            )
        )
    newest = sessions[0]
    with env.sessions.begin() as s:
        # A case on the newest session's payment with its stored prior, and one with none.
        bare = env.payment()
        for payment, session_id, prior in (
            (newest.payment_id, newest.id, {"p_model": P_MODEL, "anomaly_percentile": Q}),
            (bare, env.new_session(bare), {"p_model": {}}),
        ):
            open_case(
                s,
                env.clock,
                decision="PROTECTIVE_HOLD",
                payment_id=payment,
                guardian_session_id=session_id,
                kb_version_id=env.kb_version_id,
                prior_components=prior,
                unexplained=True,
                posterior={"UNEXPLAINED": 0.6, "GENUINE": 0.4},
                amount_at_stake_paise=100_000,
            )
    with env.owner.begin() as conn:  # the newest session is dismissed from the queue
        conn.execute(
            text(
                "INSERT INTO delphi.scout_queue_dismissals (subject_type, subject_id, reason,"
                " dismissed_by, dismissed_at) VALUES ('GUARDIAN_SESSION', :i, 'known', :u, now())"
            ),
            {"i": newest.id, "u": _investigator(env).user_id},
        )
    with env.sessions() as s:
        version = active_version(s)
        assert version is not None
        items = bt.load_items(s, env.clock, version.kb, days=30, max_items=2)
        queued = {i.subject_id for i in bt_queue.queue_items(s, version.kb, limit=100)}
    kinds = [i.kind for i in items]
    assert kinds.count("session") == 2  # the cap, newest first
    assert kinds.count("case") == 1  # the case without a stored prior is filtered in SQL
    first = items[0]
    assert first.label_subject == ("PAYMENT", newest.payment_id) and first.in_queue is False
    case = next(i for i in items if i.kind == "case")
    # A payment case opens with its session's probe runs, under the Guardian profile (#300).
    assert case.opening_profile == bt.GUARDIAN_PROFILE
    assert list(case.inherited) == list(first.observations)
    # #300 review: in_queue follows the live queue's own rules. A payment case is never an item
    # (its session is), and a session is one exactly when the queue lists it.
    assert case.in_queue is False
    for item in items:
        if item.kind == "session" and item.label_subject is not None:
            assert item.in_queue == (_session_of(env, item.label_subject[1]) in queued)


def test_genuine_disturbed_counts_a_genuine_session_whose_decision_changes(
    kb: KnowledgeBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_kb = kb.model_copy()
    monkeypatch.setattr(bt, "compile_profile", lambda which, _key: which)
    monkeypatch.setattr(
        bt,
        "replay",
        lambda profile, *_a, **_k: (
            Replayed("PROTECTIVE_HOLD", "NEW_KEY")
            if profile is draft_kb
            else Replayed("RELEASE", "UNEXPLAINED")
        ),
    )

    def item(subject: UUID, in_queue: bool) -> Item:
        return Item(
            "session", "GUARDIAN_PAYMENT", {}, 0.9, [], 1, False, in_queue, ("PAYMENT", subject)
        )

    genuine, fraud, unlabelled = uuid4(), uuid4(), uuid4()
    report = bt.report(
        kb,
        draft_kb,
        "NEW_KEY",
        [item(genuine, False), item(fraud, True), item(unlabelled, True)],
        {("PAYMENT", genuine): "GENUINE", ("PAYMENT", fraud): "APP_DIGITAL_ARREST"},
    )
    assert report["genuine_disturbed"] == 1
    assert report["attributed"] == 2 and report["attributed_labelled"] == 1
    assert report["attributed_labelled_precision"] == 1.0
    assert report["decision_changes"] == {"RELEASE→PROTECTIVE_HOLD": 3}
    assert report["unexplained_rate"] == {"before": 1.0, "after": 0.0}


def test_the_loads_use_their_indexes(env: Env, candidate: UUID) -> None:  # noqa: F811
    """#300 review: each session branch is served by one of 0020_scout's partial indexes, and
    the labels by ``(subject_type, subject_id, label_source)``. Captured from the real calls,
    then EXPLAINed with sequential scans off."""
    _store_priors(env)
    statements: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, statement: str, params: Any, *_a: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append((statement, params))

    with env.sessions() as s:
        version = active_version(s)
    assert version is not None
    engine = env.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", capture)
    try:
        with env.sessions() as s:
            items = bt.load_items(s, env.clock, version.kb, days=30, max_items=50)
            bt._labels(s, [i.label_subject for i in items if i.label_subject])
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    def plan(statement: str, params: Any) -> str:
        with env.owner.begin() as conn:
            conn.exec_driver_sql("SET LOCAL enable_seqscan = off")
            rows = conn.exec_driver_sql(f"EXPLAIN {statement}", params)
            return "\n".join(r[0] for r in rows)

    sessions = [p for p in statements if "FROM delphi.guardian_sessions" in p[0]]
    plans = [plan(*p) for p in sessions]
    assert any("guardian_sessions_unexplained_decided_idx" in p for p in plans), plans
    # The other branch (decided, not unexplained) is served by 0020's reference index or by
    # 0027's index on all decided sessions (#353); on this small table either may win.
    reference = ("guardian_sessions_reference_decided_idx", "guardian_sessions_decided_idx")
    assert any(
        "guardian_sessions_unexplained_decided_idx" not in p and any(i in p for i in reference)
        for p in plans
    ), plans
    label = next(p for p in statements if "FROM delphi.labels" in p[0])
    assert "labels_subject_source_key" in plan(*label)
