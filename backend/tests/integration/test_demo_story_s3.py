"""Story S-3, the money already left (docs/14 §6, §10, docs/10 §1, #116), on a real database
seeded with the `test` profile and its personas: Ravi's released payments to Ring-7, the ring's
onward transfers, and the complaint at T. No chase starts: an investigator starts it."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any
from uuid import UUID, uuid4, uuid5

import pytest
from sqlalchemy import func, select

from delphi.chase.api import (
    TracedOnly,
    chase_operations,
    create_operation,
    list_complaints,
    placed_lien_totals,
)
from delphi.platform.jobs import Job, JobContext, JobRegistry, JobStatus, JobType, enqueue
from delphi.platform.locks import SIM_TICK_LOCK_KEY
from delphi.platform.tables import jobs
from delphi.platform.worker import run_job
from delphi.sim import stories
from delphi.sim.bank import accounts, complaints, ledger_entries, payments, sim_schedule
from delphi.sim.forwarding import CASH_OUT, Forwarder
from delphi.sim.generator_config import load_generator_config
from delphi.sim.payments import cancel_payment
from delphi.sim.persona_config import load_persona_config
from delphi.sim.personas import PersonaManifest, load_manifest
from delphi.sim.phone import PaymentRequest, initiate_payment
from delphi.sim.stories import STORY_ID_NAMESPACE, DemoStoryJob, register_story_job
from delphi.sim.tick import BATCH, TRANSFER, advance_transfers
from delphi.sim.truth import payment_truth, persona_manifests, schedule_truth

from ._db import pending_on_advisory_lock
from .test_demo_story import WORKER, Bank, seeded  # noqa: F401 - pytest fixture

UNUSED: Any = None  # S-3 asks no Guardian runner and scripts no customer
AMOUNT = 300_000 * 100
SPLIT = 4


def run_s3(bank: Bank, mode: str = "autoplay") -> Any:
    """Queue DEMO_STORY S3 and run it as the worker does; the job row after it."""
    registry = JobRegistry()
    register_story_job(
        registry,
        sim_engine=bank.sim,
        clock=bank.clock,
        customer=UNUSED,
        submit=UNUSED,
        held=placed_lien_totals,
    )
    with bank.sessions.begin() as s:
        queued = enqueue(
            s,
            bank.clock,
            JobType.DEMO_STORY,
            idempotency_key=str(uuid4()),
            params={"story": "S3", "mode": mode},
        )
    job = bank.queue.claim(WORKER, frozenset({JobType.DEMO_STORY}))
    assert job is not None and job.id == queued.job_id
    run_job(bank.queue, registry, job, WORKER)
    with bank.sessions() as s:
        return s.execute(select(jobs).where(jobs.c.id == job.id)).mappings().one()


def _manifest(bank: Bank) -> PersonaManifest:
    with bank.owner.connect() as conn:
        stored = conn.execute(select(persona_manifests.c.manifest)).scalar_one()
    return load_manifest(stored, load_persona_config())


def _balance(bank: Bank, account: UUID) -> int:
    with bank.owner.connect() as conn:
        return int(
            conn.execute(
                select(accounts.c.balance_paise).where(accounts.c.id == account)
            ).scalar_one()
        )


def _entries(bank: Bank, account: UUID) -> list[tuple[Any, ...]]:
    """The account's ledger entries, each with its payment's channel, origin, ends and time."""
    with bank.owner.connect() as conn:
        return [
            tuple(r)
            for r in conn.execute(
                select(
                    ledger_entries.c.id,
                    ledger_entries.c.payment_id,
                    ledger_entries.c.delta_paise,
                    ledger_entries.c.at,
                    payments.c.channel,
                    payments.c.origin,
                    payments.c.payer_account_id,
                    payments.c.payee_account_id,
                )
                .join(payments, payments.c.id == ledger_entries.c.payment_id, isouter=True)
                .where(ledger_entries.c.account_id == account)
            )
        ]


def _assert_story_took_its_amount(
    bank: Bank, account: UUID, seen: list[tuple[Any, ...]], paid: list[UUID], before: int
) -> None:
    """The story's payments took exactly its amount from the account, through the ledger.
    Anything else that moved it is a scheduled transfer that fell due, which the job's catch-up
    executes as a tick would (docs/14 §10); and the balance moved by just what the new entries
    say."""
    old = {e[0] for e in seen}
    new = [e for e in _entries(bank, account) if e[0] not in old]
    assert sum(e[2] for e in new if e[1] in paid) == -AMOUNT
    others = {e[1] for e in new if e[1] not in paid}
    with bank.owner.connect() as conn:
        due = set(
            conn.execute(
                select(sim_schedule.c.id).where(
                    sim_schedule.c.id.in_(others), sim_schedule.c.done_at.is_not(None)
                )
            ).scalars()
        )
    assert others == due
    assert _balance(bank, account) - before == sum(e[2] for e in new)


def _transfers(job_id: UUID, count: int) -> list[UUID]:
    return [uuid5(STORY_ID_NAMESPACE, f"{job_id}:transfer:{n}") for n in range(count)]


def _sizes(bank: Bank) -> dict[str, int]:
    with bank.owner.connect() as conn:
        return {
            t.name: conn.execute(select(func.count()).select_from(t)).scalar_one()
            for t in (payments, ledger_entries, sim_schedule, complaints, payment_truth)
        }


@pytest.mark.parametrize("mode", ["autoplay", "interactive"])
def test_s3_releases_ravis_money_to_ring_7_and_files_the_complaint(
    seeded: Bank,  # noqa: F811
    mode: str,
) -> None:
    manifest = _manifest(seeded)
    ravi = manifest.accounts["RAVI"]
    ring = manifest.rings["RING_7"]
    t0 = seeded.clock.now()
    before = _balance(seeded, ravi)
    seen = _entries(seeded, ravi)
    job = run_s3(seeded, mode)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    result = job["result"]
    assert (result["story"], result["mode"]) == ("S3", mode)
    assert result["customer_id"] == str(manifest.customers["RAVI"])
    paid = [UUID(p) for p in result["payment_ids"]]
    assert len(paid) == SPLIT

    # Ravi's payments: released and executed at T − 10 min, ₹75,000 to each layer-1 account.
    with seeded.owner.connect() as conn:
        rows = conn.execute(select(payments).where(payments.c.id.in_(paid))).mappings().all()
        entries = conn.execute(
            select(ledger_entries).where(ledger_entries.c.payment_id.in_(paid))
        ).all()
        truth = conn.execute(
            select(payment_truth.c.hypothesis_key, payment_truth.c.is_fraud).where(
                payment_truth.c.payment_id.in_(paid)
            )
        ).all()
    assert {r["payee_account_id"] for r in rows} == set(ring[0][:SPLIT])
    for r in rows:
        assert (r["status"], r["origin"], r["channel"]) == ("EXECUTED", "DEMO", "IMPS")
        assert r["payer_account_id"] == ravi and r["amount_paise"] == AMOUNT // SPLIT
        assert r["executed_at"] == t0 - timedelta(minutes=10)
    assert len(entries) == 2 * SPLIT and sum(e.delta_paise for e in entries) == 0
    # Only the story's payments moved Ravi's balance during the job.
    _assert_story_took_its_amount(seeded, ravi, seen, paid, before)
    assert set(truth) == {("APP_INVESTMENT", True)}

    # Ring-7's onward transfers: the due ones have moved, the rest wait for SIM_TICK.
    rows_ids = _transfers(job["id"], result["transfers_scheduled"])
    with seeded.owner.connect() as conn:
        scheduled = conn.execute(select(sim_schedule).where(sim_schedule.c.id.in_(rows_ids))).all()
        moved = dict(
            conn.execute(
                select(payments.c.id, payments.c.amount_paise).where(payments.c.id.in_(rows_ids))
            ).all()
        )
        why = conn.execute(
            select(func.count())
            .select_from(schedule_truth)
            .where(
                schedule_truth.c.schedule_id.in_(rows_ids),
                schedule_truth.c.reason == "MULE_FORWARDING",
            )
        ).scalar_one()
    assert len(scheduled) == len(rows_ids) == why > 0
    due = [r for r in scheduled if r.due_at <= t0]
    later = [r for r in scheduled if r.due_at > t0]
    assert due and later  # some moved before the complaint; the ring is still moving
    assert all(r.kind == "TRANSFER" for r in scheduled)
    assert all(r.done_at is not None for r in due) and all(r.done_at is None for r in later)
    assert {r.id: r.payload["amount_paise"] for r in due} == moved
    ring_accounts = {a for layer in ring for a in layer}
    assert all(UUID(r.payload["payer_account_id"]) in ring_accounts for r in scheduled)

    # The complaint at T, naming the payments; no chase until an investigator starts one.
    with seeded.owner.connect() as conn:
        complaint = conn.execute(
            select(complaints).where(complaints.c.id == UUID(result["complaint_id"]))
        ).one()
        chases = conn.execute(select(func.count()).select_from(chase_operations)).scalar_one()
    assert (complaint.channel, complaint.category) == ("NCRP_1930", "INVESTMENT_SCAM")
    assert complaint.reported_at == t0
    assert complaint.victim_customer_id == manifest.customers["RAVI"]
    assert list(complaint.payment_ids) == paid
    assert set(complaint.counterparty_account_ids) == set(ring[0][:SPLIT])
    assert chases == 0


def test_a_retried_s3_job_writes_nothing_new(seeded: Bank) -> None:  # noqa: F811
    """A retry after a lost lease finds what the first attempt wrote (docs/14 §10)."""
    handler = DemoStoryJob(
        sim_engine=seeded.sim,
        clock=seeded.clock,
        customer=UNUSED,
        submit=UNUSED,
        held=placed_lien_totals,
    )
    with seeded.sessions.begin() as s:
        queued = enqueue(
            s,
            seeded.clock,
            JobType.DEMO_STORY,
            idempotency_key="s3",
            params={"story": "S3", "mode": "autoplay"},
        )
    with seeded.sessions() as s:
        row = s.execute(select(jobs).where(jobs.c.id == queued.job_id)).one()
    ctx = JobContext(job=Job.from_row(row), queue=seeded.queue, worker_id=WORKER)
    first = handler(ctx)
    sizes = _sizes(seeded)
    again = handler(ctx)
    assert again == first
    assert _sizes(seeded) == sizes
    with seeded.owner.connect() as conn:
        assert (
            conn.execute(
                select(func.count()).select_from(payments).where(payments.c.origin == "DEMO")
            ).scalar_one()
            == SPLIT
        )


def test_s3_runs_once_per_seed(seeded: Bank) -> None:  # noqa: F811
    """A second run before a reset is refused and writes nothing: its credits would be dated
    before the first run's onward debits and skew the trace (#395 review)."""
    assert run_s3(seeded)["status"] == JobStatus.SUCCEEDED
    sizes = _sizes(seeded)
    handler = DemoStoryJob(
        sim_engine=seeded.sim,
        clock=seeded.clock,
        customer=UNUSED,
        submit=UNUSED,
        held=placed_lien_totals,
    )
    with seeded.sessions.begin() as s:
        queued = enqueue(
            s,
            seeded.clock,
            JobType.DEMO_STORY,
            idempotency_key="s3-again",
            params={"story": "S3", "mode": "autoplay"},
        )
    with seeded.sessions() as s:
        row = s.execute(select(jobs).where(jobs.c.id == queued.job_id)).one()
    ctx = JobContext(job=Job.from_row(row), queue=seeded.queue, worker_id=WORKER)
    with pytest.raises(ValueError, match="reset the demo first"):
        handler(ctx)
    assert _sizes(seeded) == sizes


