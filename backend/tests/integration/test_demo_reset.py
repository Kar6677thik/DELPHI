"""The demo reset (docs/14 §10, FR-SIM-08, docs/21 E2E-RESET, #101) on a real database seeded
with the `test` profile and its personas: a story runs, labels are delivered, a new KB version
goes ACTIVE, and the reset brings the bank back to the state right after the seed, so the story
runs again."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, column, func, select, table, text, update

from delphi.api.routers import demo as demo_router
from delphi.chase.api import placed_lien_totals
from delphi.kb.model import KnowledgeBase
from delphi.kb.store import KbStatus, ensure_kb_v1, insert_version, kb_versions
from delphi.platform.accounts import Role
from delphi.platform.audit import audit_log
from delphi.platform.clock import FixedClock
from delphi.platform.db import make_session_factory
from delphi.platform.jobs import (
    JobContext,
    JobQueue,
    JobRegistry,
    JobStatus,
    JobType,
    QueueConfig,
    enqueue,
)
from delphi.platform.locks import (
    CAMPAIGN_RECOMPUTE_LOCK_KEY,
    CHASE_WRITE_LOCK_KEY,
    DEMO_RESET_LOCK_KEY,
    KB_LIFECYCLE_LOCK_KEY,
    PROBE_YIELD_LOCK_KEY,
)
from delphi.platform.scheduler import SIM_TICK_EVERY
from delphi.platform.tables import jobs
from delphi.platform.worker import run_job
from delphi.sim.bank import accounts, ledger_entries, payments, sim_schedule
from delphi.sim.catalog import datasets
from delphi.sim.delivery import deliver_labels
from delphi.sim.jobs import register_sim_jobs
from delphi.sim.reset import CASCADED_TABLES, KEPT_TABLES, RESET_TABLES, register_reset_job
from delphi.sim.stories import DemoStoryJob, StoryCancelledError
from delphi.sim.tick import advance_transfers
from delphi.sim.truth import label_schedule

from ._db import OWN_DATABASE, engine_as, pending_on_advisory_lock, upgrade
from .test_demo_story import (
    MAX_TICKS,
    WORKER,
    Bank,
    _client,
    _decided,
    _key,
    _run_story,
    _worker,
)
from .test_demo_story_s3 import UNUSED, run_s3
from .test_guardian_active import ARJUN_PRIOR, story_prior


class RunningClock(FixedClock):
    """The system clock, which a test can also move forward (the customer's answering time,
    the minutes between demo steps)."""

    def __init__(self) -> None:
        super().__init__(datetime.now(UTC))
        self._offset = timedelta(0)

    def now(self) -> datetime:
        return datetime.now(UTC) + self._offset

    def advance(self, delta: timedelta) -> None:
        if delta < timedelta(0):
            raise ValueError("time does not run backwards")
        self._offset += delta


@pytest.fixture
def seeded(create_database: Callable[[], str], kb: KnowledgeBase) -> Iterator[Bank]:
    """The story tests' seeded bank, on the running clock: the seed's marker is the clock's
    time, read inside the seed's transaction, so rows the database stamps (`created_at`
    defaults to now()) are never newer than it, as in production."""
    url = create_database()
    upgrade(url)
    owner, sim, app = engine_as(url), engine_as(url, "delphi_sim"), engine_as(url, "delphi_app")
    clock = RunningClock()
    with make_session_factory(owner).begin() as s:
        assert ensure_kb_v1(s, clock, kb) is not None
    sessions = make_session_factory(app)
    queue = JobQueue(sessions, clock, QueueConfig())
    registry = JobRegistry()
    register_sim_jobs(registry, sim_engine=sim, clock=clock, kb=kb)
    with sessions.begin() as s:
        enqueue(
            s,
            clock,
            JobType.GENERATE_DATASET,
            idempotency_key="seed",
            params={"profile": "test", "personas": True},
        )
    job = queue.claim(WORKER, frozenset({JobType.GENERATE_DATASET}))
    assert job is not None
    run_job(queue, registry, job, WORKER)
    yield Bank(url, owner, sim, app, sessions, clock, queue)
    for engine in (owner, sim, app):
        engine.dispose()


RESET = "/api/v1/admin/demo/reset"
STORIES = "/api/v1/admin/demo/scenarios"
SESSIONS = "/api/v1/guardian/sessions"
SCHEMAS = ("bank", "delphi", "sim_truth")
TIMEOUT_S = 60.0


def _table(name: str) -> Any:
    schema, table_name = name.split(".")
    return table(table_name, schema=schema)


def _counts(engine: Engine) -> dict[str, int]:
    with engine.connect() as conn:
        return {
            name: conn.execute(select(func.count()).select_from(_table(name))).scalar_one()
            for name, _ in RESET_TABLES
        }


def _state(seeded: Bank) -> dict[str, Any]:
    """What the reset must give back: every demo table's size, every balance, what the
    schedules have done, and the KB versions' statuses."""
    with seeded.owner.connect() as conn:
        balances = dict(conn.execute(select(accounts.c.id, accounts.c.balance_paise)).all())
        done = conn.execute(
            select(func.count()).where(sim_schedule.c.done_at.is_not(None))
        ).scalar_one()
        delivered = conn.execute(
            select(func.count()).where(label_schedule.c.delivered.is_(True))
        ).scalar_one()
        kbs = dict(conn.execute(select(kb_versions.c.id, kb_versions.c.status)).all())
    return {
        "counts": _counts(seeded.owner),
        "balances": balances,
        "schedule_done": done,
        "labels_delivered": delivered,
        "kb": kbs,
    }


