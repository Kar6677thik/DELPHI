"""The simulator's job handlers (docs/04 §5.4, #19) and their registration.

``delphi.platform`` may not import feature modules (import-linter), so the worker's composition
root (``delphi.cli``) builds the ``delphi_sim`` engine and calls ``register_sim_jobs``.

**GENERATE_DATASET** generates a profile in memory, then writes it into the bank in one
``delphi_sim`` transaction: the bank and ground-truth rows (``delphi.sim.writer``), the
``delphi.datasets`` row with ``seed_completed_at`` (the marker demo reset deletes back to,
docs/14 §10), the persona manifest (docs/14 §6), and the labels already due by the end of the
history (``delphi.sim.delivery``), so a seeded bank knows its history's labels. Jobs run at least
once, so the handler is idempotent: a retry finds the dataset its earlier attempt committed (by
``job_id``) and returns it. The bank holds one dataset; a second one is refused.

**LABEL_DELIVERY** (every 60 s, docs/04 §5.4) delivers the labels that fell due since, by the
clock, mapped through the ACTIVE KB at delivery (docs/14 §7).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, Engine, exists, func, select, text

from delphi.kb.model import KnowledgeBase
from delphi.kb.store import active_version
from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.ids import uuid7
from delphi.platform.jobs import JobContext, JobRegistry, JobType, enqueue
from delphi.platform.locks import DATASET_WRITE_LOCK_KEY
from delphi.platform.scheduler import SIM_TICK_EVERY
from delphi.sim import bank
from delphi.sim.background import BackgroundTraffic, Submit
from delphi.sim.catalog import READY, datasets
from delphi.sim.dataset import generate_dataset
from delphi.sim.delivery import (
    BATCHES_PER_RUN,
    deliver_batch,
    deliver_labels,
    limit_transaction,
    lock_delivery,
)
from delphi.sim.external import outreach_answer
from delphi.sim.generator_config import GeneratorConfig, history_end, load_generator_config
from delphi.sim.personas import manifest_json
from delphi.sim.response_models import ResponseModels, load_config, load_response_models
from delphi.sim.scenarios import ScenarioType
from delphi.sim.stats import StatsReport, dataset_stats
from delphi.sim.tick import HeldPaise, SimTickJob
from delphi.sim.truth import payment_truth, persona_manifests, scenario_instances
from delphi.sim.writer import write_dataset

# Progress reported as the job goes (docs/16 §2): started, generated, written.
PROGRESS_STARTED = 0.05
PROGRESS_GENERATED = 0.6
PROGRESS_WRITTEN = 0.95


class DatasetExistsError(RuntimeError):
    """The bank already holds a dataset (or rows from elsewhere)."""


class LeaseLostError(RuntimeError):
    """The job is no longer this worker's, so its result must not be written."""


@dataclass(frozen=True, slots=True)
class DatasetParams:
    """A ``GENERATE_DATASET`` job's parameters: the profile, an optional seed in place of the
    profile's, and whether to add the personas (default: the profiles `personas.yaml` lists)."""

    profile: str
    seed: int | None = None
    personas: bool | None = None

    @staticmethod
    def of(params: Mapping[str, Any], config: GeneratorConfig) -> DatasetParams:
        profile = params.get("profile")
        if profile not in config.profiles:
            raise ValueError(f"unknown profile {profile!r}; use one of {sorted(config.profiles)}")
        seed = params.get("seed")
        if seed is not None and (not isinstance(seed, int) or isinstance(seed, bool) or seed < 0):
            raise ValueError(f"seed must be a non-negative integer, not {seed!r}")
        personas = params.get("personas")
        if personas is not None and not isinstance(personas, bool):
            raise ValueError(f"personas must be true or false, not {personas!r}")
        return DatasetParams(profile, seed, personas)

    def config(self, config: GeneratorConfig) -> GeneratorConfig:
        """``config`` with this job's seed for its profile."""
        if self.seed is None:
            return config
        profile = config.profiles[self.profile].model_copy(update={"seed": self.seed})
        return config.model_copy(update={"profiles": {**config.profiles, self.profile: profile}})


def _report_json(report: StatsReport) -> dict[str, Any]:
    data = asdict(report)
    data["rates"] = [{**r, "scenario": r["scenario"].value} for r in data["rates"]]
    return data


def _summary(row: Mapping[Any, Any]) -> dict[str, Any]:
    return {
        "dataset_id": str(row["id"]),
        "profile": row["profile"],
        "seed": row["seed"],
        "generator_version": row["generator_version"],
        "rows": row["stats"]["rows"],
    }


def _committed(conn: Connection, job_id: UUID) -> dict[str, Any] | None:
    """This job's dataset if an earlier attempt committed it. Raises if the bank holds anything
    else, since the bank tables hold one dataset (their ids are deterministic)."""
    row = conn.execute(select(datasets).where(datasets.c.job_id == job_id)).mappings().first()
    if row is not None:
        return _summary(row)
    other = conn.execute(select(datasets.c.id, datasets.c.profile).limit(1)).first()
    if other is not None:
        raise DatasetExistsError(
            f"the database already holds dataset {other.id} ({other.profile}); reset it first"
        )
    if conn.execute(select(exists().select_from(bank.customers))).scalar_one():
        raise DatasetExistsError("the bank already holds rows that no dataset accounts for")
    return None


