"""The sensing facade for the api and the CLI (docs/04 §4.1 rule 3): asking for a retrain
(`POST /admin/sensing/train`, docs/13 §7), reading the ACTIVE artifacts, and whether the
dataset and the models are ready (`GET /status`, docs/20 §3), which hypotheses each profile's
``p_model`` covers for a KB promotion's open-mass check (``model_hypotheses``, docs/06 §11), the
retrain a worker queues for artifacts it can no longer read (``retrain_obsolete``), the online
inference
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
from delphi.platform.jobs import (
    Enqueued,
    JobRecord,
    JobStatus,
    JobType,
    enqueue,
    get_job,
    list_jobs,
)
from delphi.platform.logging import get_logger
from delphi.platform.tables import jobs
from delphi.sensing.artifacts import (
    ArtifactKind,
    StoredArtifact,
    active_artifacts,
    model_hypotheses,
    obsolete_artifacts,
)
from delphi.sensing.config import FeatureConfig, load_sensing_config
from delphi.sensing.features import build_payment_features
from delphi.sensing.history import load_payment_snapshot
from delphi.sensing.inference import PriorInputs, SensingInference
from delphi.sensing.jobs import SEED_CUTOFF
from delphi.sensing.mule_scores import MuleScores
from delphi.sensing.prior import with_payer_mule
from delphi.sim.api import current_dataset, history_window

log = get_logger(__name__)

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
    "mule_score_fallback",
    "request_training",
    "retrain_obsolete",
    "scout_feature_config",
    "scout_features",
    "with_payer_mule",
]

_ACTIVE = (JobStatus.QUEUED.value, JobStatus.RUNNING.value)


def request_training(
    session: Session,
    clock: Clock,
    *,
    idempotency_key: str,
    created_by: UUID | None,
    cutoff: str | None = None,
) -> Enqueued:
    """Queue ``TRAIN_SENSING`` on the dataset in the bank, in the caller's transaction. A key
    already used returns that job. Otherwise 409 ``INVALID_STATE_TRANSITION`` without a
    dataset, and 409 ``JOB_ALREADY_RUNNING`` while a training job is queued or running.
    ``cutoff`` is the job's ``params.cutoff`` (docs/13 §7); without one it is when the job runs."""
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
        params={"dataset_id": str(dataset.id)} | ({"cutoff": cutoff} if cutoff else {}),
        created_by=created_by,
    )


def retrain_obsolete(session: Session, clock: Clock) -> Enqueued | None:
    """Queue ``TRAIN_SENSING`` when an ACTIVE artifact is in a format this version no longer
    scores with (ADR-0020), in the caller's transaction. The worker calls it at start, so a
    release that changes the format replaces the models by itself, once per set of artifacts.

    Models that learned what the seed's history knew are replaced by models that do too; any
    later cutoff becomes the time the job runs, as for a manual retrain. ``None`` when nothing is
    obsolete, or when training cannot be queued (a job is already queued, or no dataset). A
    retrain that finished without replacing them is not run again: it logs an error, because only
    a manual retrain helps then (docs/23 §9)."""
    obsolete = obsolete_artifacts(session)
    if not obsolete:
        return None
    ids = "-".join(sorted(str(a.id) for a in obsolete.values()))
    dataset = current_dataset(session)
    seeded = dataset is not None and all(
        a.training_cutoff <= history_window(dataset).end for a in obsolete.values()
    )
    try:
        queued = request_training(
            session,
            clock,
            idempotency_key=f"TRAIN_SENSING:obsolete-{ids}",
            created_by=None,
            cutoff=SEED_CUTOFF if seeded else None,
        )
    except DelphiError as exc:
        log.warning("sensing.retrain_not_queued", reason=exc.detail)
        return None
    about = {"kinds": sorted(k.value for k in obsolete), "job": str(queued.job_id)}
    if queued.created:
        log.warning("sensing.retrain_queued", **about)
    elif (job := get_job(session, queued.job_id)) is not None and job.status not in _ACTIVE:
        log.error(
            "sensing.retrain_left_obsolete_models",
            **about,
            status=job.status,
            fix="POST /admin/sensing/train (docs/23 §9)",
        )
    return queued


@dataclass(frozen=True, slots=True)
class Initialisation:
    """What ``GET /status`` reports (docs/16 §2). ``seed_job`` is the seeding job to follow: the
    latest ``GENERATE_DATASET`` until a dataset exists, then the latest ``TRAIN_SENSING``."""

    dataset_ready: bool
    active: dict[ArtifactKind, StoredArtifact]
    seed_job: JobRecord | None
    # ACTIVE, but in a format this version cannot score with (ADR-0020): not ready.
    obsolete: frozenset[ArtifactKind] = frozenset()

    @property
    def missing_models(self) -> list[ArtifactKind]:
        """The kinds with no ACTIVE model that can score."""
        return [k for k in ArtifactKind if k not in self.active or k in self.obsolete]

    @property
    def models_ready(self) -> bool:
        return not self.missing_models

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
        obsolete=frozenset(obsolete_artifacts(session)),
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


def mule_score_fallback() -> float:
    """docs/13 §6: the mule score of an account that has no stored one."""
    return load_sensing_config().features.mule_score_fallback


def scout_feature_config() -> FeatureConfig:
    return load_sensing_config().features


def label_precedence() -> tuple[str, ...]:
    """docs/05 §8's label precedence, highest first, as the sensing trainers apply it, for
    other readers of ``delphi.labels`` (the Scout's backtest)."""
    return tuple(load_sensing_config().prior.label_precedence)