def _reset(seeded: Bank, drop: Any = lambda: 0) -> Any:
    registry = JobRegistry()
    register_reset_job(
        registry, sim_engine=seeded.sim, clock=seeded.clock, timeout_s=TIMEOUT_S, drop_sessions=drop
    )
    with seeded.sessions.begin() as s:
        enqueue(s, seeded.clock, JobType.DEMO_RESET, idempotency_key=str(uuid4()))
    job = seeded.queue.claim(WORKER, frozenset({JobType.DEMO_RESET}))
    assert job is not None
    run_job(seeded.queue, registry, job, WORKER)
    with seeded.sessions() as s:
        return s.execute(select(jobs).where(jobs.c.id == job.id)).mappings().one()


def _demo_happens(seeded: Bank, kb: KnowledgeBase) -> None:
    """After the seed: labels are delivered, a seeded schedule row runs, and a new KB version
    goes ACTIVE (S-2 is played by the caller)."""
    now = seeded.clock.now()
    with seeded.sim.begin() as conn:
        assert (
            deliver_labels(conn, until=now, active_hypotheses=frozenset(kb.hypotheses), now=now) > 0
        )
        pending = conn.execute(
            select(sim_schedule.c.id).where(sim_schedule.c.done_at.is_(None)).limit(1)
        ).scalar_one()
        conn.execute(update(sim_schedule).where(sim_schedule.c.id == pending).values(done_at=now))
    with seeded.sessions.begin() as s:
        s.execute(
            update(kb_versions)
            .where(kb_versions.c.status == KbStatus.ACTIVE.value)
            .values(status=KbStatus.RETIRED.value, retired_at=now)
        )
        insert_version(s, seeded.clock, kb, status=KbStatus.ACTIVE, change_summary="after seed")


def test_every_table_is_reset_or_kept(seeded: Bank) -> None:
    """A new table must say whether the demo reset deletes its rows (docs/14 §10)."""
    with seeded.owner.connect() as conn:
        found = {
            f"{schema}.{name}"
            for schema, name in conn.execute(
                select(column("table_schema"), column("table_name"))
                .select_from(table("tables", schema="information_schema"))
                .where(column("table_schema").in_(SCHEMAS), column("table_type") == "BASE TABLE")
            ).all()
        }
    reset = {name for name, _ in RESET_TABLES}
    assert not reset & KEPT_TABLES
    assert not reset & CASCADED_TABLES
    assert not KEPT_TABLES & CASCADED_TABLES
    assert found == reset | KEPT_TABLES | CASCADED_TABLES


def test_a_chase_operation_and_everything_on_it_is_reset(seeded: Bank) -> None:
    """#113: an operation made after the seed goes, and its candidates, liens and tickets with
    it (ON DELETE CASCADE)."""
    seeded.clock.advance(timedelta(minutes=1))
    now = seeded.clock.now()
    operation, candidate, lien, user = uuid4(), uuid4(), uuid4(), uuid4()
    with seeded.owner.begin() as conn:
        account = conn.execute(select(accounts.c.id).limit(1)).scalar_one()
        conn.execute(
            text(
                "INSERT INTO delphi.users (id, username, display_name, password_hash, role,"
                " disabled, created_at, version) VALUES (:u, 'ivy', 'Ivy', 'x', 'INVESTIGATOR',"
                " false, :t, 1)"
            ),
            {"u": user, "t": now},
        )
        conn.execute(
            text(
                "INSERT INTO delphi.chase_operations (id, source_payment_ids, status, reported_at,"
                " reported_loss_paise, kb_version_id, golden_hour_ends_at, last_traced_at,"
                " metrics, created_at, version) VALUES (:o, ARRAY[:p]::uuid[], 'OPEN', :t,"
                " 100000, 1, :t, :t, '{}', :t, 1)"
            ),
            {"o": operation, "p": uuid4(), "t": now},
        )
        conn.execute(
            text(
                "INSERT INTO delphi.chase_candidates (id, operation_id, account_id, hop,"
                " taint_paise, balance_paise, traced_at) VALUES (:c, :o, :a, 1, 50000, 50000, :t)"
            ),
            {"c": candidate, "o": operation, "a": account, "t": now},
        )
        conn.execute(
            text(
                "INSERT INTO delphi.liens (id, operation_id, candidate_id, account_id, bank_code,"
                " amount_paise, taint_at_approval_paise, status, recorded_reasons, evidence_refs,"
                " approved_by, approved_at) VALUES (:l, :o, :c, :a, 'XBK1', 50000, 50000,"
                " 'TICKET_SENT', 'traced', '[\"x\"]', :u, :t)"
            ),
            {"l": lien, "o": operation, "c": candidate, "a": account, "u": user, "t": now},
        )
        conn.execute(
            text(
                "INSERT INTO delphi.cfcfrms_tickets (id, lien_id, target_bank, status, payload,"
                " sent_at) VALUES (:k, :l, 'XBK1', 'SENT_SIMULATED', '{}', :t)"
            ),
            {"k": uuid4(), "l": lien, "t": now},
        )
    chase = ("chase_operations", "chase_candidates", "liens", "cfcfrms_tickets")

    def counts() -> list[int]:
        with seeded.owner.connect() as conn:
            return [
                conn.execute(
                    select(func.count()).select_from(table(t, schema="delphi"))
                ).scalar_one()
                for t in chase
            ]

    assert counts() == [1, 1, 1, 1]
    seeded.clock.advance(timedelta(minutes=1))
    job = _reset(seeded)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    assert counts() == [0, 0, 0, 0]