def test_a_cancelled_payment_to_the_ring_is_no_earlier_run(seeded: Bank) -> None:  # noqa: F811
    """Only money that moved counts as a run: a payment Ravi cancelled on the phone to a
    Ring-7 account does not stop S-3 (#400 review)."""
    manifest = _manifest(seeded)
    with seeded.owner.begin() as conn:
        cancelled = initiate_payment(
            conn,
            PaymentRequest(
                payer_account_id=manifest.accounts["RAVI"],
                amount_paise=AMOUNT // SPLIT,
                channel="IMPS",
                device_id=manifest.devices["RAVI"][0],
                payee_account_id=manifest.rings["RING_7"][0][0],
            ),
            seeded.clock.now() - timedelta(hours=1),
        )
        cancel_payment(conn, cancelled, seeded.clock.now() - timedelta(minutes=59))
    job = run_s3(seeded)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]


def test_s3s_complaint_is_listed_with_its_chase_once_started(seeded: Bank) -> None:  # noqa: F811
    """docs/10 §8 (#403): the filed complaint is listed for its victim with no chase, until an
    investigator starts one; then it is listed with that operation."""
    job = run_s3(seeded)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    complaint = UUID(job["result"]["complaint_id"])
    ravi = UUID(job["result"]["customer_id"])
    with seeded.sessions() as s:
        [filed] = list_complaints(s, victim_customer_id=ravi, limit=5)
        assert list_complaints(s, victim_customer_id=uuid4(), limit=5) == []
    assert (filed.id, filed.operation_id) == (complaint, None)
    assert len(filed.payment_ids) == SPLIT
    with seeded.sessions.begin() as s:
        operation = create_operation(
            s,
            seeded.clock,
            complaint_id=complaint,
            payment_ids=[],
            created_by=None,
            source=TracedOnly(),
        )
    with seeded.sessions() as s:
        [chased] = list_complaints(s, victim_customer_id=ravi, limit=5)
    assert (chased.id, chased.operation_id) == (complaint, operation)


