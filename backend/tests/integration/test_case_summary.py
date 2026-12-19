"""The case summary at the top of the DD pack on a real database (docs/15 §1, docs/09 §7, #530):
the pack request queues ``LLM_CASE_SUMMARY`` for the case's current records, the job writes the
template's text through ``LlmService`` (logged in ``llm_calls``), and a pending, stale or failed
job never blocks the pack."""

from __future__ import annotations

import threading
import time
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select, text, update

from delphi.api.security import Principal
from delphi.llm.service import Generated, LlmService
from delphi.navigator.api import CaseRecord
from delphi.navigator.jobs import CaseSummaryJob
from delphi.navigator.summary import PENDING_NOTE, UNAVAILABLE_NOTE
from delphi.navigator.tables import case_summaries
from delphi.platform.jobs import JobContext, JobQueue, JobStatus, JobType, jobs
from delphi.platform.tables import llm_calls, outbox_events

from ._db import OWN_DATABASE
from .test_cases import (  # noqa: F401 - pytest fixtures
    BROWSER,
    _held_case,
    env,
    writer,
)
from .test_guardian_store import Env

SUMMARY = frozenset({JobType.LLM_CASE_SUMMARY})


def _fetch(client: TestClient, case: CaseRecord, source_key: str) -> dict[str, Any]:
    headers = {"Idempotency-Key": str(uuid4()), **BROWSER}
    response = client.post(
        f"/api/v1/cases/{case.id}/evidence-requests",
        json={"source_key": source_key},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


def _pack(client: TestClient, case: CaseRecord) -> dict[str, Any]:
    response = client.get(f"/api/v1/cases/{case.id}/dd-pack")
    assert response.status_code == 200, response.text
    return dict(response.json())


def _summary_jobs(e: Env) -> list[Any]:
    with e.owner.connect() as conn:
        return list(
            conn.execute(
                select(jobs)
                .where(jobs.c.type == JobType.LLM_CASE_SUMMARY.value)
                .order_by(jobs.c.created_at, jobs.c.id)
            )
        )


def _claim(e: Env) -> JobContext:
    queue = JobQueue(e.sessions, e.clock)
    job = queue.claim("w1", SUMMARY)
    assert job is not None
    return JobContext(job=job, queue=queue, worker_id="w1")


def _templates(e: Env) -> LlmService:
    return LlmService(e.sessions, e.clock, primary=None, daily_token_budget=0)


def _set_status(e: Env, job_id: Any, status: JobStatus) -> None:
    with e.owner.begin() as conn:
        conn.execute(
            update(jobs).where(jobs.c.id == job_id).values(status=status.value, locked_by=None)
        )


def test_the_pack_queues_the_summary_and_shows_the_template_text_once_written(
    env: Env,  # noqa: F811 - the imported fixture
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    case = _held_case(env)
    _fetch(client, case, "ACCOUNT_PROFILE")
    records = _fetch(client, case, "LINKED_COMPLAINTS")["evidence_records"]
    # The pack's order: oldest first, then by id (the fixed clock gives both one time).
    records = sorted(records, key=lambda r: (r["requested_at"], r["id"]))
    ids = [r["id"] for r in records]

    pending = _pack(client, case)["summary"]
    assert pending["status"] == "PENDING" and pending["note"] == PENDING_NOTE
    assert pending["text"] is None and pending["label"] is None
    _pack(client, case)  # a second read queues no second job
    [queued] = _summary_jobs(env)
    assert queued.params == {"case_id": str(case.id), "record_ids": ids}

    job = CaseSummaryJob(env.sessions, _templates(env), env.clock)
    ctx = _claim(env)
    assert job(ctx) == {"written": True, "source": "TEMPLATE"}
    assert job(ctx) == {"written": False}  # a retried job writes it once

    ready = _pack(client, case)["summary"]
    assert ready["status"] == "READY" and ready["label"] == "Template summary"
    assert ready["source"] == "TEMPLATE"
    # docs/15 §7: the template joins the records' narratives, citing each of them.
    assert all(f"[{i}]" in ready["text"] for i in ids)
    assert ready["citations"] == [
        {"record_id": r["id"], "source": r["source_key"]} for r in records
    ]
    assert len(_summary_jobs(env)) == 1  # a READY summary queues nothing
    with env.owner.connect() as conn:
        [call] = conn.execute(select(llm_calls).where(llm_calls.c.purpose == "CASE_SUMMARY")).all()
        updated = list(
            conn.execute(
                select(outbox_events.c.payload).where(outbox_events.c.type == "case.updated")
            ).scalars()
        )
    assert call.provider == "template" and call.status == "OK"
    assert call.validation["passed"] is True
    assert {"case_id": str(case.id)} in updated  # the UI refetches the pack
    page = client.get(f"/api/v1/cases/{case.id}/dd-pack", params={"format": "html"}).text
    assert "<h2>Summary</h2>" in page and "Template summary" in page


def test_a_new_record_makes_the_summary_pending_and_the_old_job_writes_nothing(
    env: Env,  # noqa: F811 - the imported fixture
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    case = _held_case(env)
    _fetch(client, case, "ACCOUNT_PROFILE")
    assert _pack(client, case)["summary"]["status"] == "PENDING"
    stale = _claim(env)
    _fetch(client, case, "LINKED_COMPLAINTS")  # the records change before the job runs
    job = CaseSummaryJob(env.sessions, _templates(env), env.clock)
    assert job(stale) == {"written": False}
    assert _pack(client, case)["summary"]["status"] == "PENDING"
    # Both jobs share the fixed clock's time, so the newer is told apart by id, not by order.
    [newer] = [j for j in _summary_jobs(env) if j.id != stale.job.id]
    assert len(newer.params["record_ids"]) == 2
    assert job(_claim(env)) == {"written": True, "source": "TEMPLATE"}
    assert _pack(client, case)["summary"]["status"] == "READY"
    with env.owner.connect() as conn:
        [row] = conn.execute(select(case_summaries)).all()
    assert row.record_ids == newer.params["record_ids"]


def test_a_job_that_ends_without_text_or_fails_never_blocks_the_pack(
    env: Env,  # noqa: F811 - the imported fixture
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    case = _held_case(env)
    _fetch(client, case, "ACCOUNT_PROFILE")
    assert _pack(client, case)["summary"]["status"] == "PENDING"

    class NoText(LlmService):
        def generate(self, purpose: Any, payload: Any) -> Generated:
            return Generated(None, None)

    nothing = NoText(env.sessions, env.clock, primary=None, daily_token_budget=0)
    ctx = _claim(env)
    assert CaseSummaryJob(env.sessions, nothing, env.clock)(ctx) == {
        "written": False,
        "source": None,
    }
    _set_status(env, ctx.job.id, JobStatus.SUCCEEDED)
    pack = _pack(client, case)
    assert pack["summary"]["status"] == "UNAVAILABLE"
    assert pack["summary"]["note"] == UNAVAILABLE_NOTE
    assert [s["number"] for s in pack["sections"]] == list(range(1, 10))

    _set_status(env, ctx.job.id, JobStatus.FAILED)  # its attempts ran out: asked again
    assert _pack(client, case)["summary"]["status"] == "PENDING"
    [requeued] = _summary_jobs(env)
    assert requeued.status == JobStatus.QUEUED.value and requeued.attempts == 0


def test_a_case_without_evidence_has_no_summary_and_queues_nothing(
    env: Env,  # noqa: F811 - the imported fixture
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    case = _held_case(env)
    assert "summary" not in _pack(client, case)
    assert _summary_jobs(env) == []


def _waits_on(e: Env, relation: str, timeout_s: float = 10.0) -> bool:
    """Whether a session of this database waits for a lock on ``relation`` in time."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with e.owner.connect() as conn:
            waiting = conn.execute(
                text(
                    f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE} AND locktype = 'relation'"
                    f" AND NOT granted AND relation = '{relation}'::regclass"
                )
            ).scalar_one()
        if waiting:
            return True
        time.sleep(0.05)
    return False


def test_the_job_waits_for_a_demo_reset_instead_of_deadlocking(
    env: Env,  # noqa: F811 - the imported fixture
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    """#547 review: the demo reset locks its tables in name order, `case_summaries` before
    `cases`. The job takes `case_summaries` before the case row too, so a reset that holds the
    first can still take the second, and the job writes once the reset ends."""
    client, _ = writer
    case = _held_case(env)
    _fetch(client, case, "ACCOUNT_PROFILE")
    _pack(client, case)
    ctx = _claim(env)
    job = CaseSummaryJob(env.sessions, _templates(env), env.clock)
    holder = env.owner.connect()
    tx = holder.begin()
    holder.execute(text("LOCK TABLE delphi.case_summaries IN EXCLUSIVE MODE"))  # the reset's
    done: list[Any] = []
    worker = threading.Thread(target=lambda: done.append(job(ctx)))
    worker.start()
    try:
        assert _waits_on(env, "delphi.case_summaries")
        # The reset's next lock: the job holds nothing on `cases`, so it is granted at once.
        holder.execute(text("SET LOCAL lock_timeout = '5s'"))
        holder.execute(text("LOCK TABLE delphi.cases IN EXCLUSIVE MODE"))
        tx.commit()
    finally:
        holder.close()
        worker.join(timeout=30)
    assert done == [{"written": True, "source": "TEMPLATE"}]