def test_the_reset_restores_the_seeded_bank_and_s2_runs_again(
    seeded: Bank, kb: KnowledgeBase
) -> None:
    before = _state(seeded)
    seeded.clock.advance(timedelta(minutes=5))
    guardian, customer = _worker(seeded, kb, story_prior(ARJUN_PRIOR))
    guardian.start()
    try:
        story = _run_story(seeded, guardian, customer, story="S2", mode="autoplay")
        assert story["status"] == JobStatus.SUCCEEDED, story["error"]
        assert _decided(seeded, UUID(story["result"]["session_id"]))["decision"] == "RELEASE"
        _demo_happens(seeded, kb)
        assert _state(seeded) != before

        seeded.clock.advance(timedelta(minutes=1))
        job = _reset(seeded, guardian.abandon)
        assert job["status"] == JobStatus.SUCCEEDED, job["error"]
        result = job["result"]
        assert _state(seeded) == before
        assert result["kb_v1_reactivated"] is True and result["restart_needed"] is True
        assert result["deleted"]["bank.payments"] == 1
        assert result["deleted"]["delphi.guardian_sessions"] == 1
        assert result["deleted"]["bank.devices"] == 1  # Arjun's new phone
        assert result["accounts_restored"] >= 1 and result["schedule_rows_due_again"] == 1
        assert result["labels_undelivered"] > 0
        with seeded.owner.connect() as conn:
            audited = conn.execute(
                select(audit_log.c.actor_type, audit_log.c.payload).where(
                    audit_log.c.action == "DEMO_RESET"
                )
            ).one()
        assert audited.actor_type == "JOB" and audited.payload["deleted"] == result["deleted"]

        seeded.clock.advance(timedelta(minutes=1))
        again = _run_story(seeded, guardian, customer, story="S2", mode="autoplay")
        assert again["status"] == JobStatus.SUCCEEDED, again["error"]
        assert _decided(seeded, UUID(again["result"]["session_id"]))["decision"] == "RELEASE"
    finally:
        guardian.stop()


def test_live_transfers_due_before_the_seed_are_reset_too(seeded: Bank) -> None:
    """#114: SIM_TICK executes mule transfers that fell due before the seed finished. Their
    payments are created after the marker, but their ledger entries carry the due time, so the
    reset must delete those entries with their payments and restore the balances."""
    before = _state(seeded)
    seeded.clock.advance(timedelta(minutes=1))
    with seeded.sim.begin() as conn:
        moved = advance_transfers(conn, seeded.clock, held=lambda _conn, _ids: {})
    executed = [m.schedule_id for m in moved if m.moved_paise > 0]
    assert executed
    with seeded.owner.connect() as conn:
        marker = conn.execute(select(datasets.c.seed_completed_at)).scalar_one()
        stamped_before = conn.execute(
            select(func.count())
            .select_from(ledger_entries)
            .where(ledger_entries.c.at <= marker, ledger_entries.c.payment_id.in_(executed))
        ).scalar_one()
    assert stamped_before > 0  # the case that broke the reset
    assert _state(seeded) != before

    seeded.clock.advance(timedelta(minutes=1))
    job = _reset(seeded)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    assert _state(seeded) == before
    assert job["result"]["schedule_rows_due_again"] == len(moved)


def test_the_reset_removes_s3_and_s3_runs_again(seeded: Bank) -> None:
    """#116: S-3's payments (executed before the marker when run within 10 minutes of the seed),
    their truth, Ring-7's transfers (moved or not) and the complaint all go; balances come back."""
    before = _state(seeded)
    seeded.clock.advance(timedelta(minutes=5))
    story = run_s3(seeded)
    assert story["status"] == JobStatus.SUCCEEDED, story["error"]
    assert _state(seeded) != before

    seeded.clock.advance(timedelta(minutes=1))
    job = _reset(seeded)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    assert _state(seeded) == before
    deleted = job["result"]["deleted"]
    assert deleted["bank.complaints"] == 1
    assert deleted["bank.sim_schedule"] == story["result"]["transfers_scheduled"]
    assert deleted["bank.payments"] >= len(story["result"]["payment_ids"])

    seeded.clock.advance(timedelta(minutes=1))
    again = run_s3(seeded)
    assert again["status"] == JobStatus.SUCCEEDED, again["error"]


