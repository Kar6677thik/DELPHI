"""``RUN_EVALUATION`` (docs/22 §1, docs/04 §5.4, #125): evaluate the bank's dataset.

The job regenerates the bank's dataset in memory from what generated it (its profile, seed and
personas: generation is deterministic, docs/14 §2), runs the pipeline on it under KB v1 frozen
(docs/22 §2), and stores the run in ``evaluations``. It reads no ground truth from the database:
the evaluation's truth is the regenerated dataset's (docs/04 §4.1 rule 5 lets it read truth).

Memory: `eval` peaks near 9 GiB (docs/22 §1), so a deployment that cannot hold it keeps `eval`
out of ``DELPHI_DATASET_PROFILES`` and never has such a dataset to evaluate.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from delphi.evaluation.config import EvaluationConfig, load_evaluation_config
from delphi.evaluation.pipeline import Evaluation, evaluate_dataset, report_of
from delphi.evaluation.store import encode, evaluations
from delphi.kb.model import KnowledgeBase
from delphi.kb.store import get_version
from delphi.platform.clock import Clock
from delphi.platform.ids import uuid7
from delphi.platform.jobs import JobContext, JobRegistry, JobType
from delphi.platform.tables import jobs
from delphi.sim.catalog import datasets
from delphi.sim.dataset import Dataset, generate_dataset
from delphi.sim.generator_config import GeneratorConfig, load_generator_config
from delphi.sim.response_models import load_config, load_response_models

KB_V1 = 1  # docs/22 §2: DELPHI runs KB v1, frozen
# Progress after each step, out of 1 (the worker reports it on the job).
_GENERATED, _EVALUATED = 0.2, 0.9


class EvaluationDatasetError(RuntimeError):
    """The dataset the job was asked for is no longer the bank's."""


def regenerate(
    session: Session, dataset_id: UUID, config: GeneratorConfig, kb: KnowledgeBase
) -> tuple[Dataset, int]:
    """The bank's dataset, generated again in memory from its profile, seed and personas, and
    the seed it was generated with."""
    d = datasets.c
    row = session.execute(
        select(d.profile, d.seed, d.created_at, jobs.c.params)
        .join(jobs, jobs.c.id == d.job_id)
        .where(d.id == dataset_id)
    ).one_or_none()
    if row is None:
        raise EvaluationDatasetError(f"dataset {dataset_id} is no longer in the bank")
    profile = config.profiles[row.profile].model_copy(update={"seed": int(row.seed)})
    seeded = config.model_copy(update={"profiles": {**config.profiles, row.profile: profile}})
    personas = (row.params or {}).get("personas")
    dataset = generate_dataset(
        seeded,
        row.profile,
        kb=kb,
        created_at=row.created_at,
        personas=personas if isinstance(personas, bool) else None,
    )
    return dataset, int(row.seed)


def metrics_json(run: Evaluation) -> dict[str, dict[str, dict[str, Any]]]:
    """Every policy's metrics as jsonb holds them (``store.encode``)."""
    return {
        policy: {
            name: {"value": encode(e.value), "low": encode(e.low), "high": encode(e.high)}
            for name, e in results.items()
        }
        for policy, results in run.results.items()
    }


@dataclass(frozen=True, slots=True)
class RunEvaluationJob:
    sessions: sessionmaker[Session]
    clock: Clock
    workers: int
    git_sha: str
    config: Callable[[], EvaluationConfig] = load_evaluation_config

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        params = ctx.job.params
        dataset_id = UUID(str(params["dataset_id"]))
        names = [str(p) for p in params["policies"]]
        seed = int(params["seed"])
        generator = load_generator_config()
        evaluation = self.config()
        with self.sessions() as session:
            stored = get_version(session, KB_V1)
            if stored is None:
                raise RuntimeError("KB v1 is not in the database: run `delphi migrate` first")
            kb = stored.kb
            dataset, dataset_seed = regenerate(session, dataset_id, generator, kb)
        ctx.report(_GENERATED)
        run = evaluate_dataset(
            dataset,
            kb,
            generator,
            load_response_models(),
            evaluation,
            seed=seed,
            workers=self.workers,
            names=names,
        )
        ctx.report(_EVALUATED)
        now = self.clock.now()
        report = report_of(
            run,
            kb,
            evaluation,
            dataset=str(dataset_id),
            seeds={
                "dataset": dataset_seed,
                "replay": seed,
                "bootstrap": evaluation.bootstrap.seed,
            },
            generator_version=load_config().generator_version,
            git_sha=self.git_sha,
            on=now.date(),
        )
        evaluation_id = uuid7(unix_ms=int(now.timestamp() * 1000))
        with self.sessions.begin() as session:
            session.execute(
                evaluations.insert().values(
                    id=evaluation_id,
                    job_id=ctx.job.id,
                    dataset_id=dataset_id,
                    policies=names,
                    seed=seed,
                    metrics=metrics_json(run),
                    report=report,
                    created_at=now,
                )
            )
        return {"evaluation_id": str(evaluation_id)}


def register_evaluation_jobs(
    registry: JobRegistry,
    *,
    sessions: sessionmaker[Session],
    clock: Clock,
    workers: int,
    git_sha: str,
) -> None:
    registry.register(JobType.RUN_EVALUATION, RunEvaluationJob(sessions, clock, workers, git_sha))