def test_s3_waits_for_a_tick_in_flight_then_catches_up(seeded: Bank) -> None:  # noqa: F811
    """#401: a tick holding its lock when S-3 starts finishes first; S-3 then runs the catch-up
    itself, instead of committing with the transfers due before T unmoved."""
    holder = seeded.owner.connect()
    tx = holder.begin()
    holder.execute(select(func.pg_advisory_xact_lock(SIM_TICK_LOCK_KEY)))
    done: list[Any] = []
    story = threading.Thread(target=lambda: done.append(run_s3(seeded)))
    story.start()
    try:
        assert pending_on_advisory_lock(seeded.owner, SIM_TICK_LOCK_KEY, "ExclusiveLock")
        tx.commit()
    finally:
        holder.close()
        story.join(timeout=60)
    assert not story.is_alive()
    job = done[0]
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    own = _transfers(job["id"], job["result"]["transfers_scheduled"])
    with seeded.owner.connect() as conn:
        left = conn.execute(
            select(func.count()).where(
                sim_schedule.c.id.in_(own),
                sim_schedule.c.done_at.is_(None),
                sim_schedule.c.due_at <= seeded.clock.now(),
            )
        ).scalar_one()
    assert left == 0


def test_s3_moves_no_cash_out_when_it_commits(seeded: Bank) -> None:  # noqa: F811
    """#481 review: with the shipped config no cash-out of S-3's is due when it commits, so its
    catch-up credits no shared cash-out account. The money reaches cash-out only after a dwell
    at every layer of Ring-7, far longer than the story's 10 minutes, and the draws are the
    seed's (the demo seed's S-3 has no cash-out). When one is due, the next test's rule
    applies; until then an older cash-out queued to the same account stays with the tick."""
    t0 = seeded.clock.now()
    (payer,) = _outside(seeded, 1)
    older = [(uuid4(), a, t0 - timedelta(hours=1)) for a in _cash_out_accounts(seeded)]
    _queue(seeded, payer, older)
    job = run_s3(seeded)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    own = _transfers(job["id"], job["result"]["transfers_scheduled"])
    with seeded.owner.connect() as conn:
        rows = conn.execute(
            select(sim_schedule.c.due_at, sim_schedule.c.payload).where(sim_schedule.c.id.in_(own))
        ).all()
    due = [r for r in rows if r.due_at <= t0]
    assert due  # the catch-up has rows to move
    assert all(r.payload["channel"] != CASH_OUT for r in due)
    with seeded.owner.connect() as conn:
        left = conn.execute(
            select(func.count()).where(
                sim_schedule.c.id.in_([i for i, _, _ in older]), sim_schedule.c.done_at.is_(None)
            )
        ).scalar_one()
    assert left == len(older)  # no credit of the story's to them is due: the tick's (#481)


