"""The Navigator's jobs (docs/04 §5.4): ``LLM_NARRATIVE``, the evidence card's narrative, and
``LLM_CASE_SUMMARY``, the paragraph at the top of the DD pack (``delphi.navigator.summary``).

The evidence fetch enqueues one per new record (docs/09 §3). The handler builds the docs/15 §7
payload from the record (the adapter's facts, a pseudonymous subject, the case's ``as_of``),
asks ``LlmService`` for the text (the model, or the source's template: the fallback chain and
its log are the service's), stores it on the record with its source and citations, and
publishes `evidence.narrative_ready`. It never changes an outcome or a posterior (ADR-0004).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from delphi.kb.store import get_version
from delphi.llm.minimise import pseudonym
from delphi.llm.port import Purpose
from delphi.llm.service import LlmService
from delphi.navigator.campaign_store import CampaignRecomputeJob
from delphi.navigator.campaign_store import Limits as CampaignLimits
from delphi.navigator.ddpack import GuardianTrail, refresh_complete
from delphi.navigator.evidence import narrative_subject
from delphi.navigator.reviews import AccountReviewSweepJob, SweepLimits
from delphi.navigator.store import get_case
from delphi.navigator.summary import current_records, stored_summary, write_summary
from delphi.navigator.tables import cases, evidence_records
from delphi.platform.clock import Clock
from delphi.platform.events import EventType, publish
from delphi.platform.jobs import JobContext, JobRegistry, JobType


def narrative_payload(session: Session, record_id: UUID) -> dict[str, Any] | None:
    """docs/15 §7: ``{source_key, record_id, subject, as_of, facts}``; ``None`` if the record is
    gone or already has its narrative."""
    row = session.execute(
        select(evidence_records).where(evidence_records.c.id == record_id)
    ).one_or_none()
    if row is None or row.narrative is not None:
        return None
    return _record_payload(session, row)


def _record_payload(session: Session, row: Any) -> dict[str, Any]:
    case = get_case(session, row.case_id)
    assert case is not None
    version = get_version(session, case.kb_version_id)
    assert version is not None
    account, as_of = narrative_subject(session, case, version.kb.sources[row.source_key].subject)
    return {
        "source_key": row.source_key,
        "record_id": str(row.id),
        "subject": pseudonym("ACC", account) if account is not None else "the customer",
        "as_of": as_of.isoformat(),
        "facts": dict(row.raw),
    }


@dataclass(frozen=True, slots=True)
class NarrativeJob:
    """``LLM_NARRATIVE``: ``params = {"evidence_record_id": …}``."""

    sessions: sessionmaker[Session]
    llm: LlmService
    trail: GuardianTrail | None = None  # the case's Guardian session trail (DD pack, docs/09 §7)

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        record_id = UUID(str(ctx.job.params["evidence_record_id"]))
        with self.sessions() as session:
            payload = narrative_payload(session, record_id)
        if payload is None:
            return {"written": False}
        generated = self.llm.generate(Purpose.EVIDENCE_NARRATIVE, payload)
        if generated.parsed is None or generated.source is None:
            return {"written": False, "source": None}
        text = getattr(generated.parsed, "finding", "")
        citations = list(getattr(generated.parsed, "citations", []))
        with self.sessions.begin() as session:
            case_id = write_narrative(
                session,
                record_id,
                text=text,
                source=generated.source.value,
                citations=citations,
                trail=self.trail,
            )
        return {"written": case_id is not None, "source": generated.source.value}


def summary_payload(
    session: Session, case_id: UUID, record_ids: list[str]
) -> dict[str, Any] | None:
    """docs/15 §7: ``{records: [<narrative payload>, …]}``, oldest first; ``None`` when
    ``record_ids`` are no longer the case's current records (a newer set has its own job), or
    their summary is already stored."""
    if [str(r.id) for r in current_records(session, case_id)] != record_ids:
        return None
    stored = stored_summary(session, case_id)
    if stored is not None and list(stored.record_ids) == record_ids:
        return None
    rows = {
        str(r.id): r
        for r in session.execute(
            select(evidence_records).where(evidence_records.c.id.in_([UUID(i) for i in record_ids]))
        )
    }
    return {"records": [_record_payload(session, rows[i]) for i in record_ids]}


@dataclass(frozen=True, slots=True)
class CaseSummaryJob:
    """``LLM_CASE_SUMMARY``: ``params = {"case_id": …, "record_ids": [<current records>]}``,
    queued by the DD pack request (``navigator.summary.request_summary``)."""

    sessions: sessionmaker[Session]
    llm: LlmService
    clock: Clock

    def __call__(self, ctx: JobContext) -> Mapping[str, Any] | None:
        case_id = UUID(str(ctx.job.params["case_id"]))
        record_ids = [str(r) for r in ctx.job.params["record_ids"]]
        with self.sessions() as session:
            payload = summary_payload(session, case_id, record_ids)
        if payload is None:
            return {"written": False}
        generated = self.llm.generate(Purpose.CASE_SUMMARY, payload)
        if generated.parsed is None or generated.source is None:
            return {"written": False, "source": None}
        source = generated.source.value
        with self.sessions.begin() as session:
            if not ctx.owns(session):  # the model call outlived the lease: write nothing
                return {"written": False, "source": source}
            written = write_summary(
                session,
                case_id,
                record_ids,
                text=str(getattr(generated.parsed, "summary", "")),
                source=source,
                citations=[str(c) for c in getattr(generated.parsed, "citations", [])],
                now=self.clock.now(),
            )
        return {"written": written, "source": source}


def write_narrative(
    session: Session,
    record_id: UUID,
    *,
    text: str,
    source: str,
    citations: list[Any],
    trail: GuardianTrail | None,
) -> UUID | None:
    """Store a record's narrative (once), recompute its case's DD pack flag and publish
    `evidence.narrative_ready`, in the caller's transaction. Returns the case, or None when the
    record is gone or already has its narrative.

    The case row is locked first (#229), in the order the evidence fetch and the disposition use
    (case, then evidence), so a disposition racing this narrative is serialised with it: whichever
    commits second sees the other, and the stored flag cannot miss both."""
    e = evidence_records.c
    owner = session.execute(select(e.case_id).where(e.id == record_id)).scalar_one_or_none()
    if owner is None:
        return None
    session.execute(select(cases.c.id).where(cases.c.id == owner).with_for_update())
    case_id: UUID | None = session.execute(
        update(evidence_records)
        .where(e.id == record_id, e.narrative.is_(None))
        .values(narrative=text, narrative_source=source, narrative_citations=citations)
        .returning(e.case_id)
    ).scalar_one_or_none()
    if case_id is not None:
        refresh_complete(session, case_id, trail)  # section 6 may now be complete
        publish(
            session,
            EventType.EVIDENCE_NARRATIVE_READY,
            str(case_id),
            {"case_id": str(case_id), "evidence_record_id": str(record_id)},
        )
    return case_id


def register_navigator_jobs(
    registry: JobRegistry,
    *,
    sessions: sessionmaker[Session],
    llm: LlmService,
    trail: GuardianTrail | None = None,
    clock: Clock,
    p_mule_fallback: float,
    review_limits: SweepLimits,
    campaign_limits: CampaignLimits,
) -> None:
    registry.register(JobType.LLM_NARRATIVE, NarrativeJob(sessions, llm, trail))
    registry.register(JobType.LLM_CASE_SUMMARY, CaseSummaryJob(sessions, llm, clock))
    # The SLA runs in real time until the DEMO time mode is wired, as the Guardian's does.
    registry.register(
        JobType.ACCOUNT_REVIEW_SWEEP,
        AccountReviewSweepJob(
            sessions,
            clock,
            p_mule_fallback=p_mule_fallback,
            demo_time=False,
            limits=review_limits,
        ),
    )
    registry.register(
        JobType.CAMPAIGN_RECOMPUTE, CampaignRecomputeJob(sessions, clock, campaign_limits)
    )
