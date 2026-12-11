"""``RUN_EVALUATION`` (docs/22 §1, docs/04 §5.4, #125): evaluate a profile.

The job generates the profile's dataset in memory (its configured seed: generation is
deterministic, docs/14 §2), runs the pipeline on it under KB v1 from the database (docs/22 §2),
and stores the run in ``evaluations``. It never touches the bank. The evaluation's ground truth
is the in-memory dataset's (docs/04 §4.1 rule 5 lets it read truth).

Memory: `eval` peaks near 9 GiB (docs/22 §1), so a deployment that cannot hold it keeps `eval`
out of ``DELPHI_DATASET_PROFILES``, and ``POST /evaluations`` refuses it there.

The replay runs in the worker's own process (one replay worker). The worker process has several
threads, and forking replay workers from it (``fork`` on Linux) could copy a lock another thread
holds, so it never forks; ``delphi evaluate`` (``DELPHI_EVAL_WORKERS``) is the way to use more
cores.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from delphi.evaluation.config import EvaluationConfig, load_evaluation_config
from delphi.evaluation.pipeline import Evaluation, evaluate_dataset, report_of
from delphi.evaluation.store import WINDOWED_PROFILES, encode, evaluations, unrunnable
from delphi.kb.store import get_version
from delphi.platform.clock import Clock
from delphi.platform.ids import uuid7
from delphi.platform.jobs import JobContext, JobRegistry, JobType
from delphi.sim.dataset import generate_dataset
from delphi.sim.generator_config import load_generator_config
from delphi.sim.response_models import load_config, load_response_models

KB_V1 = 1  # docs/22 §2: DELPHI runs KB v1, frozen
IN_PROCESS = 1  # replay workers: never fork the multithreaded worker process
# Progress after each step, out of 1 (the worker reports it on the job).
_GENERATED, _EVALUATED = 0.2, 0.9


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
    git_sha: str
    config: Callable[[], EvaluationConfig] = load_evaluation_config
    # Profiles this deployment may generate (DELPHI_DATASET_PROFILES, docs/23 §4).
    allowed_profiles: Collection[str] = WINDOWED_PROFILES

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        params = ctx.job.params
        problems = unrunnable(params, self.allowed_profiles)
        if problems:  # e.g. queued by a newer release, then rolled back (docs/22 §1, #341)
            raise ValueError(
                f"this release ({self.git_sha}) cannot run this evaluation: " + "; ".join(problems)
            )
        profile = str(params["profile"])
        names = [str(p) for p in params["policies"]]
        seed = int(params["seed"])
        generator = load_generator_config()
        evaluation = self.config()
        with self.sessions() as session:
            stored = get_version(session, KB_V1)
        if stored is None:
            raise RuntimeError("KB v1 is not in the database: run `delphi migrate` first")
        kb = stored.kb
        dataset = generate_dataset(generator, profile, kb=kb)
        dataset_seed = generator.profiles[profile].seed
        if not ctx.report(_GENERATED):
            return None  # the lease was lost: another worker owns the job now
        run = evaluate_dataset(
            dataset,
            kb,
            generator,
            load_response_models(),
            evaluation,
            seed=seed,
            workers=IN_PROCESS,
            names=names,
        )
        if not ctx.report(_EVALUATED):
            return None  # the lease was lost: store nothing
        now = self.clock.now()
        report = report_of(
            run,
            kb,
            evaluation,
            dataset=f"{profile} profile (seed {dataset_seed}), generated in memory",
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
                    profile=profile,
                    dataset_seed=dataset_seed,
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
    git_sha: str,
    allowed_profiles: Collection[str] = WINDOWED_PROFILES,
) -> None:
    registry.register(
        JobType.RUN_EVALUATION,
        RunEvaluationJob(sessions, clock, git_sha, allowed_profiles=allowed_profiles),
    )