@dataclass(frozen=True, slots=True)
class GenerateDatasetJob:
    sim_engine: Engine  # as delphi_sim: it writes ground truth
    clock: Clock
    kb: KnowledgeBase
    config: GeneratorConfig
    generator_version: int
    # Profiles this deployment may generate (DELPHI_DATASET_PROFILES, docs/23 §4).
    allowed_profiles: frozenset[str] | None = None

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        params = DatasetParams.of(ctx.job.params, self.config)
        if self.allowed_profiles is not None and params.profile not in self.allowed_profiles:
            raise ValueError(f"profile {params.profile!r} is turned off on this deployment")
        with self.sim_engine.connect() as conn:
            done = _committed(conn, ctx.job.id)
        if done is not None:
            return self._then_train(ctx, done)
        self._report(ctx, PROGRESS_STARTED)
        config = params.config(self.config)
        generated_at = self.clock.now()  # `demo` ends its history now (docs/14 §2)
        dataset = generate_dataset(
            config, params.profile, kb=self.kb, created_at=generated_at, personas=params.personas
        )
        report = _report_json(dataset_stats(dataset, config))
        self._report(ctx, PROGRESS_GENERATED)
        with self.sim_engine.begin() as conn:
            conn.execute(select(func.pg_advisory_xact_lock(DATASET_WRITE_LOCK_KEY)))
            done = _committed(conn, ctx.job.id)
            if done is not None:
                return self._then_train(ctx, done)
            rows = dict(write_dataset(conn, dataset))
            now = self.clock.now()
            ended = history_end(config, params.profile, created_at=generated_at)
            rows["labels"] = deliver_labels(
                conn, until=ended, active_hypotheses=_active_hypotheses(conn, self.kb), now=now
            )
            dataset_id = uuid7(unix_ms=int(now.timestamp() * 1000))
            row = {
                "id": dataset_id,
                "job_id": ctx.job.id,
                "profile": params.profile,
                "seed": config.profiles[params.profile].seed,
                "generator_version": self.generator_version,
                "status": READY,
                # `history_end`: where the generated history stops (docs/14 §2), which the
                # sensing trainers cut by (#162).
                "stats": {"rows": rows, "report": report, "history_end": ended.isoformat()},
                "seed_completed_at": now,
                "created_at": now,
            }
            conn.execute(datasets.insert().values(**row))
            if dataset.personas is not None:
                conn.execute(
                    persona_manifests.insert().values(
                        dataset_id=dataset_id,
                        manifest=manifest_json(dataset.personas),
                        created_at=now,
                    )
                )
            self._report(ctx, PROGRESS_WRITTEN)  # raising here rolls the write back
        # Fresh planner statistics for the rows just written (migration 0034, #285): without
        # them the first sessions after a seed or a demo reset are planned as if on empty
        # tables. After the commit, so the sample sees the rows.
        with self.sim_engine.begin() as conn:
            conn.execute(text("SELECT delphi.analyze_dataset()"))
        return self._then_train(ctx, _summary(row))

    def _then_train(self, ctx: JobContext, summary: dict[str, Any]) -> dict[str, Any]:
        """Queue ``TRAIN_SENSING`` on the dataset just written (docs/13 §7: the seed job trains
        once after generation). The key names the dataset, so a retried job queues it once."""
        with ctx.queue.sessions.begin() as session:
            queued = enqueue(
                session,
                self.clock,
                JobType.TRAIN_SENSING,
                idempotency_key=f"TRAIN_SENSING:dataset-{summary['dataset_id']}",
                # The seed trains on what its history knew (sensing.jobs.SEED_CUTOFF).
                params={"dataset_id": summary["dataset_id"], "cutoff": "history_end"},
            )
        return {**summary, "train_job_id": str(queued.job_id)}

    @staticmethod
    def _report(ctx: JobContext, progress: float) -> None:
        if not ctx.report(progress):
            raise LeaseLostError(f"job {ctx.job.id} is no longer this worker's")


def _active_hypotheses(conn: Connection, fallback: KnowledgeBase) -> frozenset[str]:
    """The ACTIVE KB's hypothesis keys at delivery (docs/14 §7); the worker's KB if the bank has
    none yet."""
    active = active_version(conn)
    return frozenset((active.kb if active is not None else fallback).hypotheses)