def test_the_reset_drops_the_worker_sessions_it_deletes(seeded: Bank, kb: KnowledgeBase) -> None:
    """A session still waiting for its simulated customer is dropped before the delete, so no
    task is left driving a deleted session."""
    seeded.clock.advance(timedelta(minutes=5))

    async def never(_seconds: float) -> None:  # the customer never answers
        await __import__("asyncio").Event().wait()

    guardian, customer = _worker(seeded, kb, story_prior(ARJUN_PRIOR))
    guardian.channel._wait = never  # type: ignore[assignment]
    guardian.start()
    try:
        story = _run_story(seeded, guardian, customer, story="S2", mode="autoplay")
        session_id = UUID(story["result"]["session_id"])
        job = _reset(seeded, guardian.abandon)
        assert job["status"] == JobStatus.SUCCEEDED, job["error"]
        assert job["result"]["worker_sessions_dropped"] == 1
        assert guardian.runner.task(session_id) is None
    finally:
        guardian.stop()


def test_a_second_reset_at_once_skips(seeded: Bank) -> None:
    with seeded.owner.connect() as holder, holder.begin():
        holder.execute(select(func.pg_advisory_xact_lock(DEMO_RESET_LOCK_KEY)))
        job = _reset(seeded)
    assert job["status"] == JobStatus.SUCCEEDED
    assert job["result"] == {"skipped": "another demo reset is running"}


def test_kb_v1_loaded_after_the_seed_is_kept_and_active_again(
    seeded: Bank, kb: KnowledgeBase
) -> None:
    """#505: a database whose KB was loaded again after the seed holds a KB v1 newer than the
    marker, under another id. The reset keeps it and makes it ACTIVE, not "KB v1 is missing"."""
    with seeded.sessions.begin() as s:
        seed_done = s.execute(select(datasets.c.seed_completed_at)).scalar_one()
        s.execute(update(kb_versions).values(status=KbStatus.RETIRED.value))
        v1 = s.execute(select(func.min(kb_versions.c.id))).scalar_one()
        # As on a database whose KB v1 row was written after the seed: newer than the marker.
        s.execute(
            update(kb_versions)
            .where(kb_versions.c.id == v1)
            .values(created_at=seed_done + timedelta(days=5))
        )
    seeded.clock.advance(timedelta(days=6))
    with seeded.sessions.begin() as s:
        later = insert_version(s, seeded.clock, kb, status=KbStatus.ACTIVE, change_summary="later")
    job = _reset(seeded)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    with seeded.owner.connect() as conn:
        kbs = dict(conn.execute(select(kb_versions.c.id, kb_versions.c.status)).all())
    assert kbs == {v1: KbStatus.ACTIVE.value}
    assert later not in kbs


def test_a_kept_variant_batched_after_the_seed_is_unbatched(
    seeded: Bank, kb: KnowledgeBase
) -> None:
    """#307 review: a variant approved before the seed and batched into a KB version after it
    keeps its row, but no longer points at the version the reset deletes."""
    with seeded.owner.connect() as conn:
        marker = conn.execute(select(datasets.c.seed_completed_at)).scalar_one()
    variant = uuid4()
    with seeded.owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO delphi.question_variants (id, probe_key, language, text, options,"
                " status, generated_by, reviewed_at, created_at) VALUES (:id, 'PURPOSE_QUESTION',"
                " 'te', 'A Telugu wording', '[]'::jsonb, 'APPROVED', 'HUMAN', :at, :at)"
            ),
            {"id": variant, "at": marker - timedelta(hours=1)},
        )
    seeded.clock.advance(timedelta(minutes=1))
    with seeded.sessions.begin() as s:
        batched = insert_version(
            s, seeded.clock, kb, status=KbStatus.CANDIDATE, change_summary="batch"
        )
        s.execute(
            text("UPDATE delphi.question_variants SET included_in_kb_version = :v WHERE id = :id"),
            {"v": batched, "id": variant},
        )
    job = _reset(seeded)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    with seeded.owner.connect() as conn:
        kept = conn.execute(
            text(
                "SELECT status, included_in_kb_version FROM delphi.question_variants WHERE id = :id"
            ),
            {"id": variant},
        ).one()
        gone = conn.execute(select(kb_versions.c.id).where(kb_versions.c.id == batched)).first()
    assert tuple(kept) == ("APPROVED", None) and gone is None


