"""Story S-4, the reveal (docs/11 §7, docs/14 §10, #119), on a real database seeded with the
`test` profile and its personas: the victims' collect-refund payments, the shadow's mixed
sessions and the fresh payment after promotion, each the step the KB's state calls for."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4, uuid5

import pytest
from sqlalchemy import select, update

from delphi.chase.api import placed_lien_totals
from delphi.kb.model import KnowledgeBase
from delphi.kb.store import KbStatus, active_version, insert_version, kb_versions
from delphi.platform.audit import ActorType, record
from delphi.platform.errors import InvalidStateTransitionError
from delphi.platform.jobs import JobRegistry, JobStatus, JobType, enqueue
from delphi.platform.tables import jobs
from delphi.platform.worker import run_job
from delphi.sim import stories
from delphi.sim.api import S4_HYPOTHESIS, S4Step, request_story, s4_step
from delphi.sim.bank import accounts, customers, payments
from delphi.sim.persona_config import load_persona_config
from delphi.sim.personas import PersonaManifest, load_manifest
from delphi.sim.phone import DEMO_ORIGIN
from delphi.sim.reset import RESET_ACTION
from delphi.sim.response_models import load_config
from delphi.sim.stories import STORY_ID_NAMESPACE, DemoStoryJob, S4Traffic
from delphi.sim.truth import payment_truth, persona_manifests, scenario_instances

from .test_demo_story import WORKER, Bank, seeded  # noqa: F401 - pytest fixture

AFTER_SEED = timedelta(hours=1)
UNUSED: Any = None  # S-4's sessions are answered from the response model: no script
CONFIG = load_persona_config().s4_victims
REFUND = "UPI_COLLECT_REFUND"


class Runner:
    """The worker's side of S-4: the step it is told, the sessions it submits, its waits."""

    def __init__(self, bank: Bank, kb: KnowledgeBase, step: S4Step) -> None:
        self.bank, self.step = bank, step
        bank.clock.advance(AFTER_SEED)  # a session's login must follow the seed's marker
        self.submitted: list[UUID] = []
        self.waits: list[float] = []
        responses = load_config()
        traffic = S4Traffic(
            responses.telemetry_targets, kb.config.classifiers, responses.coached_victims.share
        )
        self.registry = JobRegistry()
        self.registry.register(
            JobType.DEMO_STORY,
            DemoStoryJob(
                sim_engine=bank.sim,
                clock=bank.clock,
                customer=UNUSED,
                submit=self._submit,
                held=placed_lien_totals,
                s4_step=lambda: self.step,
                s4_traffic=traffic,
                sleep=self.waits.append,
            ),
        )

    def _submit(self, payment_id: UUID) -> UUID:
        self.submitted.append(payment_id)
        return uuid5(STORY_ID_NAMESPACE, f"session:{payment_id}")

    def queue(self) -> UUID:
        with self.bank.sessions.begin() as s:
            return enqueue(
                s,
                self.bank.clock,
                JobType.DEMO_STORY,
                idempotency_key=str(uuid4()),
                params={"story": "S4", "mode": "autoplay"},
            ).job_id

    def run(self, job_id: UUID | None = None) -> Any:
        """Run the queued job (or a new one) as the worker does; its row after."""
        job_id = job_id or self.queue()
        job = self.bank.queue.claim(WORKER, frozenset({JobType.DEMO_STORY}))
        assert job is not None and job.id == job_id
        run_job(self.bank.queue, self.registry, job, WORKER)
        with self.bank.sessions() as s:
            return s.execute(select(jobs).where(jobs.c.id == job_id)).mappings().one()


def _manifest(bank: Bank) -> PersonaManifest:
    with bank.owner.connect() as conn:
        stored = conn.execute(select(persona_manifests.c.manifest)).scalar_one()
    return load_manifest(stored, load_persona_config())


def _victims(bank: Bank) -> list[UUID]:
    manifest = _manifest(bank)
    return [manifest.accounts[k] for k in CONFIG.victim_keys()]


def _sessions(bank: Bank, ids: list[str]) -> list[Any]:
    """Each payment, in ``ids`` order, with its truth and whether its payer is a persona."""
    p, t = payments.c, scenario_instances.c
    with bank.owner.connect() as conn:
        rows = {
            str(r.id): r
            for r in conn.execute(
                select(
                    p.id,
                    p.payer_account_id,
                    p.channel,
                    p.origin,
                    p.status,
                    t.scenario_type,
                    t.params,
                    payment_truth.c.is_fraud,
                    payment_truth.c.hypothesis_key,
                    customers.c.persona_key,
                )
                .join(payment_truth, payment_truth.c.payment_id == p.id)
                .join(scenario_instances, t.id == payment_truth.c.scenario_instance_id)
                .join(accounts, accounts.c.id == p.payer_account_id)
                .join(customers, customers.c.id == accounts.c.customer_id)
                .where(p.id.in_([UUID(i) for i in ids]))
            )
        }
    return [rows[i] for i in ids]