class _Later:
    """A clock running ``by`` ahead: S-3's catch-up as a slow tick or a custom seed can leave
    it, with cash-outs of its own due (#481 review)."""

    def __init__(self, clock: Any, by: timedelta) -> None:
        self.clock, self.by = clock, by

    def now(self) -> datetime:
        return self.clock.now() + self.by


def _in_time_order(bank: Bank, account: UUID) -> bool:
    """Every stored balance is the one before it plus the entry's own move, in time order."""
    with bank.owner.connect() as conn:
        entries = conn.execute(
            select(ledger_entries.c.delta_paise, ledger_entries.c.balance_after_paise)
            .where(ledger_entries.c.account_id == account)
            .order_by(ledger_entries.c.at, ledger_entries.c.id)
        ).all()
    return all(
        before.balance_after_paise + entry.delta_paise == entry.balance_after_paise
        for before, entry in pairwise(entries)
    )


def _cash_out_accounts(bank: Bank) -> list[UUID]:
    """Each bank's one cash-out account, shared by every ring and by S-3's forwarder."""
    generator = load_generator_config()
    sinks = Forwarder(
        generator, [], {}, seed=generator.profiles["test"].seed, start=bank.clock.now()
    )
    cash_out = [a.id for a in sinks.cash_accounts.values()]
    with bank.owner.connect() as conn:
        assert conn.execute(  # the history's cash-out accounts, the ones S-3 pays into
            select(func.count()).where(accounts.c.id.in_(cash_out))
        ).scalar_one() == len(cash_out)
    return cash_out


