"""``LLM_TYPOLOGY_DESCRIPTION``: a candidate cluster's suggested name and description (docs/11
§2, docs/15 §1, FR-SCT-02, #530).

A Scout run queues one job per cluster it writes (``enqueue_description``, in the run's
transaction, keyed by the cluster). The handler builds the docs/15 §7 payload,
``{record_id, suggested_name, stats: {cases, traits: [str]}}``, from the stored cluster (its id,
the run's template name, its size and its distinguishing features), asks ``LlmService`` for the text
(the model, or the template: the fallback chain and its log are the service's) and stores the
name, the description and their source on the cluster, then publishes `scout.cluster.updated`.

The suggestion is for the FDE, who decides whether the cluster becomes a typology: it changes no
draft and decides nothing (ADR-0004). A queueing failure is logged and never fails the run; a
job that ends without text leaves the columns NULL, and the Scout screen shows the template name.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from delphi.llm.port import Purpose
from delphi.llm.service import LlmService
from delphi.platform.clock import Clock
from delphi.platform.events import EventType, publish
from delphi.platform.jobs import JobContext, JobType, enqueue
from delphi.platform.logging import get_logger
from delphi.scout.tables import scout_clusters

log = get_logger(__name__)


def description_key(cluster_id: UUID) -> str:
    return f"typology-description:{cluster_id}"


def enqueue_description(
    session: Session, clock: Clock, cluster_id: UUID, suggested_name: str
) -> None:
    """Queue the cluster's job in the run's transaction, with its template name (docs/11 §2),
    in a savepoint: a failure is logged and never fails the run (#530)."""
    try:
        with session.begin_nested():
            enqueue(
                session,
                clock,
                JobType.LLM_TYPOLOGY_DESCRIPTION,
                idempotency_key=description_key(cluster_id),
                params={"cluster_id": str(cluster_id), "suggested_name": suggested_name},
            )
    except Exception:
        log.exception("scout.description_enqueue_failed", cluster_id=str(cluster_id))


def _trait(feature: Mapping[str, Any]) -> str:
    """One distinguishing feature in words, with the numbers the cluster stored."""
    name = str(feature.get("feature"))
    cluster, reference = feature.get("cluster_mean"), feature.get("reference_mean")
    if cluster is None or reference is None:
        return name
    return f"{name}: {cluster} in the cluster against {reference} in known typologies"


def description_payload(row: Any, suggested_name: str) -> dict[str, Any]:
    """docs/15 §7: ``{record_id, suggested_name, stats: {cases, traits: [str]}}``."""
    stored = row.distinguishing_features or {}
    features = stored.get("features", []) if isinstance(stored, Mapping) else []
    return {
        "record_id": str(row.id),
        "suggested_name": suggested_name,
        "stats": {
            "cases": int(row.size),
            "traits": [_trait(f) for f in features if isinstance(f, Mapping)],
        },
    }


@dataclass(frozen=True, slots=True)
class TypologyDescriptionJob:
    """``LLM_TYPOLOGY_DESCRIPTION``: ``params = {"cluster_id": …, "suggested_name": …}``."""

    sessions: sessionmaker[Session]
    llm: LlmService

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        cluster_id = UUID(str(ctx.job.params["cluster_id"]))
        c = scout_clusters.c
        with self.sessions() as session:
            row = session.execute(select(scout_clusters).where(c.id == cluster_id)).one_or_none()
        if row is None or row.description is not None:  # gone (a demo reset), or written
            return {"written": False}
        payload = description_payload(row, str(ctx.job.params["suggested_name"]))
        generated = self.llm.generate(Purpose.TYPOLOGY_DESCRIPTION, payload)
        if generated.parsed is None or generated.source is None:
            return {"written": False, "source": None}
        source = generated.source.value
        with self.sessions.begin() as session:
            if not ctx.owns(session):  # the model call outlived the lease: write nothing
                return {"written": False, "source": source}
            written = session.execute(
                update(scout_clusters)
                .where(c.id == cluster_id, c.description.is_(None))
                .values(
                    described_name=str(getattr(generated.parsed, "name", "")),
                    description=str(getattr(generated.parsed, "description", "")),
                    description_source=source,
                )
                .returning(c.run_id)
            ).scalar_one_or_none()
            if written is not None:
                publish(
                    session,
                    EventType.SCOUT_CLUSTER_UPDATED,
                    str(cluster_id),
                    {"run_id": str(written), "cluster_id": str(cluster_id)},
                )
        return {"written": written is not None, "source": source}
