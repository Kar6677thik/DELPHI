"""The demo reset, `DEMO_RESET` (docs/14 §10, FR-SIM-08, #101): back to the state right after
the seed, so S-1 can run again.

The seed marks its dataset with ``seed_completed_at``; everything the demo did since then is
deleted, in one transaction, children before parents (``RESET_TABLES``, each by its creation
time), and the rows the demo changed are put back:

- account balances lose the deltas of the ledger entries the reset deletes: those after the
  marker, and those of the payments it deletes (a live mule transfer that fell due before the
  marker is created after it, but its ledger entries carry its due time, #114);
- schedule rows done after the marker are not done again;
- labels delivered after the marker are deleted, and their schedule rows are undelivered, so
  ``LABEL_DELIVERY`` delivers them again against the re-activated KB v1 (#159);
- KB v1 is ACTIVE again, and any other version left is RETIRED; a draft left IN_SHADOW goes
  back to BACKTESTED, without its shadow version (#352).

Tables deleted only with a parent (``CASCADED_TABLES``: probe runs, chase candidates, liens and
tickets) are locked too. The platform's own tables (``KEPT_TABLES``: users, jobs, the audit
chain, sensing models …) are not demo data and stay. A test checks every table is in exactly
one of the three lists.

Sessions still running are dropped by both runners (the api's when the reset is asked for,
the worker's here, once this reset holds its lock), so no task drives a session the reset
deletes. `DEMO_STORY` jobs still queued or running are cancelled, so no retry replays a story
into the reset bank; ``STORY_S3_LOCK_KEY`` first, so an S-3 run in flight commits before the
reset deletes it, and one after it sees its job cancelled (#401). The transaction runs under
``DEMO_RESET_LOCK_KEY`` (a second reset at once skips) and
``LABEL_DELIVERY_LOCK_KEY`` (no delivery interleaves) and ``CAMPAIGN_RECOMPUTE_LOCK_KEY`` (the
recompute writes ``case_entities`` then ``campaigns``, the reverse of the reset's table locks,
so the two would deadlock; #288 review) and ``PROBE_YIELD_LOCK_KEY`` (a refresh in flight
finishes first and none starts, so none writes aggregates of deleted runs; #388 review) and
``KB_LIFECYCLE_LOCK_KEY`` (a draft's lifecycle change locks the draft row before writing
``kb_versions``, the reverse of the reset's table locks; #352), with a
statement timeout
(``demo_reset_timeout_s``), and locks every table it writes ``IN EXCLUSIVE MODE`` (reads go on,
writes wait), so no payment, session or case lands between its steps. The deletes are
set-based (`DELETE … WHERE created_at > :marker`): no rows or key lists pass through Python.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, and_, column, func, or_, select, table, text, update
from sqlalchemy.orm import Session, sessionmaker

from delphi.kb.store import KbStatus, kb_versions
from delphi.platform.audit import ActorType, record
from delphi.platform.clock import Clock
from delphi.platform.jobs import JobContext, JobRegistry, JobType, cancel_active, enqueue
from delphi.platform.locks import (
    CAMPAIGN_RECOMPUTE_LOCK_KEY,
    CHASE_WRITE_LOCK_KEY,
    DEMO_RESET_LOCK_KEY,
    KB_LIFECYCLE_LOCK_KEY,
    LABEL_DELIVERY_LOCK_KEY,
    PROBE_YIELD_LOCK_KEY,
    STORY_S3_LOCK_KEY,
)
from delphi.sim.bank import accounts, ledger_entries, payments, sim_schedule
from delphi.sim.catalog import datasets
from delphi.sim.truth import label_schedule

RESET_ACTION = "DEMO_RESET"  # the reset's audit action, written in its transaction
# typology_drafts statuses (delphi.scout.drafts.DraftStatus; the sim does not import the Scout).
_IN_SHADOW = "IN_SHADOW"
_BACKTESTED = "BACKTESTED"
_MS_PER_S = 1000

# The demo's rows, deleted children first: (schema.table, its creation-time column).
RESET_TABLES: tuple[tuple[str, str], ...] = (
    ("delphi.police_alert_drafts", "created_at"),
    # A learning run before its CANDIDATE version (#120); its contributions go with it.
    ("delphi.learning_runs", "created_at"),
    # Rebuilt from probe_runs by PROBE_YIELD_DAILY (#356): a UTC day, so the marker's day goes
    # too, and the next run rebuilds it from the runs the reset kept.
    ("delphi.probe_yield_daily", "day"),
    # A SHADOW version's evaluations (#119) before the version (delete by its own time: a kept
    # version's evaluations of deleted sessions and cases are demo data too).
    ("delphi.shadow_evaluations", "at"),
    # The Scout's (#117): drafts before their clusters, clusters before their runs.
    ("delphi.typology_drafts", "created_at"),
    ("delphi.scout_clusters", "created_at"),
    ("delphi.scout_runs", "started_at"),
    ("delphi.scout_queue_dismissals", "dismissed_at"),
    # Chase (#113): candidates, liens and tickets go with their operation (ON DELETE CASCADE).
    ("delphi.chase_operations", "created_at"),
    ("delphi.trace_events", "at"),
    ("delphi.evidence_records", "created_at"),
    ("delphi.cases", "created_at"),  # its sessions point back at it: DEFERRABLE (docs/17)
    # Derived from the cases (#107); case_entities go with their case (ON DELETE CASCADE).
    ("delphi.campaigns", "created_at"),
    ("delphi.guardian_sessions", "started_at"),  # probe_runs go with them (ON DELETE CASCADE)
    ("delphi.labels", "created_at"),
    ("delphi.review_sweep_failures", "created_at"),
    ("delphi.question_variants", "created_at"),  # points at kb_versions and llm_calls
    ("delphi.kb_versions", "created_at"),
    ("sim_truth.payment_truth", "created_at"),
    ("sim_truth.scenario_instances", "created_at"),
    ("sim_truth.account_truth", "created_at"),
    ("sim_truth.schedule_truth", "created_at"),
    ("sim_truth.label_schedule", "created_at"),
    ("bank.session_telemetry", "created_at"),
    ("bank.ledger_entries", "at"),
    ("bank.login_events", "at"),
    ("bank.payments", "created_at"),
    ("bank.sim_schedule", "created_at"),
    ("bank.payees", "created_at"),
    ("bank.complaints", "created_at"),
    ("bank.crm_events", "at"),
    ("bank.sim_registry_listings", "created_at"),
    ("bank.devices", "created_at"),
    ("bank.accounts", "created_at"),  # account_scores go with them (ON DELETE CASCADE)
    ("bank.customers", "created_at"),
    ("bank.sim_phone_risk", "created_at"),
)
# RESET_TABLES columns that hold a UTC date, not a time: their rows from the marker's day on go.
DAY_COLUMNS: frozenset[str] = frozenset({"day"})
# Demo data deleted with a parent in RESET_TABLES (ON DELETE CASCADE), never by its own time.
CASCADED_TABLES: frozenset[str] = frozenset(
    {
        "delphi.probe_runs",  # with its Guardian session
        "delphi.chase_candidates",  # with its chase operation
        "delphi.chase_flows",  # with its chase operation (#115)
        "delphi.liens",  # with its chase operation (and its candidate)
        "delphi.cfcfrms_tickets",  # with its lien
        "delphi.case_entities",  # with its case (#107)
        "delphi.case_summaries",  # with its case (#530)
        "delphi.learning_contributions",  # with its learning run (#120)
        "delphi.learning_skips",  # with its learning run (#120)
    }
)
# Locked against writers for the reset's transaction: the tables it deletes from, the ones that
# cascade with them, and the ones it updates. In one fixed order, so two lockers never deadlock.
LOCKED_TABLES: tuple[str, ...] = tuple(
    sorted(
        {name for name, _ in RESET_TABLES}
        | CASCADED_TABLES
        | {"bank.accounts", "bank.account_scores"}
    )
)
# Not demo data: the platform's records, the dataset and what was trained on it, and the
# frozen response models.
KEPT_TABLES: frozenset[str] = frozenset(
    {
        "bank.account_scores",  # the mule scorer's, refreshed by MULE_SWEEP
        "delphi.audit_log",  # append-only; the reset is audited in it
        # The campaign recompute's position: cases opened after the reset are after it.
        "delphi.campaign_watermark",
        "delphi.auth_sessions",
        "delphi.datasets",
        "delphi.evaluations",  # runs on the dataset, not demo data (#125)
        "delphi.idempotency_keys",
        "delphi.jobs",
        "delphi.llm_calls",
        "delphi.model_artifacts",
        "delphi.ops_backup_runs",  # the backup job's runs (#528)
        "delphi.outbox_events",
        "delphi.users",
        "sim_truth.persona_manifests",
        "sim_truth.response_overrides",
    }
)


@dataclass(frozen=True, slots=True)
class Marker:
    dataset_id: Any
    seed_completed_at: datetime
    history_end: datetime | None


def _marker(session: Session) -> Marker:
    d = datasets.c
    row = session.execute(
        select(d.id, d.seed_completed_at, d.stats["history_end"].astext).limit(1)
    ).first()
    if row is None or row.seed_completed_at is None:
        raise LookupError("the bank holds no seeded dataset: nothing to reset to")
    ended = datetime.fromisoformat(row[2]) if row[2] else None
    return Marker(row.id, row.seed_completed_at, ended)


def _restore_balances(session: Session, marker: datetime) -> tuple[int, int]:
    """Delete the ledger entries after the marker, and those of the payments created after it,
    and take their deltas back off their accounts, in one statement. Returns (entries deleted,
    accounts restored)."""
    le = ledger_entries.c
    after = or_(
        le.at > marker,
        le.payment_id.in_(select(payments.c.id).where(payments.c.created_at > marker)),
    )
    entries = session.execute(
        select(func.count()).select_from(ledger_entries).where(after)
    ).scalar_one()
    gone = ledger_entries.delete().where(after).returning(le.account_id, le.delta_paise).cte("gone")
    moved = (
        select(gone.c.account_id, func.sum(gone.c.delta_paise).label("delta"))
        .group_by(gone.c.account_id)
        .subquery()
    )
    done = session.execute(
        update(accounts)
        .where(accounts.c.id == moved.c.account_id)
        .values(
            balance_paise=accounts.c.balance_paise - moved.c.delta,
            version=accounts.c.version + 1,
        )
        .add_cte(gone)
    )
    return int(entries), int(done.rowcount)  # type: ignore[attr-defined]


def _lock_tables(session: Session) -> None:
    """EXCLUSIVE: reads go on, writes wait for the reset (or its statement timeout), so no
    payment, session or case lands between its steps."""
    prepare = session.connection().dialect.identifier_preparer
    for name in LOCKED_TABLES:
        schema, table_name = name.split(".")
        quoted = prepare.format_table(table(table_name, schema=schema))
        session.execute(text(f"LOCK TABLE {quoted} IN EXCLUSIVE MODE"))


def _undo_schedule(session: Session, marker: datetime) -> int:
    """Seeded schedule rows done after the marker are due again, as they were after the seed."""
    s = sim_schedule.c
    done = session.execute(
        update(sim_schedule).where(s.created_at <= marker, s.done_at > marker).values(done_at=None)
    )
    return int(done.rowcount)  # type: ignore[attr-defined]


def _undeliver_labels(session: Session, marker: Marker) -> int:
    """The seed delivered the labels due by the history's end (at the marker); any delivered
    since are delivered again by LABEL_DELIVERY."""
    cut = marker.history_end or marker.seed_completed_at
    ls = label_schedule.c
    done = session.execute(
        update(label_schedule)
        .where(ls.delivered.is_(True), ls.due_at > cut, ls.created_at <= marker.seed_completed_at)
        .values(delivered=False)
    )
    return int(done.rowcount)  # type: ignore[attr-defined]


def _kb_v1(session: Session) -> int:
    """KB v1's id: the oldest version, since `delphi migrate` inserts it only into an empty
    table (docs/07 §1). Not a fixed id: a database whose KB was loaded again has another."""
    found = session.execute(select(func.min(kb_versions.c.id))).scalar_one()
    if found is None:
        raise LookupError("KB v1 is missing: run `delphi migrate`")
    return int(found)


def _delete_after(session: Session, marker: datetime, kb_v1: int) -> dict[str, int]:
    # A variant drafted before the seed but batched into a KB version after it is kept, while
    # its version goes: it is approved but not yet in a version again (#307 review). The
    # column has no ON DELETE, so without this the delete below would fail every time.
    variants = table(
        "question_variants", column("included_in_kb_version"), column("created_at"), schema="delphi"
    )
    versions = table("kb_versions", column("id"), column("created_at"), schema="delphi")
    session.execute(
        variants.update()
        .where(
            variants.c.created_at <= marker,
            variants.c.included_in_kb_version.in_(
                select(versions.c.id).where(versions.c.created_at > marker, versions.c.id != kb_v1)
            ),
        )
        .values(included_in_kb_version=None)
    )
    deleted: dict[str, int] = {}
    for name, created in RESET_TABLES:
        schema, table_name = name.split(".")
        t = table(table_name, column(created), column("id"), schema=schema)
        if created in DAY_COLUMNS:  # its marker day may hold rows from after the marker
            after = t.c[created] >= marker.astimezone(UTC).date()
        else:
            after = t.c[created] > marker
        if name == "delphi.kb_versions":  # KB v1 stays even when loaded after the seed (#505)
            after = and_(after, t.c.id != kb_v1)
        done = session.execute(t.delete().where(after))
        deleted[name] = int(done.rowcount)  # type: ignore[attr-defined]
    return deleted


def _return_shadowed_drafts(session: Session, now: datetime) -> int:
    """A draft IN_SHADOW goes back to BACKTESTED, without its shadow version (#352): the reset
    deletes or retires every version but v1, so it would be left in shadow on a version that is
    no longer SHADOW, neither promotable nor shadowed again. Its backtest ran against a version
    that is no longer ACTIVE, so the engineer backtests it again before shadowing it (docs/11
    §5). A draft created after the marker is deleted anyway."""
    drafts = table(
        "typology_drafts",
        column("status"),
        column("shadow_kb_version_id"),
        column("updated_at"),
        column("version"),
        schema="delphi",
    )
    done = session.execute(
        drafts.update()
        .where(drafts.c.status == _IN_SHADOW)
        .values(
            status=_BACKTESTED,
            shadow_kb_version_id=None,
            updated_at=now,
            version=drafts.c.version + 1,
        )
    )
    return int(done.rowcount)  # type: ignore[attr-defined]


def _reactivate_kb_v1(session: Session, now: datetime, kb_v1: int) -> bool:
    """KB v1 ACTIVE again; any other version the reset kept is RETIRED. True if v1 was not
    ACTIVE."""
    k = kb_versions.c
    status = session.execute(select(k.status).where(k.id == kb_v1)).scalar_one()
    live = (KbStatus.ACTIVE.value, KbStatus.SHADOW.value)
    session.execute(
        update(kb_versions)
        .where(k.id != kb_v1, k.status.in_(live))
        .values(status=KbStatus.RETIRED.value, retired_at=now, version=k.version + 1)
    )
    if status == KbStatus.ACTIVE.value:
        return False
    session.execute(
        update(kb_versions)
        .where(k.id == kb_v1)
        .values(
            status=KbStatus.ACTIVE.value,
            activated_at=now,
            retired_at=None,
            version=k.version + 1,
        )
    )
    return True


@dataclass(frozen=True, slots=True)
class DemoResetJob:
    sessions: sessionmaker[Session]  # as delphi_sim: the reset deletes ground truth too
    clock: Clock
    timeout_s: float
    drop_sessions: Callable[[], int]  # the worker's runner drops the sessions it drives

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        now = self.clock.now()
        with self.sessions.begin() as session:
            got = session.execute(select(func.pg_try_advisory_xact_lock(DEMO_RESET_LOCK_KEY)))
            if not got.scalar_one():
                return {"skipped": "another demo reset is running"}
            # Only a reset that will run drops the sessions. If it fails after this, they stay
            # unfinished until a worker restart resumes them or SESSION_TIMEOUT_SWEEP ends them.
            dropped = self.drop_sessions()
            session.execute(
                select(
                    func.set_config("statement_timeout", str(int(self.timeout_s * _MS_PER_S)), True)
                )
            )
            # First, an S-3 run in flight commits (and is deleted below), or one that starts
            # after this waits, then finds its job cancelled (#401).
            session.execute(select(func.pg_advisory_xact_lock(STORY_S3_LOCK_KEY)))
            # A story job still queued or running (a retry after a lost lease among them) would
            # replay its story into the reset bank under its old id, unasked (#401).
            cancelled = cancel_active(
                session, self.clock, JobType.DEMO_STORY, f"cancelled by demo reset {ctx.job.id}"
            )
            session.execute(select(func.pg_advisory_xact_lock(LABEL_DELIVERY_LOCK_KEY)))
            # Before the table locks: a recompute in flight finishes first, and none starts.
            session.execute(select(func.pg_advisory_xact_lock(CAMPAIGN_RECOMPUTE_LOCK_KEY)))
            # Likewise a probe-yield refresh: one that read the runs before the reset would write
            # their aggregates after it, and the refresh queued below would skip on its lock.
            session.execute(select(func.pg_advisory_xact_lock(PROBE_YIELD_LOCK_KEY)))
            # And the chase writes in flight (#393): they lock chase_operations before
            # chase_flows, against this reset's name order. They take it shared (hold_off_reset).
            session.execute(select(func.pg_advisory_xact_lock(CHASE_WRITE_LOCK_KEY)))
            # And the KB lifecycle's (#352): a draft's shadow, rebase, promotion or rejection
            # takes it before the draft row and then writes kb_versions, against this reset's
            # name order (kb_versions before typology_drafts). One in flight finishes first.
            session.execute(select(func.pg_advisory_xact_lock(KB_LIFECYCLE_LOCK_KEY)))
            _lock_tables(session)
            session.execute(text("SET CONSTRAINTS ALL DEFERRED"))
            marker = _marker(session)
            at = marker.seed_completed_at
            entries, balances = _restore_balances(session, at)
            schedule = _undo_schedule(session, at)
            undelivered = _undeliver_labels(session, marker)
            # Before the deletes: a kept draft may point at a version they delete.
            unshadowed = _return_shadowed_drafts(session, now)
            kb_v1 = _kb_v1(session)
            deleted = _delete_after(session, at, kb_v1)
            deleted["bank.ledger_entries"] = entries
            kb_changed = _reactivate_kb_v1(session, now, kb_v1)
            # The deleted probe yields leave the worker's PROBE_YIELD_DEGRADED gauge stale until
            # the next daily run: queue a refresh now. It is visible once the reset commits, so
            # it never reads the rows the reset is deleting.
            refresh = enqueue(
                session,
                self.clock,
                JobType.PROBE_YIELD_DAILY,
                idempotency_key=f"PROBE_YIELD_DAILY:after-reset:{ctx.job.id}",
            )
            # The processes load the ACTIVE KB at start-up (no hot reload): any version the
            # reset made ACTIVE, deleted or retired may be the one they hold.
            kb_touched = kb_changed or deleted["delphi.kb_versions"] > 0
            result = {
                "seed_completed_at": at.isoformat(),
                "deleted": deleted,
                "accounts_restored": balances,
                "schedule_rows_due_again": schedule,
                "labels_undelivered": undelivered,
                "worker_sessions_dropped": dropped,
                "story_jobs_cancelled": [str(c) for c in cancelled],
                "kb_v1_reactivated": kb_changed,
                "drafts_returned_from_shadow": unshadowed,
                "restart_needed": kb_touched,
                "probe_yield_refresh_job": str(refresh.job_id),
            }
            record(
                session,
                self.clock,
                actor_type=ActorType.JOB,
                actor_id=str(ctx.job.id),
                action=RESET_ACTION,
                entity_type="dataset",
                entity_id=str(marker.dataset_id),
                payload=result,
            )
        return result


def register_reset_job(
    registry: JobRegistry,
    *,
    sim_engine: Engine,
    clock: Clock,
    timeout_s: float,
    drop_sessions: Callable[[], int],
) -> None:
    """Add the `DEMO_RESET` handler. The worker wires ``drop_sessions`` to its Guardian
    runner."""
    registry.register(
        JobType.DEMO_RESET,
        DemoResetJob(
            sessions=sessionmaker(sim_engine, expire_on_commit=False),
            clock=clock,
            timeout_s=timeout_s,
            drop_sessions=drop_sessions,
        ),
    )
