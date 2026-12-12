"""The ``TRAIN_SENSING`` job (docs/13 §7, docs/04 §5.4, #88).

It trains every sensing model a trainer is registered for, on the dataset in the bank, and
stores each result through ``store_artifact`` (which applies the gate rules). Each model is
stored in its own transaction, so a failure part-way keeps what was already trained, and a
retried job skips the kinds it stored before.

A trainer is a function from a ``TrainingRequest`` to a ``TrainedModel``. It reads the `bank`
tables through ``delphi.sim.api`` on ``request.conn`` (as ``delphi_app``, never `sim_truth`),
picks its own rows and cutoff, and returns the blob, metrics, feature list and gate result. The
trainers come from #89 (prior), #90 (anomaly) and #91 (mule scorer); a kind with no trainer
yet is skipped and reported, never faked.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, Engine
from sqlalchemy.orm import Session, sessionmaker

from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.jobs import JobContext, JobRegistry, JobType
from delphi.platform.logging import get_logger
from delphi.sensing.artifacts import (
    ArtifactKind,
    StoredArtifact,
    TrainedModel,
    artifacts_of_job,
    store_artifact,
)
from delphi.sensing.mule_scores import MuleSweepJob, MuleSweepLimits
from delphi.sensing.trainers import (
    NothingToTrainError,
    train_anomaly_artifact,
    train_mule_artifact,
    train_prior_artifact,
)
from delphi.sim.api import DatasetInfo, current_dataset, history_window

log = get_logger(__name__)


# The seed's TRAIN_SENSING asks for this cutoff (``params.cutoff``, docs/13 §7): the end of the
# generated history, so the first models train on what the history knew. Any other run (the
# manual retrain, POST /admin/sensing/train) trains on every label known when it runs.
SEED_CUTOFF = "history_end"


@dataclass(frozen=True, slots=True)
class TrainingRequest:
    """What a trainer gets: a read connection, the dataset, the job (for progress) and the
    training cutoff: only labels the bank knew by then count (docs/13 §4)."""

    conn: Connection
    dataset: DatasetInfo
    ctx: JobContext
    cutoff: datetime


Trainer = Callable[[TrainingRequest], TrainedModel]

# Registered by #89 (PRIOR), #90 (ANOMALY) and #91 (MULE) as each lands.
DEFAULT_TRAINERS: Mapping[ArtifactKind, Trainer] = {
    ArtifactKind.PRIOR: train_prior_artifact,
    ArtifactKind.ANOMALY: train_anomaly_artifact,
    ArtifactKind.MULE: train_mule_artifact,
}


class LeaseLostError(RuntimeError):
    """The job's lease passed to another worker: stop without storing more."""


class NoDatasetError(RuntimeError):
    """``TRAIN_SENSING`` ran before a dataset was written."""


def _summary(artifact: StoredArtifact) -> dict[str, Any]:
    return {
        "kind": artifact.kind.value,
        "id": str(artifact.id),
        "version": artifact.version,
        "status": artifact.status.value,
        "gate_passed": artifact.gate_passed,
    }


@dataclass(frozen=True, slots=True)
class TrainSensingJob:
    engine: Engine  # as delphi_app
    sessions: sessionmaker[Session]
    clock: Clock
    trainers: Mapping[ArtifactKind, Trainer]

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        wanted = ctx.job.params.get("dataset_id")
        with self.engine.connect() as conn:
            dataset = current_dataset(conn)
            done = artifacts_of_job(conn, ctx.job.id)
        if dataset is None:
            raise NoDatasetError("there is no dataset to train on; generate one first")
        if wanted is not None and UUID(str(wanted)) != dataset.id:
            raise NoDatasetError(f"dataset {wanted} is no longer in the bank ({dataset.id} is)")
        cutoff = (
            history_window(dataset).end
            if ctx.job.params.get("cutoff") == SEED_CUTOFF
            else self.clock.now()
        )
        kinds = list(ArtifactKind)
        stored: list[dict[str, Any]] = []
        skipped: list[str] = []
        not_trained: list[dict[str, str]] = []
        for i, kind in enumerate(kinds):
            if kind in done:
                stored.append(_summary(done[kind]))
                continue
            trainer = self.trainers.get(kind)
            if trainer is None:
                skipped.append(kind.value)
                log.warning("sensing.trainer_missing", kind=kind.value)
                continue
            try:
                with self.engine.connect() as conn:
                    model = trainer(TrainingRequest(conn, dataset, ctx, cutoff))
            except NothingToTrainError as exc:
                # Deterministic: retrying cannot help, and the other kinds may still train.
                not_trained.append({"kind": kind.value, "reason": str(exc)})
                log.warning("sensing.nothing_to_train", kind=kind.value, reason=str(exc))
                continue
            if model.kind is not kind:
                raise ValueError(f"the {kind} trainer returned a {model.kind} model")
            try:
                with self.sessions.begin() as session:
                    artifact = store_artifact(
                        session, self.clock, model, dataset_id=dataset.id, job_id=ctx.job.id
                    )
            except DelphiError as exc:
                if exc.code is not ProblemCode.KB_VALIDATION_FAILED:
                    raise
                # docs/06 §11 (#464): it would break the ACTIVE KB; nothing is stored and the
                # current model stays ACTIVE. Deterministic, as above: the other kinds go on.
                not_trained.append({"kind": kind.value, "reason": exc.detail})
                log.warning("sensing.activation_refused", kind=kind.value, reason=exc.detail)
            else:
                stored.append(_summary(artifact))
            # After a refusal too: a worker that lost the job stops before the next kind.
            if not ctx.report((i + 1) / len(kinds)):
                raise LeaseLostError(f"job {ctx.job.id} is no longer this worker's")
        return {
            "dataset_id": str(dataset.id),
            "cutoff": cutoff.isoformat(),
            "artifacts": stored,
            "skipped": skipped,
            "not_trained": not_trained,
        }


def register_sensing_jobs(
    registry: JobRegistry,
    *,
    engine: Engine,
    sessions: sessionmaker[Session],
    clock: Clock,
    mule_sweep: MuleSweepLimits,
    trainers: Mapping[ArtifactKind, Trainer] = DEFAULT_TRAINERS,
) -> None:
    registry.register(JobType.TRAIN_SENSING, TrainSensingJob(engine, sessions, clock, trainers))
    # docs/13 §6: rescore stale accounts into bank.account_scores, in bounded batches
    registry.register(JobType.MULE_SWEEP, MuleSweepJob(engine, clock, mule_sweep))
