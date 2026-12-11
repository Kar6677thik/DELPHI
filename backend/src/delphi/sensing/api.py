"""The sensing facade for the api and the CLI (docs/04 §4.1 rule 3): asking for a retrain
(`POST /admin/sensing/train`, docs/13 §7), reading the ACTIVE artifacts, and whether the
dataset and the models are ready (`GET /status`, docs/20 §3), which hypotheses each profile's
``p_model`` covers for a KB promotion's open-mass check (``model_hypotheses``, docs/06 §11), the
online inference
(``SensingInference``: the Guardian's ``PriorPort`` and ``p_mule(account)``, docs/13 §1, §7), and
building the Guardian's ``p_model`` with the payer's mule score (``with_payer_mule``,
docs/06 §11)."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Connection, select
from sqlalchemy.orm import Session

from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, InvalidStateTransitionError, ProblemCode
from delphi.platform.jobs import Enqueued, JobRecord, JobStatus, JobType, enqueue, list_jobs
from delphi.platform.tables import jobs
from delphi.sensing.artifacts import (
    ArtifactKind,
    StoredArtifact,
    active_artifact_ids,
    active_artifacts,
    load_blob,
)
from delphi.sensing.config import FeatureConfig, load_sensing_config
from delphi.sensing.features import build_payment_features
from delphi.sensing.history import load_payment_snapshot
from delphi.sensing.inference import PriorInputs, SensingInference
from delphi.sensing.mule_scores import MuleScores
from delphi.sensing.prior import PriorModel, with_payer_mule
from delphi.sim.api import current_dataset

__all__ = [
    "ArtifactKind",
    "FeatureConfig",
    "Initialisation",
    "MuleScores",
    "PriorInputs",
    "SensingInference",
    "StoredArtifact",
    "active_artifacts",
    "initialisation",
    "label_precedence",
    "model_hypotheses",
    "request_training",
    "scout_feature_config",
    "scout_features",
    "with_payer_mule",
]

_ACTIVE = (JobStatus.QUEUED.value, JobStatus.RUNNING.value)


def request_training(
    session: Session, clock: Clock, *, idempotency_key: str, created_by: UUID | None
) -> Enqueued:
    """Queue ``TRAIN_SENSING`` on the dataset in the bank, in the caller's transaction. A key
    already used returns that job. Otherwise 409 ``INVALID_STATE_TRANSITION`` without a
    dataset, and 409 ``JOB_ALREADY_RUNNING`` while a training job is queued or running."""
    known = session.execute(
        select(jobs.c.id).where(jobs.c.idempotency_key == idempotency_key)
    ).scalar_one_or_none()
    if known is not None:
        return Enqueued(known, created=False)
    dataset = current_dataset(session)
    if dataset is None:
        raise InvalidStateTransitionError("There is no dataset to train on; generate one first.")
    running = session.execute(
        select(jobs.c.id).where(
            jobs.c.type == JobType.TRAIN_SENSING.value, jobs.c.status.in_(_ACTIVE)
        )
    ).scalar_one_or_none()
    if running is not None:
        raise DelphiError(
            f"Sensing models are already being trained (job {running}).",
            code=ProblemCode.JOB_ALREADY_RUNNING,
        )
    return enqueue(
        session,
        clock,
        JobType.TRAIN_SENSING,
        idempotency_key=idempotency_key,
        params={"dataset_id": str(dataset.id)},
        created_by=created_by,
    )


@dataclass(frozen=True, slots=True)
class Initialisation:
    """What ``GET /status`` reports (docs/16 §2). ``seed_job`` is the seeding job to follow: the
    latest ``GENERATE_DATASET`` until a dataset exists, then the latest ``TRAIN_SENSING``."""

    dataset_ready: bool
    active: dict[ArtifactKind, StoredArtifact]
    seed_job: JobRecord | None

    @property
    def models_ready(self) -> bool:
        return set(self.active) == set(ArtifactKind)

    @property
    def below_gate(self) -> list[ArtifactKind]:
        return [k for k, a in self.active.items() if not a.gate_passed]

    @property
    def ready(self) -> bool:
        return self.dataset_ready and self.models_ready


def initialisation(session: Session) -> Initialisation:
    dataset_ready = current_dataset(session) is not None
    following = JobType.TRAIN_SENSING if dataset_ready else JobType.GENERATE_DATASET
    latest = list_jobs(session, limit=1, job_type=following.value)
    return Initialisation(
        dataset_ready=dataset_ready,
        active=active_artifacts(session),
        seed_job=latest[0] if latest else None,
    )


def scout_features(
    conn: Connection, payment_id: UUID, config: FeatureConfig | None = None
) -> dict[str, float] | None:
    """docs/13 §3's payment features marked ``scout`` (all of them), as of the payment's
    initiation, for the Scout (docs/11 §2). The channel one-hot is left out: the Scout encodes the
    channel itself. ``None`` for a payment the bank cannot build features for. A caller scoring
    many payments passes ``config`` (``scout_feature_config()``), so the YAML is parsed once."""
    config = config or scout_feature_config()
    try:
        payment, history = load_payment_snapshot(conn, payment_id, config)
    except LookupError:
        return None
    features = build_payment_features(payment, history, config)
    return {k: v for k, v in features.items() if not k.startswith("channel_")}


def scout_feature_config() -> FeatureConfig:
    return load_sensing_config().features


def label_precedence() -> tuple[str, ...]:
    """docs/05 §8's label precedence, highest first, as the sensing trainers apply it, for
    other readers of ``delphi.labels`` (the Scout's backtest)."""
    return tuple(load_sensing_config().prior.label_precedence)


# The profiles that build a prior from ``p_model`` (docs/06 §11). CASE_PAYMENT_HOLD builds none:
# a payment case opens from its session's posterior.
GUARDIAN_PROFILE = "GUARDIAN_PAYMENT"
ACCOUNT_REVIEW_PROFILE = "CASE_ACCOUNT_REVIEW"
GENUINE, MULE = "GENUINE", "MULE"


def model_hypotheses(session: Session) -> dict[str, frozenset[str]]:
    """The hypotheses each prior-building profile's ``p_model`` covers under the sensing models
    ACTIVE now (docs/06 §11), for a KB promotion's open-mass check (``kb.lifecycle``):

    - ``GUARDIAN_PAYMENT``: the ACTIVE PRIOR artifact's classes, plus MULE while a MULE scorer is
      ACTIVE (``with_payer_mule``). Before a PRIOR model is trained, the configured classes it will
      have: the Guardian scores nothing until then.
    - ``CASE_ACCOUNT_REVIEW``: MULE and GENUINE, from the mule scorer (or its docs/13 §6
      fallback).
    """
    active = active_artifact_ids(session)
    prior = active.get(ArtifactKind.PRIOR)
    classes = (
        PriorModel.classes_of(load_blob(session, prior))
        if prior is not None
        else tuple(load_sensing_config().prior.classes)
    )
    mule = {MULE} if ArtifactKind.MULE in active else set()
    return {
        GUARDIAN_PROFILE: frozenset(classes) | mule,
        ACCOUNT_REVIEW_PROFILE: frozenset({MULE, GENUINE}),
    }