def _outside(bank: Bank, n: int) -> list[UUID]:
    """``n`` funded accounts that no row of the story's touches."""
    manifest = _manifest(bank)
    taken = {a for layer in manifest.rings["RING_7"] for a in layer} | {manifest.accounts["RAVI"]}
    taken |= set(_cash_out_accounts(bank))
    with bank.owner.connect() as conn:
        return list(
            conn.execute(
                select(accounts.c.id)
                .where(accounts.c.id.not_in(taken), accounts.c.balance_paise >= 100_000)
                .order_by(accounts.c.id)
                .limit(n)
            ).scalars()
        )


def _queue(bank: Bank, payer: UUID, rows: list[tuple[UUID, UUID, datetime]]) -> None:
    """Older TRANSFER rows of 1 rupee each, (id, payee, due), from ``payer``."""
    t0 = bank.clock.now()
    with bank.owner.begin() as conn:
        conn.execute(
            sim_schedule.insert(),
            [
                {
                    "id": row_id,
                    "due_at": due,
                    "kind": TRANSFER,
                    "payload": {
                        "payer_account_id": str(payer),
                        "payee_account_id": str(payee),
                        "amount_paise": 100,
                        "channel": CASH_OUT,
                    },
                    "created_at": t0 - timedelta(hours=2),
                }
                for row_id, payee, due in rows
            ],
        )


