"""Recurring jobs (docs/04 §5.4, "Recurring jobs").

The scheduler enqueues each recurring job once per **slot**, with idempotency key
`<TYPE>:<slot start, ISO 8601 UTC>`. A slot therefore runs once even if the worker restarts or
two workers run the scheduler. After an outage only the current slot is enqueued; missed slots
are not replayed (every recurring job works on "whatever is due now", so catching up once is
enough).

Only types with a registered handler are scheduled. CHASE_RETRACE runs on its 20 s floor (#113).
MULE_SWEEP runs every minute: each run rescores, in bounded batches, the accounts whose score is
older than ``mule_sweep_interval_min`` (time-scaled), so the interval bounds a score's age
(docs/04 §5.4).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta, timezone

from sqlalchemy.orm import Session, sessionmaker

from delphi.platform.clock import Clock
from delphi.platform.jobs import JobRegistry, JobType, enqueue
from delphi.platform.logging import get_logger

IST = timezone(timedelta(hours=5, minutes=30), "IST")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Recurring:
    """Exactly one of ``every`` (a fixed interval, aligned to the Unix epoch) or ``daily_at``
    (a wall-clock time in IST)."""

    job_type: JobType
    every: timedelta | None = None
    daily_at: time | None = None

    def __post_init__(self) -> None:
        if (self.every is None) == (self.daily_at is None):
            raise ValueError(f"{self.job_type}: give exactly one of every / daily_at")
        if self.every is not None and self.every <= timedelta(0):
            raise ValueError(f"{self.job_type}: the interval must be positive")

    def slot_start(self, now: datetime) -> datetime:
        """The start of the slot that contains ``now`` (UTC)."""
        if self.every is not None:
            slots = (now - _EPOCH) // self.every
            return _EPOCH + slots * self.every
        assert self.daily_at is not None
        local = now.astimezone(IST)
        today = datetime.combine(local.date(), self.daily_at, tzinfo=IST)
        start = today if today <= local else today - timedelta(days=1)
        return start.astimezone(UTC)

    def key(self, slot: datetime) -> str:
        return f"{self.job_type.value}:{slot.astimezone(UTC).isoformat()}"


# docs/04 §5.4: the simulator's tick (its background payments are scaled to it, docs/14 §8).
SIM_TICK_EVERY = timedelta(seconds=10)
# docs/14 §8 (#379): old background live sessions are pruned in small runs through the day.
BACKGROUND_PRUNE_EVERY = timedelta(hours=1)

# docs/04 §5.4. SIM_TICK runs only in DEMO time mode; its handler is registered only then.
SCHEDULE: tuple[Recurring, ...] = (
    Recurring(JobType.SIM_TICK, every=SIM_TICK_EVERY),
    Recurring(JobType.SESSION_TIMEOUT_SWEEP, every=timedelta(seconds=30)),
    # docs/04 §5.4: `retrace_interval_min` time-scaled, with a 20 s floor. Until the DEMO time
    # mode is wired the slot is the floor; a run with nothing due does nothing (#113).
    Recurring(JobType.CHASE_RETRACE, every=timedelta(seconds=20)),
    Recurring(JobType.LABEL_DELIVERY, every=timedelta(seconds=60)),
    Recurring(JobType.CAMPAIGN_RECOMPUTE, every=timedelta(seconds=60)),
    Recurring(JobType.MULE_SWEEP, every=timedelta(seconds=60)),
    Recurring(JobType.ACCOUNT_REVIEW_SWEEP, every=timedelta(seconds=60)),
    Recurring(JobType.SCOUT_AUTO_TRIGGER, every=timedelta(minutes=5)),
    Recurring(JobType.PROBE_YIELD_DAILY, daily_at=time(0, 15)),
    Recurring(JobType.RETENTION_SWEEP, daily_at=time(1, 0)),
    # docs/14 §8: registered only with the background payments (#379).
    Recurring(JobType.BACKGROUND_PRUNE, every=BACKGROUND_PRUNE_EVERY),
    Recurring(JobType.AUDIT_VERIFY, daily_at=time(2, 0)),
)


@dataclass(slots=True)
class Scheduler:
    sessions: sessionmaker[Session]
    clock: Clock
    registry: JobRegistry
    schedule: Iterable[Recurring] = SCHEDULE
    _last: dict[JobType, datetime] = field(default_factory=dict)

    def tick(self) -> list[str]:
        """Enqueue every registered recurring job whose slot has changed since the last tick.
        Returns the keys enqueued (new or already present)."""
        now = self.clock.now()
        keys: list[str] = []
        due = [
            (r, r.slot_start(now))
            for r in self.schedule
            if r.job_type in self.registry.handlers
            and self._last.get(r.job_type) != r.slot_start(now)
        ]
        if not due:
            return keys
        with self.sessions.begin() as session:
            for recurring, slot in due:
                key = recurring.key(slot)
                result = enqueue(session, self.clock, recurring.job_type, idempotency_key=key)
                if result.created:
                    log.info("scheduler.enqueued", job_type=recurring.job_type, key=key)
                keys.append(key)
        for recurring, slot in due:
            self._last[recurring.job_type] = slot
        return keys
