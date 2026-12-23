"""Sensing model artifacts and their lifecycle (docs/13 §4, §7, FR-SNS-06, #88).

A trainer turns a dataset into a ``TrainedModel``: the joblib blob, the metrics its gate read,
the feature list, the training cutoff and whether the gate passed. ``store_artifact`` keeps every
one, and decides what becomes ACTIVE:

- the gate passed: the new artifact is ACTIVE, and the previous ACTIVE one of its kind RETIRED;
- the gate failed and an ACTIVE artifact of its kind exists: the new one is FAILED_GATE, and the
  previous one stays ACTIVE;
- the gate failed and none exists (the first training): it is activated anyway with
  ``gate_passed = false``, because the demo must always have a model; ``/status`` reports it so
  the Overview page shows "sensing below quality gate". An ACTIVE artifact in an obsolete format
  (``obsolete_artifacts``) counts as none: nothing can score with it.

An activation must keep the ACTIVE KB valid: under the sensing models ACTIVE once it lands, the
KB-only typologies' open_mass_share values must still sum to at most 0.9 (docs/06 §11, #464).
A PRIOR model with fewer classes leaves more typologies KB-only. Otherwise ``store_artifact``
raises 422 ``KB_VALIDATION_FAILED`` and the caller's transaction stores nothing: the current
artifact stays ACTIVE. It takes the KB lifecycle lock first, as a KB promotion does, so the two
checks never pass against each other's old state.

Each activation publishes ``artifact.activated``, so the api and the worker reload the model.
Reading a blob checks its SHA-256, so an edited row is refused instead of unpickled.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Column,
    Connection,
    DateTime,
    Integer,
    LargeBinary,
    MetaData,
    Table,
    Text,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from delphi.kb.lifecycle import lifecycle_lock
from delphi.kb.store import active_version
from delphi.kb.validate import open_mass_sum_issues
from delphi.platform.audit import ActorType, record
from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.events import EventType, publish
from delphi.platform.ids import uuid7
from delphi.platform.locks import MODEL_ARTIFACT_LOCK_KEY
from delphi.platform.logging import get_logger
from delphi.sensing.boosting import ObsoleteArtifactError
from delphi.sensing.config import load_sensing_config
from delphi.sensing.mule import MuleModel
from delphi.sensing.prior import PriorModel

log = get_logger(__name__)

metadata = MetaData(schema="delphi")

model_artifacts = Table(
    "model_artifacts",
    metadata,
    Column("id", PgUUID(as_uuid=True), primary_key=True),
    Column("kind", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("gate_passed", Boolean, nullable=False),
    Column("dataset_id", PgUUID(as_uuid=True)),
    Column("job_id", PgUUID(as_uuid=True)),
    Column("trained_at", DateTime(timezone=True), nullable=False),
    Column("training_cutoff", DateTime(timezone=True), nullable=False),
    Column("metrics", JSONB, nullable=False),
    Column("feature_list", JSONB, nullable=False),
    Column("blob", LargeBinary, nullable=False),
    Column("sha256", LargeBinary, nullable=False),
    Column("activated_at", DateTime(timezone=True)),
    Column("retired_at", DateTime(timezone=True)),
)


class ArtifactKind(StrEnum):
    """The sensing models (docs/13 §1)."""

    PRIOR = "PRIOR"
    ANOMALY = "ANOMALY"
    MULE = "MULE"


class ArtifactStatus(StrEnum):
    ACTIVE = "ACTIVE"
    RETIRED = "RETIRED"
    FAILED_GATE = "FAILED_GATE"


class ArtifactIntegrityError(RuntimeError):
    """A stored blob that no longer matches its SHA-256."""


@dataclass(frozen=True, slots=True)
class TrainedModel:
    """What a trainer hands back. ``metrics`` must be JSON-serialisable."""

    kind: ArtifactKind
    blob: bytes
    metrics: Mapping[str, Any]
    feature_list: Sequence[str]
    training_cutoff: datetime
    gate_passed: bool
    gate_reasons: tuple[str, ...] = field(default=())


@dataclass(frozen=True, slots=True)
class StoredArtifact:
    """An artifact row without its blob."""

    id: UUID
    kind: ArtifactKind
    version: int
    status: ArtifactStatus
    gate_passed: bool
    dataset_id: UUID | None
    job_id: UUID | None
    trained_at: datetime
    training_cutoff: datetime
    metrics: Mapping[str, Any]
    feature_list: tuple[str, ...]
    sha256: str
    activated_at: datetime | None

    @staticmethod
    def of(row: Any) -> StoredArtifact:
        return StoredArtifact(
            id=row.id,
            kind=ArtifactKind(row.kind),
            version=row.version,
            status=ArtifactStatus(row.status),
            gate_passed=row.gate_passed,
            dataset_id=row.dataset_id,
            job_id=row.job_id,
            trained_at=row.trained_at,
            training_cutoff=row.training_cutoff,
            metrics=dict(row.metrics),
            feature_list=tuple(row.feature_list),
            sha256=bytes(row.sha256).hex(),
            activated_at=row.activated_at,
        )


_META = [c for c in model_artifacts.columns if c.name != "blob"]


def store_artifact(
    session: Session,
    clock: Clock,
    model: TrainedModel,
    *,
    dataset_id: UUID | None,
    job_id: UUID | None,
) -> StoredArtifact:
    """Store ``model`` in the caller's transaction and apply the gate rules (module docstring).
    422 ``KB_VALIDATION_FAILED`` when activating it would break the ACTIVE KB's open-mass sum."""
    # Before any read: a KB promotion holds it while it reads the ACTIVE models (docs/06 §11),
    # and the demo reset takes it before its table locks.
    lifecycle_lock(session)
    session.execute(select(func.pg_advisory_xact_lock(MODEL_ARTIFACT_LOCK_KEY)))
    a = model_artifacts.c
    now = clock.now()
    current = session.execute(
        select(a.id).where(a.kind == model.kind.value, a.status == ArtifactStatus.ACTIVE.value)
    ).scalar_one_or_none()
    version = (
        session.execute(select(func.max(a.version)).where(a.kind == model.kind.value)).scalar_one()
        or 0
    ) + 1
    activate = model.gate_passed or current is None or model.kind in obsolete_artifacts(session)
    if activate:
        _check_open_mass(session, model)
    if activate and current is not None:
        session.execute(
            update(model_artifacts)
            .where(a.id == current)
            .values(status=ArtifactStatus.RETIRED.value, retired_at=now)
        )
    status = ArtifactStatus.ACTIVE if activate else ArtifactStatus.FAILED_GATE
    artifact_id = uuid7(unix_ms=int(now.timestamp() * 1000))
    session.execute(
        model_artifacts.insert().values(
            id=artifact_id,
            kind=model.kind.value,
            version=version,
            status=status.value,
            gate_passed=model.gate_passed,
            dataset_id=dataset_id,
            job_id=job_id,
            trained_at=now,
            training_cutoff=model.training_cutoff,
            metrics=dict(model.metrics),
            feature_list=list(model.feature_list),
            blob=model.blob,
            sha256=hashlib.sha256(model.blob).digest(),
            activated_at=now if activate else None,
        )
    )
    payload = {
        "kind": model.kind.value,
        "version": version,
        "status": status.value,
        "gate_passed": model.gate_passed,
        "gate_reasons": list(model.gate_reasons),
    }
    record(
        session,
        clock,
        actor_type=ActorType.JOB,
        actor_id=str(job_id) if job_id is not None else None,
        action="sensing.artifact.stored",
        entity_type="model_artifact",
        entity_id=str(artifact_id),
        payload=payload,
    )
    if activate:
        publish(session, EventType.ARTIFACT_ACTIVATED, str(artifact_id), payload)
        if not model.gate_passed:
            log.warning("sensing.artifact_below_gate", **payload)
    row = session.execute(select(*_META).where(a.id == artifact_id)).one()
    return StoredArtifact.of(row)