def test_s3_moves_an_older_credit_to_its_cash_out_account_first(
    seeded: Bank,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#481 review: every ring shares one cash-out account per bank. A credit of S-3's that is
    due when it commits moves with every older queued credit to the same account, oldest first,
    so that account's stored balances stay in time order. That holds per account and per due
    credit, so a queued credit between two of the story's moves too; a queued credit later than
    the story's last due credit to that account, or to an account it doesn't credit, stays with
    the tick."""
    t0 = seeded.clock.now()
    cash_out = _cash_out_accounts(seeded)
    payer, elsewhere = _outside(seeded, 2)  # elsewhere: credited by no row of the story's
    minutes = [-60, *range(10, 111, 10)]  # before the story, then between and after its moves
    queued = [(uuid4(), a, t0 + timedelta(minutes=m)) for a in cash_out for m in minutes]
    unrelated = uuid4()
    _queue(seeded, payer, [*queued, (unrelated, elsewhere, t0 - timedelta(hours=1))])
    later = _Later(seeded.clock, timedelta(hours=2))  # S-3's catch-up as a slow one: cash-outs due
    real = stories._catch_up
    monkeypatch.setattr(stories, "_catch_up", lambda conn, _clock, *a: real(conn, later, *a))

    job = run_s3(seeded)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]
    own = _transfers(job["id"], job["result"]["transfers_scheduled"])
    mine = [row_id for row_id, _, _ in queued]
    with seeded.owner.connect() as conn:
        rows = conn.execute(
            select(
                sim_schedule.c.id,
                sim_schedule.c.payload,
                sim_schedule.c.due_at,
                sim_schedule.c.done_at,
            ).where(sim_schedule.c.id.in_([*own, *mine, unrelated]))
        ).all()
    by_id = {r.id: r for r in rows}
    moved = [by_id[i] for i in own if by_id[i].done_at is not None]
    last_credit: dict[UUID, datetime] = {}
    for r in moved:
        payee = UUID(r.payload["payee_account_id"])
        last_credit[payee] = max(r.due_at, last_credit.get(payee, r.due_at))
    assert set(cash_out) & set(last_credit)  # the later clock made a cash-out of S-3's due
    for row_id in mine:  # moved with the story iff due before its last due credit to the account
        r = by_id[row_id]
        before = last_credit.get(UUID(r.payload["payee_account_id"]))
        assert (r.done_at is not None) == (before is not None and r.due_at < before), r.due_at
    first = min(r.due_at for r in moved)
    assert any(by_id[i].done_at and by_id[i].due_at > first for i in mine)  # one between moves
    assert any(by_id[i].done_at is None for i in mine)  # one after the story's last credit
    assert by_id[unrelated].done_at is None  # the rest of the backlog is the tick's
    for account in set(cash_out) & set(last_credit):
        assert _in_time_order(seeded, account)


def test_s3_moves_only_its_own_transfers_and_leaves_a_backlog_to_the_tick(
    seeded: Bank,  # noqa: F811
) -> None:
    """#401 item 4: a backlog older than the story (a stopped worker's), bigger than a tick's
    batch, stays with SIM_TICK. S-3's catch-up moves only its own due transfers, so its
    transaction is bounded by the story's hops, and its own ledger is still complete."""
    manifest = _manifest(seeded)
    taken = {manifest.accounts["RAVI"]} | {a for layer in manifest.rings["RING_7"] for a in layer}
    with seeded.owner.connect() as conn:
        payer, payee = conn.execute(
            select(accounts.c.id)
            .where(accounts.c.id.not_in(taken))
            .order_by(accounts.c.id)
            .limit(2)
        ).scalars()
    t0 = seeded.clock.now()
    backlog = [uuid4() for _ in range(BATCH + 1)]
    with seeded.owner.begin() as conn:
        conn.execute(
            sim_schedule.insert(),
            [
                {
                    "id": row_id,
                    "due_at": t0 - timedelta(hours=1),  # older than the story's payments
                    "kind": TRANSFER,
                    "payload": {
                        "payer_account_id": str(payer),
                        "payee_account_id": str(payee),
                        "amount_paise": 1,
                        "channel": "UPI_PUSH",
                    },
                    "created_at": t0 - timedelta(hours=2),
                }
                for row_id in backlog
            ],
        )

    job = run_s3(seeded)
    assert job["status"] == JobStatus.SUCCEEDED, job["error"]

    def open_rows(ids: list[UUID]) -> int:
        with seeded.owner.connect() as conn:
            return int(
                conn.execute(
                    select(func.count()).where(
                        sim_schedule.c.id.in_(ids), sim_schedule.c.done_at.is_(None)
                    )
                ).scalar_one()
            )

    own = _transfers(job["id"], job["result"]["transfers_scheduled"])
    with seeded.owner.connect() as conn:
        due = list(
            conn.execute(
                select(sim_schedule.c.id).where(
                    sim_schedule.c.id.in_(own), sim_schedule.c.due_at <= t0
                )
            ).scalars()
        )
    assert due and open_rows(due) == 0  # the story's own ledger is complete (item 3)
    assert open_rows(backlog) == len(backlog)  # the backlog is the tick's
    ticks = []  # SIM_TICK step 1, at its batch pace, until it has caught up
    while not ticks or ticks[-1] == BATCH:
        with seeded.owner.begin() as conn:
            ticks.append(len(advance_transfers(conn, seeded.clock, held=placed_lien_totals)))
    assert len(ticks) >= 2 and ticks[0] == BATCH  # more than one tick's worth
    assert open_rows(backlog) == 0