def test_the_victims_step_submits_one_collect_refund_per_victim(
    seeded: Bank,  # noqa: F811
    kb: KnowledgeBase,
) -> None:
    runner = Runner(seeded, kb, "VICTIMS")
    row = runner.run()
    assert row["status"] == JobStatus.SUCCEEDED.value, row["error"]
    result = row["result"]
    assert result["story"] == "S4" and result["step"] == "VICTIMS"
    assert [str(p) for p in runner.submitted] == result["payment_ids"]
    assert result["session_ids"] == [
        str(uuid5(STORY_ID_NAMESPACE, f"session:{p}")) for p in runner.submitted
    ]
    assert runner.waits == [CONFIG.interval_s] * (CONFIG.count - 1)
    sessions = _sessions(seeded, result["payment_ids"])
    assert sorted(s.payer_account_id for s in sessions) == sorted(_victims(seeded))
    for s in sessions:
        assert s.channel == "UPI_COLLECT_APPROVAL" and s.origin == DEMO_ORIGIN
        assert s.status == "PENDING_GUARDIAN"
        assert s.scenario_type == REFUND and s.is_fraud and s.hypothesis_key == S4_HYPOTHESIS
        assert s.params == {"story": "S4", "step": "VICTIMS"}  # not a background session


def _request(seeded: Bank) -> None:  # noqa: F811
    with seeded.sessions.begin() as s:
        request_story(s, seeded.clock, story="S4", mode="autoplay", idempotency_key=str(uuid4()))


def test_the_api_refuses_a_second_victims_step_and_a_step_under_way(
    seeded: Bank,  # noqa: F811
    kb: KnowledgeBase,
) -> None:
    runner = Runner(seeded, kb, "VICTIMS")
    _request(seeded)  # queued: the next one waits for it
    with pytest.raises(InvalidStateTransitionError, match="has a step under way"):
        _request(seeded)
    job = seeded.queue.claim(WORKER, frozenset({JobType.DEMO_STORY}))
    assert job is not None
    run_job(seeded.queue, runner.registry, job, WORKER)
    with pytest.raises(InvalidStateTransitionError, match="victims have paid since the seed"):
        _request(seeded)
    # The job refuses it too, should two requests race past the api.
    again = runner.run()
    assert again["status"] == JobStatus.QUEUED.value  # retried later, as any failed attempt
    assert "the victims have paid since the seed" in again["error"]


def test_a_retry_submits_what_its_first_attempt_wrote(
    seeded: Bank,  # noqa: F811
    kb: KnowledgeBase,
) -> None:
    runner = Runner(seeded, kb, "VICTIMS")
    job_id = runner.queue()
    first = runner.run(job_id)["result"]
    with seeded.sessions.begin() as s:  # as if its lease had been lost after the payments
        s.execute(
            update(jobs)
            .where(jobs.c.id == job_id)
            .values(status=JobStatus.QUEUED.value, result=None)
        )
    runner.submitted.clear()
    runner.step = "SHADOW"  # the KB moved on meanwhile: the retry keeps its own step
    second = runner.run(job_id)
    assert second["status"] == JobStatus.SUCCEEDED.value, second["error"]
    assert second["result"]["payment_ids"] == first["payment_ids"]
    assert second["result"]["step"] == "VICTIMS"
    assert [str(p) for p in runner.submitted] == first["payment_ids"]


def test_the_shadow_step_mixes_refunds_with_genuine_sessions(
    seeded: Bank,  # noqa: F811
    kb: KnowledgeBase,
) -> None:
    row = Runner(seeded, kb, "SHADOW").run()
    assert row["status"] == JobStatus.SUCCEEDED.value, row["error"]
    sessions = _sessions(seeded, row["result"]["payment_ids"])
    assert len(sessions) == CONFIG.shadow_sessions
    refunds = [s for s in sessions if s.scenario_type == REFUND]
    assert len(refunds) == CONFIG.shadow_refunds
    assert len({s.payer_account_id for s in refunds}) == CONFIG.shadow_refunds
    assert {s.payer_account_id for s in refunds} <= set(_victims(seeded))
    genuine = [s for s in sessions if s.scenario_type != REFUND]
    assert {s.scenario_type for s in genuine} == {"GENUINE_ROUTINE"}
    assert all(s.persona_key is None and not s.is_fraud for s in genuine)
    assert all(s.params == {"story": "S4", "step": "SHADOW"} for s in sessions)


