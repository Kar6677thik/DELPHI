"""``BACKGROUND_PRUNE``: retention for the background live sessions (docs/14 §8, docs/17 §6, #379).

``SIM_TICK`` step 2 makes about 4,300 background payments a day on the always-on demo, each with
a Guardian session, its probe runs, telemetry and ground truth. This job deletes the session
detail of those decided more than ``retention`` ago (``DELPHI_BACKGROUND_RETENTION_DAYS``, 90 by
default), so the tables stop growing with the demo's uptime.

**What goes, children first:** the session's shadow evaluations, the Guardian session (its probe
runs with it, ON DELETE CASCADE), the payment's ``session_telemetry``, its ``payment_truth`` and
its scenario instance. **What stays:** the payment and its ledger entries, the login, and the
payee and phone a fraud saved: the bank's books. The demo reset puts balances back from the
ledger entries of the payments it deletes, and the sensing features read the payer's payment
history, so neither changes.

**Which sessions.** Only a background one: its scenario instance carries ``BACKGROUND_PARAMS``,
which only ``delphi.sim.background`` writes, so the stories' and the personas' payments are never
touched. And only one the bank has nothing more to do with: decided (or cancelled), ``AUTOPLAY``
on the worker's runner, with no case, no label and no complaint naming its payment.

**Bounded** (the 2026-11-22 incident): one transaction per batch of ``batch`` sessions, oldest
decision first, under ``SET LOCAL statement_timeout``, at most ``max_per_run`` sessions a run;
the next hourly run carries on. One prune runs at a time (``BACKGROUND_PRUNE_LOCK_KEY``, tried:
a run that finds it taken does nothing). Each batch holds off the demo reset as a chase write
does (``hold_off_reset``): the reset takes that lock exclusively before its table locks, so the
two wait for each other instead of deadlocking. The sessions are found on the partial index
``guardian_sessions_background_prune_idx`` and their shadow evaluations on
``shadow_evaluations_session_idx`` (migration 0034). Ids pass as one array parameter, never an
``IN`` list. Runs as ``delphi_sim``: it deletes ground truth.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Engine,
    any_,
    cast,
    column,
    exists,
    func,
    literal_column,
    select,
    table,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.engine import Connection

from delphi.platform.clock import Clock
from delphi.platform.jobs import JobContext, JobRegistry, JobType
from delphi.platform.locks import BACKGROUND_PRUNE_LOCK_KEY, CHASE_WRITE_LOCK_KEY
from delphi.sim.background import BACKGROUND_PARAMS, LIVE_ORIGIN
from delphi.sim.bank import complaints, payments, session_telemetry
from delphi.sim.truth import payment_truth, scenario_instances

# The Guardian's and the Navigator's tables, by name (the simulator imports neither module).
_sessions = table(
    "guardian_sessions",
    column("id"),
    column("payment_id"),
    column("mode"),
    column("runner"),
    column("case_id"),
    column("decided_at"),
    schema="delphi",
)
_cases = table(
    "cases", column("subject_payment_id"), column("guardian_session_id"), schema="delphi"
)
_labels = table("labels", column("subject_type"), column("subject_id"), schema="delphi")
_shadow = table("shadow_evaluations", column("subject_type"), column("subject_id"), schema="delphi")

# The background sessions' mode and runner (docs/08 §2): SQL literals, as in the partial index's
# predicate, so the index matches a prepared statement's generic plan too.
AUTOPLAY: ColumnElement[str] = literal_column("'AUTOPLAY'")
WORKER: ColumnElement[str] = literal_column("'WORKER'")
_SESSION = "GUARDIAN_SESSION"
_PAYMENT = "PAYMENT"


@dataclass(frozen=True, slots=True)
class Pruned:
    sessions: int
    shadow_evaluations: int
    telemetry: int
    truth: int
    scenario_instances: int


_COUNTS = tuple(f.name for f in fields(Pruned))


def _ids(values: list[UUID]) -> Any:
    return cast(values, ARRAY(PG_UUID(as_uuid=True)))


def prune_batch(conn: Connection, *, before: datetime, limit: int) -> Pruned:
    """Delete the detail of up to ``limit`` background sessions decided before ``before``,
    oldest first, in the caller's transaction. ``sessions == 0`` means none is left."""
    s = _sessions.c
    t, i = payment_truth.c, scenario_instances.c
    picked = conn.execute(
        select(s.id, s.payment_id)
        .select_from(_sessions)
        .join(payments, payments.c.id == s.payment_id)
        .join(payment_truth, t.payment_id == s.payment_id)
        .join(scenario_instances, i.id == t.scenario_instance_id)
        .where(
            s.mode == AUTOPLAY,
            s.runner == WORKER,
            s.case_id.is_(None),
            s.decided_at < before,
            payments.c.origin == LIVE_ORIGIN,
            i.params.contains(BACKGROUND_PARAMS),
            ~exists().where(_cases.c.subject_payment_id == s.payment_id),
            ~exists().where(_cases.c.guardian_session_id == s.id),
            ~exists().where(
                _labels.c.subject_type == _PAYMENT, _labels.c.subject_id == s.payment_id
            ),
            # Hashed once per statement: complaints are few, and their payment ids are an array.
            s.payment_id.not_in(select(func.unnest(complaints.c.payment_ids))),
        )
        .order_by(s.decided_at)
        .limit(limit)
        .with_for_update(of=_sessions, skip_locked=True)
    ).all()
    if not picked:
        return Pruned(0, 0, 0, 0, 0)
    session_ids = _ids([r.id for r in picked])
    payment_ids = _ids([r.payment_id for r in picked])
    shadow = conn.execute(
        _shadow.delete().where(
            _shadow.c.subject_type == _SESSION, _shadow.c.subject_id == any_(session_ids)
        )
    ).rowcount
    sessions = conn.execute(_sessions.delete().where(s.id == any_(session_ids))).rowcount
    telemetry = conn.execute(
        session_telemetry.delete().where(session_telemetry.c.payment_id == any_(payment_ids))
    ).rowcount
    instances = list(
        conn.execute(
            payment_truth.delete()
            .where(t.payment_id == any_(payment_ids))
            .returning(t.scenario_instance_id)
        ).scalars()
    )
    gone = conn.execute(
        scenario_instances.delete().where(
            i.id == any_(_ids(instances)),
            # One instance per background payment; never one another payment's truth names.
            ~exists().where(t.scenario_instance_id == i.id),
        )
    ).rowcount
    return Pruned(sessions, shadow, telemetry, len(instances), gone)