def active_artifacts(conn: Connection | Session) -> dict[ArtifactKind, StoredArtifact]:
    """The ACTIVE artifact of each kind that has one."""
    rows = conn.execute(
        select(*_META).where(model_artifacts.c.status == ArtifactStatus.ACTIVE.value)
    ).all()
    return {ArtifactKind(r.kind): StoredArtifact.of(r) for r in rows}


def active_artifact_ids(conn: Connection | Session) -> dict[ArtifactKind, UUID]:
    """The id of each kind's ACTIVE artifact: the cheap check an inference cache runs per call."""
    a = model_artifacts.c
    rows = conn.execute(select(a.kind, a.id).where(a.status == ArtifactStatus.ACTIVE.value)).all()
    return {ArtifactKind(r.kind): r.id for r in rows}


_READERS: Mapping[ArtifactKind, Callable[[bytes], object]] = {
    ArtifactKind.PRIOR: PriorModel.from_bytes,
    ArtifactKind.MULE: MuleModel.from_bytes,
}


# Whether an artifact is obsolete, by its id. A stored blob never changes and neither does this
# version's reader, so each is read once per process: ``/status`` and every feature endpoint ask.
_obsolete_by_id: dict[UUID, bool] = {}


def obsolete_artifacts(conn: Connection | Session) -> dict[ArtifactKind, StoredArtifact]:
    """The ACTIVE artifacts stored in a format this version no longer scores with (ADR-0020), so
    their kinds need a retrain. A blob that is damaged instead is not one of them."""
    return {
        kind: artifact
        for kind, artifact in active_artifacts(conn).items()
        if _is_obsolete(conn, artifact)
    }