def test_a_session_whose_draws_make_no_payment_is_drawn_again(
    seeded: Bank,  # noqa: F811
    kb: KnowledgeBase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#495: a genuine draw can make no payment; the step still writes all its sessions."""
    real = stories.make_background_payment
    misses = iter(range(10))  # more than the 4 draws a session had before #495

    def flaky(*args: Any, **kwargs: Any) -> Any:
        return None if next(misses, None) is not None else real(*args, **kwargs)

    monkeypatch.setattr(stories, "make_background_payment", flaky)
    row = Runner(seeded, kb, "SHADOW").run()
    assert row["status"] == JobStatus.SUCCEEDED.value, row["error"]
    assert len(row["result"]["payment_ids"]) == CONFIG.shadow_sessions


def test_a_session_that_is_never_made_fails_the_step(
    seeded: Bank,  # noqa: F811
    kb: KnowledgeBase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stories, "make_background_payment", lambda *a, **k: None)
    row = Runner(seeded, kb, "SHADOW").run()
    assert row["status"] != JobStatus.SUCCEEDED.value
    assert "could not be made" in row["error"]
    keyed = [uuid5(STORY_ID_NAMESPACE, f"{row['id']}:s4:{n}") for n in range(64)]
    with seeded.owner.connect() as conn:
        assert conn.execute(select(payments.c.id).where(payments.c.id.in_(keyed))).first() is None


def test_the_fresh_step_is_one_more_victims_payment(
    seeded: Bank,  # noqa: F811
    kb: KnowledgeBase,
) -> None:
    runner = Runner(seeded, kb, "VICTIMS")
    assert runner.run()["status"] == JobStatus.SUCCEEDED.value
    runner.step = "FRESH"
    row = runner.run()
    assert row["status"] == JobStatus.SUCCEEDED.value, row["error"]
    (fresh,) = _sessions(seeded, row["result"]["payment_ids"])
    assert fresh.scenario_type == REFUND and fresh.payer_account_id in _victims(seeded)
    assert runner.waits == [CONFIG.interval_s] * (CONFIG.count - 1)  # one payment: no wait


def test_a_run_a_demo_reset_overtook_writes_nothing(
    seeded: Bank,  # noqa: F811
    kb: KnowledgeBase,
) -> None:
    runner = Runner(seeded, kb, "VICTIMS")
    job_id = runner.queue()
    seeded.clock.advance(timedelta(seconds=1))
    with seeded.sessions.begin() as s:  # a reset's audit row, after the job was queued
        record(
            s,
            seeded.clock,
            actor_type=ActorType.JOB,
            actor_id=str(uuid4()),
            action=RESET_ACTION,
            entity_type="dataset",
            entity_id=str(uuid4()),
            payload={},
        )
    row = runner.run(job_id)
    assert row["status"] != JobStatus.SUCCEEDED.value
    assert "a demo reset ran after job" in row["error"]
    assert runner.submitted == []
    with seeded.owner.connect() as conn:
        assert not conn.execute(select(payments.c.id).where(payments.c.origin == DEMO_ORIGIN)).all()


def test_the_step_follows_the_kb(seeded: Bank, kb: KnowledgeBase) -> None:  # noqa: F811
    def step() -> S4Step:
        with seeded.sessions() as session:
            return s4_step(session)

    assert step() == "VICTIMS"
    with seeded.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        insert_version(
            s, seeded.clock, kb, status=KbStatus.SHADOW, change_summary="S-4", parent_id=active.id
        )
    assert step() == "SHADOW"
    # Only the hypothesis' key matters to the step: a copy of any typology stands in.
    typology = next(h for h in kb.hypotheses.values() if h.kind == "TYPOLOGY")
    revealed = kb.model_copy(
        update={
            "hypotheses": {
                **kb.hypotheses,
                S4_HYPOTHESIS: typology.model_copy(update={"key": S4_HYPOTHESIS}),
            }
        }
    )
    with seeded.owner.begin() as conn:  # as a promotion leaves it: no SHADOW, a new ACTIVE
        conn.execute(
            update(kb_versions)
            .where(kb_versions.c.status.in_([KbStatus.ACTIVE.value, KbStatus.SHADOW.value]))
            .values(status=KbStatus.RETIRED.value)
        )
    with seeded.sessions.begin() as s:
        insert_version(
            s,
            seeded.clock,
            revealed,
            status=KbStatus.ACTIVE,
            change_summary="S-4",
            parent_id=active.id,
        )
    assert step() == "FRESH"