@dataclass(frozen=True, slots=True)
class LabelDeliveryJob:
    """``LABEL_DELIVERY``: deliver the labels due by now (docs/14 §7–8)."""

    sim_engine: Engine  # as delphi_sim: it reads sim_truth.label_schedule
    clock: Clock
    kb: KnowledgeBase

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        """One bounded transaction per batch, so memory and WAL stay small and a crash loses at
        most one batch. If another run holds the lock, this one has nothing to do. After
        ``BATCHES_PER_RUN`` batches it stops; the next run carries on."""
        now = self.clock.now()
        delivered = 0
        for batches in range(BATCHES_PER_RUN):
            with self.sim_engine.begin() as conn:
                limit_transaction(conn)
                if not lock_delivery(conn, wait=False):
                    return {"delivered": delivered, "until": now.isoformat(), "skipped": "busy"}
                active = _active_hypotheses(conn, self.kb)
                batch = deliver_batch(conn, until=now, active_hypotheses=active, now=now)
            delivered += batch.recorded
            if batch.marked == 0:
                return {"delivered": delivered, "until": now.isoformat(), "more": False}
            if not ctx.report((batches + 1) / BATCHES_PER_RUN):
                break
        return {"delivered": delivered, "until": now.isoformat(), "more": True}


OutreachRecorder = Callable[[UUID, str], None]


@dataclass(frozen=True, slots=True)
class OutreachCallJob:
    """``SIM_OUTREACH_CALL`` (docs/09 §3): the customer's answer to the verified outreach call
    about a held payment, sampled from the response models by the payment's scenario (ground
    truth, which only the simulator reads; docs/14 §9's ``keyed_rng(seed, "outreach",
    payment_id)``, so every run hears the same answer). ``record`` stores it through the
    Navigator's evidence fetch (the composition root wires it, as the app role)."""

    sim_engine: Engine
    models: ResponseModels
    record: OutreachRecorder

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        case_id = UUID(str(ctx.job.params["case_id"]))
        payment_id = UUID(str(ctx.job.params["payment_id"]))
        pt, si = payment_truth.c, scenario_instances.c
        with self.sim_engine.connect() as conn:
            row = conn.execute(
                select(si.scenario_type, pt.coached)
                .join(scenario_instances, si.id == pt.scenario_instance_id)
                .where(pt.payment_id == payment_id)
            ).one_or_none()
            # The seed the bank was generated with (docs/14 §9): a dataset may override its
            # profile's default seed, and every policy must hear the same answer.
            seed = conn.execute(
                select(datasets.c.seed).order_by(datasets.c.created_at.desc()).limit(1)
            ).scalar_one_or_none()
        if row is None or seed is None:
            return {"recorded": False, "reason": "no ground truth for this payment"}
        answer = outreach_answer(
            self.models,
            int(seed),
            str(payment_id),
            ScenarioType(row.scenario_type),
            coached=bool(row.coached),
            # sim_day stays 0: the call is about one held payment, not a day of the stream, so
            # docs/14 §5.3's adaptation (scammers coaching better over the days) does not apply.
            sim_day=0.0,
        )
        try:
            self.record(case_id, answer)
        except DelphiError as exc:
            if exc.code is not ProblemCode.INVALID_STATE_TRANSITION:
                raise
            # The case was disposed before the call came back: nothing to record, not a failure.
            return {"recorded": False, "reason": "case disposed", "outcome": answer}
        return {"recorded": True, "outcome": answer}


def register_sim_jobs(
    registry: JobRegistry,
    *,
    sim_engine: Engine,
    clock: Clock,
    kb: KnowledgeBase,
    allowed_profiles: frozenset[str] | None = None,
    record_outreach: OutreachRecorder | None = None,
    held: HeldPaise | None = None,
    background_submit: Submit | None = None,
) -> None:
    """Add the simulator's handlers. ``sim_engine`` connects as ``delphi_sim``. ``held`` (the
    placed liens per account, Chase's) turns on ``SIM_TICK``'s live mule movement (#114), and
    ``background_submit`` (the worker's Guardian runner) its background payments (#101).
    ``record_outreach`` stores a simulated outreach answer as evidence (the Navigator's)."""
    registry.register(
        JobType.GENERATE_DATASET,
        GenerateDatasetJob(
            sim_engine=sim_engine,
            clock=clock,
            kb=kb,
            config=load_generator_config(),
            generator_version=load_config().generator_version,
            allowed_profiles=allowed_profiles,
        ),
    )
    registry.register(
        JobType.LABEL_DELIVERY, LabelDeliveryJob(sim_engine=sim_engine, clock=clock, kb=kb)
    )
    if held is not None:
        background = None
        if background_submit is not None:
            responses = load_config()
            background = BackgroundTraffic(
                config=load_generator_config(),
                targets=responses.telemetry_targets,
                thresholds=kb.config.classifiers,
                coached_share=responses.coached_victims.share,
                submit=background_submit,
                tick=SIM_TICK_EVERY,
            )
        registry.register(JobType.SIM_TICK, SimTickJob(sim_engine, clock, held, background))
    if record_outreach is not None:
        registry.register(
            JobType.SIM_OUTREACH_CALL,
            OutreachCallJob(
                sim_engine=sim_engine,
                models=load_response_models(),
                record=record_outreach,
            ),
        )