def _is_obsolete(conn: Connection | Session, artifact: StoredArtifact) -> bool:
    if (read := _READERS.get(artifact.kind)) is None:
        return False
    if (known := _obsolete_by_id.get(artifact.id)) is not None:
        return known
    obsolete = False
    try:
        read(load_blob(conn, artifact.id))
    except ObsoleteArtifactError:
        obsolete = True
    except SQLAlchemyError:
        raise  # the database, not the blob: nothing to remember
    except Exception as exc:  # a bad checksum, or anything unpickling garbage can raise
        log.error("sensing.artifact_unreadable", artifact=str(artifact.id), exc_info=exc)
    _obsolete_by_id[artifact.id] = obsolete
    return obsolete


def artifacts_of_job(
    conn: Connection | Session, job_id: UUID
) -> dict[ArtifactKind, StoredArtifact]:
    """What a ``TRAIN_SENSING`` job stored already, so a retried job doesn't train twice."""
    rows = conn.execute(select(*_META).where(model_artifacts.c.job_id == job_id)).all()
    return {ArtifactKind(r.kind): StoredArtifact.of(r) for r in rows}


def load_blob(conn: Connection | Session, artifact_id: UUID) -> bytes:
    """The artifact's blob, after checking its SHA-256. Load it only from this table."""
    row = conn.execute(
        select(model_artifacts.c.blob, model_artifacts.c.sha256).where(
            model_artifacts.c.id == artifact_id
        )
    ).one()
    blob = bytes(row.blob)
    if hashlib.sha256(blob).digest() != bytes(row.sha256):
        raise ArtifactIntegrityError(f"model artifact {artifact_id}: the blob fails its SHA-256")
    return blob


# The profiles that build a prior from ``p_model`` (docs/06 §11). CASE_PAYMENT_HOLD builds none:
# a payment case opens from its session's posterior.
GUARDIAN_PROFILE = "GUARDIAN_PAYMENT"
ACCOUNT_REVIEW_PROFILE = "CASE_ACCOUNT_REVIEW"
GENUINE, MULE = "GENUINE", "MULE"


def _active_prior_classes(session: Session, artifact_id: UUID) -> Collection[str]:
    """The ACTIVE PRIOR artifact's classes. One whose blob fails its SHA-256 or can't be decoded
    gives the configured classes instead, with an error logged (#477): the Guardian can't score
    with it either, so the check must not block the rollback or activation that recovers."""
    try:
        return PriorModel.classes_of(load_blob(session, artifact_id))
    except Exception as exc:  # a bad checksum, or anything unpickling garbage can raise
        log.error("sensing.prior_unreadable", artifact=str(artifact_id), exc_info=exc)
        return load_sensing_config().prior.classes


def model_hypotheses(
    session: Session, *, activating: TrainedModel | None = None
) -> dict[str, frozenset[str]]:
    """The hypotheses each prior-building profile's ``p_model`` covers under the sensing models
    ACTIVE now, or once ``activating`` replaces the ACTIVE one of its kind (docs/06 §11):

    - ``GUARDIAN_PAYMENT``: the PRIOR artifact's classes, plus MULE while a MULE scorer is
      ACTIVE (``with_payer_mule``). Before a PRIOR model is trained, the configured classes it will
      have: the Guardian scores nothing until then.
    - ``CASE_ACCOUNT_REVIEW``: MULE and GENUINE, from the mule scorer (or its docs/13 §6
      fallback).
    """
    active = active_artifact_ids(session)
    if activating is not None and activating.kind is ArtifactKind.PRIOR:
        classes: Collection[str] = PriorModel.classes_of(activating.blob)
    elif (prior := active.get(ArtifactKind.PRIOR)) is not None:
        classes = _active_prior_classes(session, prior)
    else:
        classes = load_sensing_config().prior.classes
    scorer = ArtifactKind.MULE in active or (
        activating is not None and activating.kind is ArtifactKind.MULE
    )
    return {
        GUARDIAN_PROFILE: frozenset(classes) | ({MULE} if scorer else frozenset()),
        ACCOUNT_REVIEW_PROFILE: frozenset({MULE, GENUINE}),
    }


def _check_open_mass(session: Session, model: TrainedModel) -> None:
    """docs/06 §11 (#464): refuse an activation that would leave the ACTIVE KB's KB-only
    typologies sharing more than 0.9 of the open mass."""
    kb = active_version(session)
    if kb is None:  # before ``delphi migrate`` loads KB v1: nothing to keep valid
        return
    issues = open_mass_sum_issues(kb.kb, model_hypotheses(session, activating=model))
    if issues:
        raise DelphiError(
            f"A {model.kind.value} model with these classes cannot be activated under KB version "
            f"{kb.id}: "
            + "; ".join(f"{i.path}: {i.message}" for i in issues)
            + " (docs/06 §11). Lower an open_mass_share, or train a model that covers one of them.",
            code=ProblemCode.KB_VALIDATION_FAILED,
        )