def test_a_campaign_recompute_in_flight_finishes_before_the_reset(seeded: Bank) -> None:
    """#288 review: the reset waits on lock 53 before its table locks, so it can't deadlock
    with a recompute that writes case_entities then campaigns."""
    holder = seeded.owner.connect()
    tx = holder.begin()
    holder.execute(select(func.pg_advisory_xact_lock(CAMPAIGN_RECOMPUTE_LOCK_KEY)))
    done: list[Any] = []
    reset = threading.Thread(target=lambda: done.append(_reset(seeded)))
    reset.start()
    try:
        reset.join(timeout=2)
        assert reset.is_alive()  # waiting on the recompute's lock
        with seeded.owner.connect() as conn:
            # It holds no table lock yet, so the recompute can still write.
            taken = conn.execute(
                text(
                    f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE} AND locktype = 'relation'"
                    " AND mode = 'ExclusiveLock' AND relation = 'delphi.campaigns'::regclass"
                )
            ).scalar_one()
        assert taken == 0
        tx.commit()
    finally:
        holder.close()
        reset.join(timeout=TIMEOUT_S)
    job = done[0]
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]


def test_a_probe_yield_refresh_in_flight_finishes_before_the_reset(seeded: Bank) -> None:
    """#388 review: the reset waits on lock 64 before its table locks, so a refresh that read
    the runs before the reset can't write their aggregates after it."""
    holder = seeded.owner.connect()
    tx = holder.begin()
    holder.execute(select(func.pg_advisory_xact_lock(PROBE_YIELD_LOCK_KEY)))
    done: list[Any] = []
    reset = threading.Thread(target=lambda: done.append(_reset(seeded)))
    reset.start()
    try:
        reset.join(timeout=2)
        assert reset.is_alive()  # waiting on the refresh's lock
        with seeded.owner.connect() as conn:
            # It holds no table lock yet, so the refresh can still write its rows.
            taken = conn.execute(
                text(
                    f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE} AND locktype = 'relation'"
                    " AND mode = 'ExclusiveLock'"
                    " AND relation = 'delphi.probe_yield_daily'::regclass"
                )
            ).scalar_one()
        assert taken == 0
        tx.commit()
    finally:
        holder.close()
        reset.join(timeout=TIMEOUT_S)
    job = done[0]
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]


def test_a_chase_write_in_flight_finishes_before_the_reset(seeded: Bank) -> None:
    """#393 (#437 review): a chase create locks `chase_operations`, then `chase_flows`; the
    reset takes its table locks in name order, `chase_flows` first. A reset that starts between
    the two waits on the write's shared lock 66 instead, holding no table lock, so the write
    finishes and no deadlock aborts either."""
    holder = seeded.owner.connect()
    tx = holder.begin()
    holder.execute(select(func.pg_advisory_xact_lock_shared(CHASE_WRITE_LOCK_KEY)))
    holder.execute(text("LOCK TABLE delphi.chase_operations IN ROW EXCLUSIVE MODE"))  # its insert
    done: list[Any] = []
    reset = threading.Thread(target=lambda: done.append(_reset(seeded)))
    reset.start()
    try:
        # Waiting on the write's lock, not merely not done yet.
        assert pending_on_advisory_lock(seeded.owner, CHASE_WRITE_LOCK_KEY, "ExclusiveLock")
        with seeded.owner.connect() as conn:
            taken = conn.execute(
                text(
                    f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE} AND locktype = 'relation'"
                    " AND mode = 'ExclusiveLock' AND relation = 'delphi.chase_flows'::regclass"
                )
            ).scalar_one()
        assert taken == 0
        # The write's graph rebuild: it gets chase_flows, which the reset hasn't taken.
        holder.execute(text("LOCK TABLE delphi.chase_flows IN ROW EXCLUSIVE MODE"))
        tx.commit()
    finally:
        holder.close()
        reset.join(timeout=TIMEOUT_S)
    job = done[0]
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]


def test_children_are_deleted_before_their_parents(seeded: Bank) -> None:
    """Each foreign key between reset tables points from a table deleted earlier to one
    deleted later, unless it is deferrable or cascades (docs/17)."""
    order = {name: i for i, (name, _) in enumerate(RESET_TABLES)}
    with seeded.owner.connect() as conn:
        keys = conn.execute(
            text(
                "SELECT conrelid::regclass::text, confrelid::regclass::text,"
                " condeferrable, confdeltype::text FROM pg_constraint WHERE contype = 'f'"
            )
        ).all()
    wrong = [
        (child, parent)
        for child, parent, deferrable, on_delete in keys
        if child in order
        and parent in order
        and child != parent
        and not deferrable
        and on_delete != "c"
        and order[child] > order[parent]
    ]
    assert wrong == []


