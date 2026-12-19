"""``LLM_TYPOLOGY_DESCRIPTION`` on a real database (docs/11 §2, docs/15 §1, FR-SCT-02, #530): a
Scout run queues one job per cluster, the job writes the template's name and description through
``LlmService`` (logged in ``llm_calls``), and a job that ends without text leaves the run and its
clusters as they were."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import select

from delphi.llm.service import Generated, LlmService
from delphi.platform.jobs import JobContext, JobQueue, JobType, enqueue, jobs
from delphi.platform.tables import llm_calls, outbox_events
from delphi.scout.api import run_scout, scout_clusters, typology_drafts
from delphi.scout.descriptions import TypologyDescriptionJob

from .test_cases import Env, client, env  # noqa: F401 - pytest fixtures
from .test_scout_queue import _decided
from .test_scout_run import PATTERN, _kb, _with_outcomes

DESCRIBE = frozenset({JobType.LLM_TYPOLOGY_DESCRIPTION})


def _run(e: Env, job_id: UUID | None = None) -> UUID:
    with e.sessions.begin() as s:
        return run_scout(s, e.clock, _kb(e), max_items=500, job_id=job_id)


def _one_cluster(e: Env) -> Any:
    for minute in range(6):
        _with_outcomes(e, _decided(e, unexplained=True, minutes=minute), PATTERN)
    run_id = _run(e)
    with e.owner.connect() as conn:
        [cluster] = conn.execute(
            select(scout_clusters).where(scout_clusters.c.run_id == run_id)
        ).all()
    return cluster


def _queued(e: Env) -> list[Any]:
    with e.owner.connect() as conn:
        return list(
            conn.execute(select(jobs).where(jobs.c.type == JobType.LLM_TYPOLOGY_DESCRIPTION.value))
        )


def _claim(e: Env) -> JobContext:
    queue = JobQueue(e.sessions, e.clock)
    job = queue.claim("w1", DESCRIBE)
    assert job is not None
    return JobContext(job=job, queue=queue, worker_id="w1")


def _templates(e: Env) -> LlmService:
    return LlmService(e.sessions, e.clock, primary=None, daily_token_budget=0)


def test_a_run_queues_each_clusters_description_and_the_job_writes_the_template(
    env: Env,  # noqa: F811 - the imported fixture
    client: Any,  # noqa: F811
) -> None:
    cluster = _one_cluster(env)
    with env.owner.connect() as conn:
        name = conn.execute(
            select(typology_drafts.c.spec["name"].astext).where(
                typology_drafts.c.cluster_id == cluster.id
            )
        ).scalar_one()
    [queued] = _queued(env)
    assert queued.params == {"cluster_id": str(cluster.id), "suggested_name": name}
    assert cluster.description is None  # written by the worker, not by the run

    [before] = client.get("/api/v1/scout/clusters").json()["items"]
    assert before["typology_description"] is None and before["suggested_name"] == name

    job = TypologyDescriptionJob(env.sessions, _templates(env))
    ctx = _claim(env)
    assert job(ctx) == {"written": True, "source": "TEMPLATE"}
    assert job(ctx) == {"written": False}  # a retried job writes it once

    [after] = client.get("/api/v1/scout/clusters").json()["items"]
    described = after["typology_description"]
    assert described["source"] == "TEMPLATE"
    assert described["name"] == name or described["name"].endswith("…")  # cut to 80 chars
    assert len(described["name"]) <= 80  # the schema's limit
    # docs/15 §7: the template states the cluster's size and traits, citing the cluster.
    assert described["description"].startswith("6 cases")
    assert f"[{cluster.id}]" in described["description"]
    assert after["suggested_name"] == name  # the draft keeps the run's name
    with env.owner.connect() as conn:
        [call] = conn.execute(
            select(llm_calls).where(llm_calls.c.purpose == "TYPOLOGY_DESCRIPTION")
        ).all()
        [updated] = conn.execute(
            select(outbox_events.c.payload).where(outbox_events.c.type == "scout.cluster.updated")
        ).scalars()
    assert call.provider == "template" and call.status == "OK"
    assert call.validation["passed"] is True
    assert updated == {"run_id": str(cluster.run_id), "cluster_id": str(cluster.id)}


def test_a_retried_run_queues_no_second_description(env: Env) -> None:  # noqa: F811
    for minute in range(6):
        _with_outcomes(env, _decided(env, unexplained=True, minutes=minute), PATTERN)
    with env.sessions.begin() as s:
        job = enqueue(s, env.clock, JobType.RUN_SCOUT, idempotency_key="t", params={})
    assert _run(env, job.job_id) == _run(env, job.job_id)
    assert len(_queued(env)) == 1


def test_a_job_that_ends_without_text_leaves_the_template_name(
    env: Env,  # noqa: F811 - the imported fixture
    client: Any,  # noqa: F811
) -> None:
    cluster = _one_cluster(env)

    class NoText(LlmService):
        def generate(self, purpose: Any, payload: Any) -> Generated:
            return Generated(None, None)

    nothing = NoText(env.sessions, env.clock, primary=None, daily_token_budget=0)
    assert TypologyDescriptionJob(env.sessions, nothing)(_claim(env)) == {
        "written": False,
        "source": None,
    }
    [item] = client.get("/api/v1/scout/clusters").json()["items"]
    assert item["typology_description"] is None
    assert item["suggested_name"].startswith("Candidate pattern 1")
    with env.owner.connect() as conn:
        row = conn.execute(select(scout_clusters).where(scout_clusters.c.id == cluster.id)).one()
    assert row.described_name is None and row.description_source is None


def test_a_cluster_gone_before_its_job_writes_nothing(env: Env) -> None:  # noqa: F811
    """A demo reset deletes the Scout's rows while the job waits (docs/14 §10)."""
    cluster = _one_cluster(env)
    with env.owner.begin() as conn:
        conn.execute(typology_drafts.delete())
        conn.execute(scout_clusters.delete().where(scout_clusters.c.id == cluster.id))
    job = TypologyDescriptionJob(env.sessions, _templates(env))
    assert job(_claim(env)) == {"written": False}
