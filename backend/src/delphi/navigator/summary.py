"""The case summary at the top of the DD pack (docs/15 §1, docs/09 §7, FR-NAV-11, #530).

Asking for a case's DD pack asks for its summary. ``request_summary`` returns the stored summary
when it covers the case's current evidence records. Otherwise it queues ``LLM_CASE_SUMMARY`` for
those records (once per set: the idempotency key names them) and says the summary is pending.
The job (``navigator.jobs.CaseSummaryJob``) builds the docs/15 §7 payload,
``{records: [<narrative payload>, …]}``, asks ``LlmService`` for the text (the model, or the
template that joins the records' narratives) and stores it here with its source and citations.

The summary is not one of the pack's nine sections, so it never makes a pack incomplete, and a
pending or failed job never blocks the pack. The text is for a person to read: it decides
nothing (ADR-0004).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy import text as sql
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from delphi.navigator.ddpack import AI, TEMPLATE
from delphi.navigator.tables import case_summaries, cases, evidence_records
from delphi.platform.clock import Clock
from delphi.platform.ddpack import DdPack
from delphi.platform.events import EventType, publish
from delphi.platform.jobs import JobStatus, JobType, enqueue, requeue_failed
from delphi.platform.logging import get_logger
from delphi.platform.tables import jobs

log = get_logger(__name__)

PENDING_NOTE = "The summary is being written."
UNAVAILABLE_NOTE = "The summary could not be written."
_DIGEST_CHARS = 32


class SummaryStatus(StrEnum):
    READY = "READY"  # written for the case's current records
    PENDING = "PENDING"  # its job is queued or running
    UNAVAILABLE = "UNAVAILABLE"  # its job ended without text: the pack goes on without one


def summary_key(case_id: UUID, record_ids: Sequence[str]) -> str:
    """The job's idempotency key: one job per case and set of current records."""
    digest = hashlib.sha256(",".join(record_ids).encode()).hexdigest()[:_DIGEST_CHARS]
    return f"case-summary:{case_id}:{digest}"


def current_records(session: Session, case_id: UUID) -> list[Any]:
    """The case's current (not superseded) records, oldest first, as the DD pack lists them."""
    e = evidence_records.c
    return list(
        session.execute(
            select(e.id, e.source_key)
            .where(e.case_id == case_id, e.superseded_by.is_(None))
            .order_by(e.requested_at, e.id)
        )
    )


def stored_summary(session: Session, case_id: UUID) -> Any:
    return session.execute(
        select(case_summaries).where(case_summaries.c.case_id == case_id)
    ).one_or_none()


def _view(status: SummaryStatus, note: str | None = None) -> dict[str, Any]:
    return {
        "status": status.value,
        "source": None,
        "label": None,
        "text": None,
        "citations": [],
        "note": note,
    }


def _ready(row: Any, sources: Mapping[str, str]) -> dict[str, Any]:
    return {
        "status": SummaryStatus.READY.value,
        "source": row.source,
        "label": AI if row.source == "LLM" else TEMPLATE,
        "text": row.summary,
        "citations": [{"record_id": str(c), "source": sources.get(str(c))} for c in row.citations],
        "note": None,
    }


def request_summary(session: Session, clock: Clock, case_id: UUID) -> dict[str, Any] | None:
    """The summary the DD pack shows, in the caller's transaction; None for a case with no
    evidence (nothing to summarise). Queues the job when the case has none for its current
    records, and queues a FAILED one again. A failure here is logged and gives an UNAVAILABLE
    summary: it never blocks the pack (docs/09 §7)."""
    try:
        with session.begin_nested():  # a failure must not abort the caller's transaction
            return _request(session, clock, case_id)
    except Exception:
        log.exception("navigator.case_summary_request_failed", case_id=str(case_id))
        return _view(SummaryStatus.UNAVAILABLE, UNAVAILABLE_NOTE)


def with_summary(session: Session, clock: Clock, pack: DdPack) -> DdPack:
    """The case's DD pack with its summary at the top (``request_summary``)."""
    return replace(pack, summary=request_summary(session, clock, pack.subject_id))


def _request(session: Session, clock: Clock, case_id: UUID) -> dict[str, Any] | None:
    records = current_records(session, case_id)
    if not records:
        return None
    ids = [str(r.id) for r in records]
    stored = stored_summary(session, case_id)
    if stored is not None and list(stored.record_ids) == ids:
        return _ready(stored, {str(r.id): r.source_key for r in records})
    queued = enqueue(
        session,
        clock,
        JobType.LLM_CASE_SUMMARY,
        idempotency_key=summary_key(case_id, ids),
        params={"case_id": str(case_id), "record_ids": ids},
    )
    if not queued.created:
        status = session.execute(
            select(jobs.c.status).where(jobs.c.id == queued.job_id)
        ).scalar_one()
        if status == JobStatus.FAILED.value and requeue_failed(session, clock, queued.job_id):
            return _view(SummaryStatus.PENDING, PENDING_NOTE)
        if status in (JobStatus.SUCCEEDED.value, JobStatus.CANCELLED.value):
            return _view(SummaryStatus.UNAVAILABLE, UNAVAILABLE_NOTE)
    return _view(SummaryStatus.PENDING, PENDING_NOTE)


def write_summary(
    session: Session,
    case_id: UUID,
    record_ids: Sequence[str],
    *,
    text: str,
    source: str,
    citations: Sequence[str],
    now: datetime,
) -> bool:
    """Store the summary of ``record_ids`` and publish `case.updated`, in the caller's
    transaction. False (nothing written) when they are no longer the case's current records, or
    their summary is already stored (a retried job).

    The case row is locked before the records are read, as the evidence fetch does, so a fetch
    that changes the records is serialised with this write: a summary of an older set never
    lands after a newer one (#229's order: case, then evidence).

    ``case_summaries`` is locked before the case row: the demo reset takes its table locks in
    name order, ``case_summaries`` before ``cases``, so a write that took the case row first
    could deadlock with a reset (#547 review). In this order the write waits for the reset."""
    session.execute(sql("LOCK TABLE delphi.case_summaries IN ROW EXCLUSIVE MODE"))
    session.execute(select(cases.c.id).where(cases.c.id == case_id).with_for_update())
    ids = list(record_ids)
    if [str(r.id) for r in current_records(session, case_id)] != ids:
        return False
    stored = stored_summary(session, case_id)
    if stored is not None and list(stored.record_ids) == ids:
        return False
    values = {
        "record_ids": ids,
        "summary": text,
        "source": source,
        "citations": [str(c) for c in citations],
        "updated_at": now,
    }
    session.execute(
        insert(case_summaries)
        .values(case_id=case_id, created_at=now, **values)
        .on_conflict_do_update(index_elements=[case_summaries.c.case_id], set_=values)
    )
    # The DD pack is read through the case's queries, which case.updated refreshes (docs/16 §3).
    publish(session, EventType.CASE_UPDATED, str(case_id), {"case_id": str(case_id)})
    return True