def test_a_payment_racing_the_reset_waits_and_is_reset_too(seeded: Bank) -> None:
    """A write in flight when the reset starts (a payment executing: its ledger entry and the
    balance it moves) holds the reset until it commits, and the reset then undoes it as well,
    so the balance and the ledger never disagree."""
    before = _state(seeded)
    seeded.clock.advance(timedelta(minutes=5))
    with seeded.owner.connect() as conn:
        account, payment = conn.execute(
            select(ledger_entries.c.account_id, ledger_entries.c.payment_id).limit(1)
        ).one()
    writer = seeded.owner.connect()
    tx = writer.begin()
    writer.execute(
        update(accounts)
        .where(accounts.c.id == account)
        .values(balance_paise=accounts.c.balance_paise - 100)
    )
    writer.execute(
        ledger_entries.insert().values(
            account_id=account,
            payment_id=payment,
            delta_paise=-100,
            balance_after_paise=0,
            at=seeded.clock.now(),
        )
    )
    done: list[Any] = []
    reset = threading.Thread(target=lambda: done.append(_reset(seeded)))
    reset.start()
    try:
        reset.join(timeout=2)
        assert reset.is_alive()  # waiting on the writer's tables
        tx.commit()
    finally:
        writer.close()
        reset.join(timeout=TIMEOUT_S)
    job = done[0]
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    assert job["result"]["deleted"]["bank.ledger_entries"] == 1
    assert _state(seeded) == before


# ---------------------------------------------------------------- the endpoint


class FakeRunner:
    async def resume_all(self) -> list[UUID]:
        return []

    async def shutdown(self) -> int:
        return 0


class FakeLive:
    """The api's runner slot, counting how often the endpoint drops its sessions."""

    def __init__(self) -> None:
        self.abandoned = 0
        self.runner = FakeRunner()

    async def abandon(self) -> int:
        self.abandoned += 1
        return 0


def test_the_endpoint_is_admin_only_and_needs_the_simulation(seeded: Bank) -> None:
    with _client(seeded, Role.INVESTIGATOR, simulation_enabled=True) as client:
        assert client.post(RESET, headers=_key()).status_code == 403
    with _client(seeded, Role.ADMIN) as client:  # DELPHI_SIMULATION_ENABLED off
        off = client.post(RESET, headers=_key())
        assert off.status_code == 503 and off.json()["code"] == "NOT_INITIALISED"
        assert client.post(RESET).status_code == 422  # no Idempotency-Key


def test_the_endpoint_queues_one_reset_and_drops_the_live_sessions(seeded: Bank) -> None:
    live = FakeLive()
    with _client(seeded, Role.ADMIN, live=live, simulation_enabled=True) as client:
        key = _key()
        queued = client.post(RESET, headers=key)
        assert queued.status_code == 202, queued.text
        job = queued.json()
        assert (job["type"], job["status"]) == ("DEMO_RESET", "QUEUED")
        assert live.abandoned == 1
        replay = client.post(RESET, headers=key)
        assert replay.json()["id"] == job["id"] and live.abandoned == 1
        busy = client.post(RESET, headers=_key())
        assert busy.status_code == 409 and busy.json()["code"] == "JOB_ALREADY_RUNNING"


def test_the_endpoint_needs_a_dataset(seeded: Bank) -> None:
    with seeded.owner.begin() as conn:  # an empty bank: no dataset yet
        conn.execute(text("DELETE FROM sim_truth.persona_manifests"))
        conn.execute(text("DELETE FROM delphi.datasets"))
    with _client(seeded, Role.ADMIN, live=FakeLive(), simulation_enabled=True) as client:
        refused = client.post(RESET, headers=_key())
    assert refused.status_code == 409 and refused.json()["code"] == "INVALID_STATE_TRANSITION"