@dataclass(frozen=True, slots=True)
class BackgroundPruneJob:
    sim_engine: Engine  # as delphi_sim: the prune deletes ground truth
    clock: Clock
    retention: timedelta
    batch: int
    max_per_run: int
    statement_timeout_ms: int

    def __call__(self, _ctx: JobContext) -> Mapping[str, Any]:
        before = self.clock.now() - self.retention
        totals = dict.fromkeys(_COUNTS, 0)
        batches = 0
        while totals["sessions"] < self.max_per_run:
            limit = min(self.batch, self.max_per_run - totals["sessions"])
            with self.sim_engine.begin() as conn:
                conn.execute(
                    select(
                        func.set_config("statement_timeout", str(self.statement_timeout_ms), True)
                    )
                )
                if not conn.execute(
                    select(func.pg_try_advisory_xact_lock(BACKGROUND_PRUNE_LOCK_KEY))
                ).scalar_one():
                    return {"skipped": "another background prune is running", **totals}
                # As a chase write (``delphi.sim.api.hold_off_reset``): shared, so a demo reset
                # waits for this batch, and this batch for a reset, with no deadlock.
                conn.execute(select(func.pg_advisory_xact_lock_shared(CHASE_WRITE_LOCK_KEY)))
                done = prune_batch(conn, before=before, limit=limit)
            if done.sessions == 0:
                break
            batches += 1
            for name in _COUNTS:
                totals[name] += getattr(done, name)
        return {"before": before.isoformat(), "batches": batches, **totals}


def register_prune_job(
    registry: JobRegistry,
    *,
    sim_engine: Engine,
    clock: Clock,
    retention: timedelta,
    batch: int,
    max_per_run: int,
    statement_timeout_ms: int,
) -> None:
    """Add the ``BACKGROUND_PRUNE`` handler: the worker registers it with the background
    payments (a simulated deployment, docs/14 §8)."""
    registry.register(
        JobType.BACKGROUND_PRUNE,
        BackgroundPruneJob(sim_engine, clock, retention, batch, max_per_run, statement_timeout_ms),
    )