def test_payments_and_stories_are_refused_while_a_reset_is_pending(
    seeded: Bank, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing new starts between the reset's request and its job: it would race the deletes."""
    monkeypatch.setattr(demo_router, "require_initialised", lambda _request: None)
    with seeded.sessions.begin() as s:
        enqueue(s, seeded.clock, JobType.DEMO_RESET, idempotency_key=str(uuid4()))
    payment = {
        "payer_account_id": str(uuid4()),
        "payee_account_id": str(uuid4()),
        "amount_paise": 100,
        "channel": "UPI_PUSH",
        "device_id": str(uuid4()),
    }
    with _client(seeded, Role.ADMIN, live=FakeLive(), simulation_enabled=True) as client:
        story = client.post(f"{STORIES}/S2/run", json={"mode": "autoplay"}, headers=_key())
        paid = client.post(SESSIONS, json={"payment": payment}, headers=_key())
    for refused in (story, paid):
        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "INVALID_STATE_TRANSITION"
        assert "demo reset is in progress" in refused.json()["detail"]


def test_the_daily_probe_yields_go_from_the_markers_day_on(seeded: Bank) -> None:
    """#356: `probe_yield_daily` is keyed by a UTC day, and the marker's day may hold yields of
    runs after the marker, so it goes too; the next PROBE_YIELD_DAILY rebuilds it."""
    with seeded.owner.connect() as conn:
        marker = conn.execute(select(datasets.c.seed_completed_at)).scalar_one()
    day = marker.astimezone(UTC).date()
    with seeded.owner.begin() as conn:
        for d in (day - timedelta(days=1), day, day + timedelta(days=1)):
            conn.execute(
                text(
                    "INSERT INTO delphi.probe_yield_daily (source_key, day, n,"
                    " mean_info_yield_bits) VALUES ('CALL_STATUS', :d, 3, 0.5)"
                ),
                {"d": d},
            )
    job = _reset(seeded)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    with seeded.owner.connect() as conn:
        kept = conn.execute(text("SELECT day FROM delphi.probe_yield_daily")).scalars().all()
        # #388 review: the reset queues a refresh, so the gauge doesn't stay stale for a day.
        refresh = conn.execute(
            text(
                "SELECT id, status FROM delphi.jobs"
                " WHERE type = 'PROBE_YIELD_DAILY' AND idempotency_key = :k"
            ),
            {"k": f"PROBE_YIELD_DAILY:after-reset:{job['id']}"},
        ).one()
    assert kept == [day - timedelta(days=1)]
    assert refresh.status == JobStatus.QUEUED
    assert job["result"]["probe_yield_refresh_job"] == str(refresh.id)


def test_a_tick_redone_after_a_reset_makes_no_payments(seeded: Bank, kb: KnowledgeBase) -> None:
    """#385: a reset deletes what a tick made but not its job. Redone after the reset, the tick
    makes nothing, instead of replaying traffic from before the reset into the reset bank; a
    tick queued after the reset makes its payments as usual."""
    registry = JobRegistry()
    register_sim_jobs(
        registry,
        sim_engine=seeded.sim,
        clock=seeded.clock,
        kb=kb,
        held=lambda conn, ids: {},
        background_submit=lambda payment_id: payment_id,
    )
    traffic = registry.handlers[JobType.SIM_TICK].background
    assert traffic is not None

    def tick() -> tuple[UUID, list[UUID]]:
        for _ in range(MAX_TICKS):
            seeded.clock.advance(SIM_TICK_EVERY)
            with seeded.sessions.begin() as s:
                job = enqueue(s, seeded.clock, JobType.SIM_TICK, idempotency_key=str(uuid4()))
            with seeded.sim.begin() as conn:
                made = traffic.make(conn, job.job_id, seeded.clock)
            if made:
                return job.job_id, made
        raise AssertionError(f"no tick in {MAX_TICKS} made a background payment")

    def in_bank(ids: list[UUID]) -> int:
        with seeded.sim.connect() as conn:
            return int(
                conn.execute(
                    select(func.count()).select_from(payments).where(payments.c.id.in_(ids))
                ).scalar_one()
            )

    def redo(job_id: UUID) -> list[UUID]:
        with seeded.sim.begin() as conn:
            return traffic.make(conn, job_id, seeded.clock)

    job_id, made = tick()
    assert redo(job_id) == made  # redone after it committed: the same payments, found
    seeded.clock.advance(timedelta(seconds=1))
    assert _reset(seeded)["status"] == JobStatus.SUCCEEDED
    assert in_bank(made) == 0
    assert redo(job_id) == []
    assert in_bank(made) == 0
    _, after = tick()  # queued after the reset
    assert in_bank(after) == len(after) > 0


@pytest.mark.parametrize("version_kept", [False, True])
def test_a_kept_draft_in_shadow_goes_back_to_backtested(
    seeded: Bank, kb: KnowledgeBase, version_kept: bool
) -> None:
    """#352: the reset deletes or retires every version but v1, so a kept draft IN_SHADOW goes
    back to BACKTESTED without its shadow version: it is never left in shadow on a version that
    is not SHADOW, and a deleted version does not break its foreign key."""
    with seeded.owner.connect() as conn:
        marker = conn.execute(select(datasets.c.seed_completed_at)).scalar_one()
    seeded.clock.advance(timedelta(minutes=1))
    with seeded.sessions.begin() as s:
        version = insert_version(
            s, seeded.clock, kb, status=KbStatus.SHADOW, change_summary="a draft's shadow"
        )
    draft = uuid4()
    before = marker - timedelta(hours=1)
    with seeded.owner.begin() as conn:
        if version_kept:  # shadowed before the seed: the reset keeps the version and retires it
            conn.execute(
                update(kb_versions).where(kb_versions.c.id == version).values(created_at=before)
            )
        conn.execute(
            text(
                "INSERT INTO delphi.typology_drafts (id, status, revision, spec,"
                " backtest_report, backtested_revision, shadow_kb_version_id, created_at,"
                " updated_at, version) VALUES (:id, 'IN_SHADOW', 1, '{\"name\": \"x\"}'::jsonb,"
                " '{\"kb_version_id\": 1}'::jsonb, 1, :v, :at, :at, 3)"
            ),
            {"id": draft, "v": version, "at": before},
        )
    job = _reset(seeded)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    assert job["result"]["drafts_returned_from_shadow"] == 1
    with seeded.owner.connect() as conn:
        row = conn.execute(
            text(
                "SELECT status, shadow_kb_version_id, version FROM delphi.typology_drafts"
                " WHERE id = :id"
            ),
            {"id": draft},
        ).one()
        status = conn.execute(
            select(kb_versions.c.status).where(kb_versions.c.id == version)
        ).scalar_one_or_none()
    assert tuple(row) == ("BACKTESTED", None, 4)
    assert status == (KbStatus.RETIRED.value if version_kept else None)


def test_a_draft_lifecycle_change_in_flight_finishes_before_the_reset(seeded: Bank) -> None:
    """#352: a draft's shadow, rebase, promotion or rejection locks the draft row, then writes
    kb_versions; the reset takes its table locks in name order, kb_versions first. A reset that
    starts between the two waits on the lifecycle lock instead, holding no table lock, so the
    change finishes and no deadlock aborts either."""
    holder = seeded.owner.connect()
    tx = holder.begin()
    holder.execute(select(func.pg_advisory_xact_lock(KB_LIFECYCLE_LOCK_KEY)))
    holder.execute(text("LOCK TABLE delphi.typology_drafts IN ROW EXCLUSIVE MODE"))  # its row
    done: list[Any] = []
    reset = threading.Thread(target=lambda: done.append(_reset(seeded)))
    reset.start()
    try:
        assert pending_on_advisory_lock(seeded.owner, KB_LIFECYCLE_LOCK_KEY, "ExclusiveLock")
        with seeded.owner.connect() as conn:
            taken = conn.execute(
                text(
                    f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE} AND locktype = 'relation'"
                    " AND mode = 'ExclusiveLock' AND relation = 'delphi.kb_versions'::regclass"
                )
            ).scalar_one()
        assert taken == 0
        # The change's KB write: it gets kb_versions, which the reset hasn't taken.
        holder.execute(text("LOCK TABLE delphi.kb_versions IN ROW EXCLUSIVE MODE"))
        tx.commit()
    finally:
        holder.close()
        reset.join(timeout=TIMEOUT_S)
    job = done[0]
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]


def test_s3_is_refused_until_a_reset_then_runs_again(
    seeded: Bank, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#401: once per seed, at the api. A second S3 is 409 while the first's payments are in
    the bank or its job is still in flight; the reset lifts it."""
    monkeypatch.setattr(demo_router, "require_initialised", lambda _request: None)
    seeded.clock.advance(timedelta(minutes=5))
    first = run_s3(seeded)
    assert first["status"] == JobStatus.SUCCEEDED, first["error"]
    with _client(seeded, Role.ADMIN, live=FakeLive(), simulation_enabled=True) as client:
        again = client.post(f"{STORIES}/S3/run", json={"mode": "autoplay"}, headers=_key())
        assert again.status_code == 409, again.text
        assert again.json()["code"] == "INVALID_STATE_TRANSITION"
        assert "once per seed" in again.json()["detail"]
        # Other stories are not once per seed.
        s2 = client.post(f"{STORIES}/S2/run", json={"mode": "autoplay"}, headers=_key())
        assert s2.status_code == 202, s2.text
    seeded.clock.advance(timedelta(minutes=1))
    reset = _reset(seeded)
    assert reset["status"] == JobStatus.SUCCEEDED, reset["error"]
    with _client(seeded, Role.ADMIN, live=FakeLive(), simulation_enabled=True) as client:
        queued = client.post(f"{STORIES}/S3/run", json={"mode": "autoplay"}, headers=_key())
        assert queued.status_code == 202, queued.text
        # Still queued: a second request is refused before the worker ever sees it.
        busy = client.post(f"{STORIES}/S3/run", json={"mode": "autoplay"}, headers=_key())
        assert busy.status_code == 409, busy.text
        assert queued.json()["id"] in busy.json()["detail"]


def test_the_reset_cancels_story_jobs_so_no_retry_replays_s3(seeded: Bank) -> None:
    """#401: S-3 committed but its worker stopped before acknowledging, so the job is still in
    flight. The reset deletes its rows and cancels the job: the retry writes nothing."""
    handler = DemoStoryJob(
        sim_engine=seeded.sim,
        clock=seeded.clock,
        customer=UNUSED,
        submit=UNUSED,
        held=placed_lien_totals,
    )
    before = _state(seeded)
    seeded.clock.advance(timedelta(minutes=5))
    with seeded.sessions.begin() as s:
        queued = enqueue(
            s,
            seeded.clock,
            JobType.DEMO_STORY,
            idempotency_key=str(uuid4()),
            params={"story": "S3", "mode": "autoplay"},
        )
    job = seeded.queue.claim(WORKER, frozenset({JobType.DEMO_STORY}))
    assert job is not None and job.id == queued.job_id
    ctx = JobContext(job=job, queue=seeded.queue, worker_id=WORKER)
    handler(ctx)  # committed; the acknowledgement never comes

    seeded.clock.advance(timedelta(minutes=1))
    reset = _reset(seeded)
    assert reset["status"] == JobStatus.SUCCEEDED, reset["error"]
    assert reset["result"]["story_jobs_cancelled"] == [str(job.id)]
    assert _state(seeded) == before
    with seeded.sessions() as s:
        status = s.execute(select(jobs.c.status).where(jobs.c.id == job.id)).scalar_one()
    assert status == JobStatus.CANCELLED

    with pytest.raises(StoryCancelledError):
        handler(ctx)  # the retry
    assert _state(seeded) == before
    assert seeded.queue.succeed(job, WORKER, {}) is False  # its lease went with the cancel
