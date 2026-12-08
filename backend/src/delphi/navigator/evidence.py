"""The evidence fetch flow (docs/09 §3, FR-NAV-05): one evidence request against a case.

``request_evidence`` runs in the caller's transaction:

1. it locks the case (one writer at a time) and refuses a disposed one;
2. it returns the current record unchanged for a source already fetched (idempotent per case and
   source) unless ``refresh``, which supersedes it;
3. it ranks the source as the console would at that moment (rank and net value at request);
4. it runs the source's adapter over the bank and classifies the facts (docs/09 §4), or takes the
   investigator's recorded outcome for ``CUSTOMER_OUTREACH_CALL``;
5. it updates the case posterior with the KB likelihoods (engine.update), stores the record, and
   writes the audit entry and the `case.updated` event. An outreach call that confirms coercion
   or a denial also records an `OUTREACH_CONFIRMED` label (docs/09 §3).

A refresh replaces an observation, it does not add one: the superseded record's likelihood is
divided out of the case posterior before the new outcome's is applied, so the same outcome again
leaves the posterior where it was. A refreshed outreach call replaces its label too.

The narrative job (docs/15) and the simulated outreach call come next (#102 part 3).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    and_,
    any_,
    bindparam,
    cast,
    exists,
    literal,
    or_,
    select,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session

from delphi.engine.belief import kl_bits
from delphi.engine.belief import update as bayes_update
from delphi.engine.types import CompiledProfile
from delphi.kb.model import UNEXPLAINED, KnowledgeBase
from delphi.kb.store import get_version
from delphi.navigator.console import belief_vector, case_profile, console, recommend
from delphi.navigator.disposition import vulnerable_payer
from delphi.navigator.evidence_adapters import ADAPTERS, EvidenceSubject
from delphi.navigator.shadow import record_case_shadow
from delphi.navigator.store import CaseRecord, CaseStatus, CaseWithPrior, get_case
from delphi.navigator.tables import cases, evidence_records
from delphi.navigator.traces import TraceType, record_trace
from delphi.platform.audit import ActorType, record
from delphi.platform.clock import Clock
from delphi.platform.errors import DelphiError, NotFoundError, ProblemCode
from delphi.platform.events import EventType, publish
from delphi.platform.ids import uuid7
from delphi.platform.jobs import JobStatus, JobType, enqueue
from delphi.platform.labels import LabelRow, labels, replace_label
from delphi.platform.tables import jobs
from delphi.probes.api import EVIDENCE_CLASSIFIERS, RECORDED_EVIDENCE
from delphi.sim import api as bank

OUTREACH = "CUSTOMER_OUTREACH_CALL"
OUTREACH_LABEL = "OUTREACH_CONFIRMED"
APP_PREFIX = "APP_"
ATO = "ATO"
_MS = 1000


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    id: UUID
    case_id: UUID
    source_key: str
    outcome: str
    raw: Mapping[str, Any]
    record_refs: Sequence[str]
    fetch_ms: int
    posterior_before: Mapping[str, float]
    posterior_after: Mapping[str, float]
    info_yield_bits: float
    rank_at_request: int | None
    net_value_at_request_paise: int | None
    requested_by: UUID | None
    requested_at: datetime
    narrative: str | None
    narrative_source: str | None

    @staticmethod
    def of(row: Any) -> EvidenceRecord:
        return EvidenceRecord(
            id=row.id,
            case_id=row.case_id,
            source_key=row.source_key,
            outcome=row.outcome,
            raw=row.raw,
            record_refs=row.record_refs,
            fetch_ms=row.fetch_ms,
            posterior_before=row.posterior_before,
            posterior_after=row.posterior_after,
            info_yield_bits=row.info_yield_bits,
            rank_at_request=row.rank_at_request,
            net_value_at_request_paise=row.net_value_at_request_paise,
            requested_by=row.requested_by,
            requested_at=row.requested_at,
            narrative=row.narrative,
            narrative_source=row.narrative_source,
        )


def current_records(session: Session, case_id: UUID) -> list[EvidenceRecord]:
    """The case's current (not superseded) records, in the order they were fetched."""
    e = evidence_records.c
    rows = session.execute(
        select(evidence_records)
        .where(e.case_id == case_id, e.superseded_by.is_(None))
        .order_by(e.requested_at, e.id)
    )
    return [EvidenceRecord.of(r) for r in rows]


# Cases per `= ANY(:ids)` statement when loading many cases' records (no 10k-id IN list).
ID_CHUNK = 1_000


def current_outcomes_by_case(
    session: Session, case_ids: Sequence[UUID]
) -> dict[UUID, list[tuple[str, str]]]:
    """Each case's current records with an outcome, ``(source, outcome)`` in the order they
    were fetched, as ``current_records`` orders them, in chunks of ``ID_CHUNK`` cases."""
    e = evidence_records.c
    found: dict[UUID, list[tuple[str, str]]] = {i: [] for i in case_ids}
    ids = list(dict.fromkeys(case_ids))
    for start in range(0, len(ids), ID_CHUNK):
        chunk = ids[start : start + ID_CHUNK]
        rows = session.execute(
            select(e.case_id, e.source_key, e.outcome)
            .where(
                e.case_id == any_(bindparam("ids", chunk, type_=ARRAY(PG_UUID(as_uuid=True)))),
                e.superseded_by.is_(None),
                e.outcome.is_not(None),
            )
            .order_by(e.case_id, e.requested_at, e.id)
        )
        for r in rows:
            found[r.case_id].append((r.source_key, r.outcome))
    return found


def learnable_cases(
    session: Session,
    *,
    kb_version_ids: Collection[int],
    after: tuple[datetime, UUID] | None,
    limit: int,
    known_by: datetime,
    unread: Callable[[Any], Any],
) -> list[CaseWithPrior]:
    """For a learning run (docs/12 §2): up to ``limit`` cases of ``kb_version_ids``, oldest
    first after the keyset ``after`` (``opened_at``, id), that stored their prior, have a
    current record with an outcome, whose subject (the payment, else the account) has a label
    other than UNEXPLAINED known by ``known_by``, and for whose id column ``unread`` (the
    caller's condition) holds. The filters run in SQL, so the limit counts only cases a run can
    learn from."""
    c, e, lb = cases.c, evidence_records.c, labels.c
    labelled = or_(
        and_(lb.subject_type == "PAYMENT", lb.subject_id == c.subject_payment_id),
        and_(
            c.subject_payment_id.is_(None),
            lb.subject_type == "ACCOUNT",
            lb.subject_id == c.subject_account_id,
        ),
    )
    query = (
        select(
            c.id,
            c.type,
            c.subject_payment_id,
            c.subject_account_id,
            c.guardian_session_id,
            c.prior_components,
            c.unexplained,
            c.amount_at_stake_paise,
            c.opened_at,
        )
        .where(
            c.opened_at.is_not(None),
            c.kb_version_id.in_(list(kb_version_ids)),
            c.prior_components["p_model"].is_not(None),
            c.prior_components["p_model"] != cast(literal("{}"), JSONB),
            c.prior_components["anomaly_percentile"].as_float().is_not(None),
            exists().where(e.case_id == c.id, e.superseded_by.is_(None), e.outcome.is_not(None)),
            exists().where(labelled, lb.hypothesis_key != UNEXPLAINED, lb.known_at <= known_by),
            unread(c.id),
            true() if after is None else tuple_(c.opened_at, c.id) > tuple_(*after),
        )
        .order_by(c.opened_at, c.id)
        .limit(limit)
    )
    return [
        CaseWithPrior(
            r.id,
            r.type,
            r.subject_payment_id,
            r.subject_account_id,
            r.guardian_session_id,
            {str(h): float(v) for h, v in r.prior_components["p_model"].items()},
            float(r.prior_components["anomaly_percentile"]),
            bool(r.unexplained),
            int(r.amount_at_stake_paise),
            r.opened_at,
        )
        for r in session.execute(query)
    ]


def observed_sources(session: Session, case_id: UUID) -> frozenset[str]:
    return frozenset(r.source_key for r in current_records(session, case_id))


def _invalid(message: str) -> DelphiError:
    return DelphiError(message, code=ProblemCode.VALIDATION_FAILED)


def _subject(session: Session, case: CaseRecord, now: datetime) -> EvidenceSubject:
    """docs/09 §4: windows run to the held payment's initiation, or the review's opening."""
    if case.subject_payment_id is not None:
        payment = bank.get_payment(session, case.subject_payment_id)
        if payment is None:
            raise NotFoundError(f"No payment {case.subject_payment_id}.")
        return EvidenceSubject(
            as_of=payment.initiated_at,
            now=now,
            counterparty_account_id=payment.payee_account_id,
            payer_account_id=payment.payer_account_id,
            payer_customer_id=payment.payer_customer_id,
        )
    owner = session.execute(
        select(bank.accounts.c.customer_id).where(bank.accounts.c.id == case.subject_account_id)
    ).scalar_one_or_none()
    return EvidenceSubject(
        as_of=case.opened_at,
        now=now,
        counterparty_account_id=case.subject_account_id,
        payer_account_id=case.subject_account_id,
        payer_customer_id=owner,
    )


def narrative_subject(
    session: Session, case: CaseRecord, subject: str | None
) -> tuple[UUID | None, datetime]:
    """The account a narrative is about (the KB source's ``subject``: the counterparty, or the
    payer for PAYER and PAYER_TO_COUNTERPARTY sources) and the case's ``as_of``."""
    s = _subject(session, case, case.opened_at)
    account = s.counterparty_account_id if subject == "COUNTERPARTY" else s.payer_account_id
    return account, s.as_of


def _leading(posterior: Mapping[str, float], order: Sequence[str]) -> str:
    return max(order, key=lambda h: (posterior.get(h, 0.0), -order.index(h)))


def _outreach_label(outcome: str, posterior: Mapping[str, float]) -> str | None:
    """docs/09 §3: coercion → the leading APP_* hypothesis; a denial → ATO."""
    if outcome == "DENIES_INITIATING":
        return ATO
    if outcome == "CONFIRMS_COERCION":
        apps = [h for h in posterior if h.startswith(APP_PREFIX)]
        return max(apps, key=lambda h: posterior[h]) if apps else None
    return None


def _rank(
    session: Session,
    case: CaseRecord,
    *,
    kb: KnowledgeBase,
    profile: CompiledProfile,
    posterior: Mapping[str, float],
    observed: frozenset[str],
    source_key: str,
) -> tuple[int | None, float | None, float | None]:
    """The source's place, net value and settle % in the console's ranking at this moment
    (docs/09 §2),
    from ``posterior``: the case's, or for a refresh the case's without the superseded
    observation."""
    view = console(
        kb,
        profile,
        posterior=posterior,
        amount_paise=case.amount_at_stake_paise,
        vulnerable=vulnerable_payer(session, case),
        protocol=case.protocol.value,
        observed=observed,
    )
    ranked = [r for r in view.next_best_evidence if r.eligible]
    row = next((i for i, r in enumerate(ranked) if r.source_key == source_key), None)
    if row is None:
        return None, None, None
    return row + 1, ranked[row].net_value_paise, ranked[row].settle_pct


def _fetch(
    session: Session,
    case: CaseRecord,
    *,
    kb: KnowledgeBase,
    source_key: str,
    now: datetime,
    recorded_outcome: str | None,
    note: str | None,
) -> tuple[str, dict[str, Any], list[str], int]:
    """The outcome, the facts, the record ids and how long the fetch took (ms)."""
    started = time.perf_counter()
    if source_key in RECORDED_EVIDENCE:
        if recorded_outcome not in RECORDED_EVIDENCE[source_key]:
            raise _invalid(
                f"{source_key} needs the recorded outcome, one of "
                f"{sorted(RECORDED_EVIDENCE[source_key])}."
            )
        # docs/15 §7: the outreach narrative's facts are {result, note}.
        return recorded_outcome, {"result": recorded_outcome, "note": note}, [], 0
    thresholds = kb.config.classifiers
    fetched = ADAPTERS[source_key](session, _subject(session, case, now), thresholds)
    outcome = EVIDENCE_CLASSIFIERS[source_key].classify(fetched.observation, thresholds)
    fetch_ms = round((time.perf_counter() - started) * _MS)
    return outcome, dict(fetched.facts), list(fetched.record_refs), fetch_ms


def request_evidence(
    session: Session,
    clock: Clock,
    case_id: UUID,
    source_key: str,
    *,
    requested_by: UUID | None,
    refresh: bool = False,
    recorded_outcome: str | None = None,
    note: str | None = None,
    on_open: bool = False,
) -> EvidenceRecord:
    """Fetch (or record) one evidence item and update the case's posterior (docs/09 §3).

    ``on_open``: the record a trigger takes as the case opens (docs/09 §1, the complaints
    trigger's LINKED_COMPLAINTS); it is no investigator action, so the case stays OPEN.
    """
    locked = session.execute(
        select(cases.c.id).where(cases.c.id == case_id).with_for_update()
    ).scalar_one_or_none()
    case = get_case(session, case_id) if locked else None
    if case is None:
        raise NotFoundError("No case with this id.")
    if case.status is CaseStatus.DISPOSED:
        raise DelphiError(
            "A disposed case takes no more evidence.", code=ProblemCode.INVALID_STATE_TRANSITION
        )
    version = get_version(session, case.kb_version_id)
    if version is None:
        raise NotFoundError(f"No KB version {case.kb_version_id}.")
    profile = case_profile(version.kb, case.type.value)
    source = profile.sources.get(source_key)
    if source is None:
        raise _invalid(f"{source_key} is not an evidence source for a {case.type.value} case.")
    if not source.enabled:  # docs/06 §8: a disabled source is never eligible
        raise _invalid(f"{source_key} is disabled in KB version {case.kb_version_id}.")
    if source_key not in RECORDED_EVIDENCE and (recorded_outcome is not None or note is not None):
        raise _invalid(f"{source_key} takes no recorded outcome or note; its rule decides.")
    current = {r.source_key: r for r in current_records(session, case_id)}
    if source_key in current and not refresh:
        return current[source_key]  # docs/09 §3: idempotent per (case, source)

    before = belief_vector(profile, case.posterior)
    if source_key in current:  # a refresh: take the superseded observation back out first
        old = source.likelihood[source.outcomes.index(current[source_key].outcome)]
        before = bayes_update(before, 1.0 / old)  # the KB floors likelihoods, so never 0
    names = profile.hypotheses
    posterior_before = {h: float(p) for h, p in zip(names, before, strict=True)}
    rank, net_value, settle_pct = _rank(
        session,
        case,
        kb=version.kb,
        profile=profile,
        posterior=posterior_before,  # a refresh ranks without the observation it replaces
        observed=frozenset(current) - {source_key},
        source_key=source_key,
    )
    now = clock.now()
    outcome, facts, refs, fetch_ms = _fetch(
        session,
        case,
        kb=version.kb,
        source_key=source_key,
        now=now,
        recorded_outcome=recorded_outcome,
        note=note,
    )
    after = bayes_update(before, source.likelihood[source.outcomes.index(outcome)])
    posterior_after = {h: float(p) for h, p in zip(names, after, strict=True)}
    record_id = uuid7(int(now.timestamp() * _MS))
    values = {
        "id": record_id,
        "case_id": case_id,
        "source_key": source_key,
        "outcome": outcome,
        "raw": facts,
        "record_refs": list(refs),
        "fetch_ms": fetch_ms,
        "posterior_before": posterior_before,
        "posterior_after": posterior_after,
        "info_yield_bits": kl_bits(after, before),
        "rank_at_request": rank,
        "net_value_at_request_paise": None if net_value is None else round(net_value),
        "requested_by": requested_by,
        "requested_at": now,
    }
    if source_key in current:  # a refresh supersedes the current record
        session.execute(
            update(evidence_records)
            .where(evidence_records.c.id == current[source_key].id)
            .values(superseded_by=record_id)
        )
    session.execute(evidence_records.insert().values(**values))
    enqueue(  # docs/09 §3: the narrative is written by the worker (docs/15)
        session,
        clock,
        JobType.LLM_NARRATIVE,
        idempotency_key=f"narrative:{record_id}",
        params={"evidence_record_id": str(record_id)},
    )
    order = [h for h in names if h != UNEXPLAINED] + [UNEXPLAINED]
    vulnerable = vulnerable_payer(session, case)
    advice = recommend(  # #208: the queue's recommendation follows the posterior
        profile,
        posterior_after,
        amount_paise=case.amount_at_stake_paise,
        vulnerable=vulnerable,
    )
    session.execute(
        update(cases)
        .where(cases.c.id == case_id)
        .values(
            posterior=posterior_after,
            leading_hypothesis=_leading(posterior_after, [h for h in order if h in names]),
            recommended_decision=advice.decision,
            risk_by_decision=dict(advice.risk_by_decision),
            status=case.status.value if on_open else CaseStatus.IN_PROGRESS.value,
            version=case.version + 1,
        )
    )
    if source_key == OUTREACH and case.subject_payment_id is not None:
        hypothesis = _outreach_label(outcome, posterior_after)
        if hypothesis is not None or source_key in current:  # a refresh corrects the label
            replace_label(
                session.connection(),
                subject_type="PAYMENT",
                subject_id=case.subject_payment_id,
                label_source=OUTREACH_LABEL,
                row=None
                if hypothesis is None
                else LabelRow(
                    subject_type="PAYMENT",
                    subject_id=case.subject_payment_id,
                    hypothesis_key=hypothesis,
                    label_source=OUTREACH_LABEL,
                    known_at=now,
                ),
                now=now,
            )
    # docs/11 §5: every case update evaluates a version in shadow on the same evidence.
    record_case_shadow(
        session, case, vulnerable=vulnerable, active_decision=advice.decision, at=now
    )
    record(
        session,
        clock,
        actor_type=ActorType.USER if requested_by else ActorType.SYSTEM,
        actor_id=str(requested_by) if requested_by else None,
        action="evidence.recorded",
        entity_type="case",
        entity_id=str(case_id),
        payload={
            "evidence_record_id": str(record_id),
            "source_key": source_key,
            "outcome": outcome,
            "refresh": source_key in current,
        },
    )
    record_trace(  # docs/09 §5: what the console showed for the source when it was asked for
        session,
        case_id=case_id,
        user_id=requested_by,
        type=TraceType.EVIDENCE_REQUESTED,
        at=now,
        payload={
            "source_key": source_key,
            "evidence_record_id": str(record_id),
            "rank_shown": rank,
            "net_value_shown_paise": None if net_value is None else round(net_value),
            "settle_pct_shown": None if settle_pct is None else round(settle_pct, 1),
            "refresh": source_key in current,
        },
    )
    publish(
        session,
        EventType.CASE_UPDATED,
        str(case_id),
        {"case_id": str(case_id), "evidence_record_id": str(record_id), "source_key": source_key},
    )
    return EvidenceRecord.of(
        session.execute(select(evidence_records).where(evidence_records.c.id == record_id)).one()
    )


def request_simulated_outreach(
    session: Session,
    clock: Clock,
    case_id: UUID,
    *,
    requested_by: UUID | None,
    simulator: bool,
) -> bool:
    """docs/09 §3: in simulation the outreach call is the worker's (`SIM_OUTREACH_CALL`): it
    samples the customer's answer and records it through ``request_evidence``. Returns whether a
    call was queued: not when the case already has the call's record, nor while an earlier call
    is still queued or running. A call that ended without a record (no ground truth, a failure)
    can be placed again: each attempt has its own job key. ``simulator`` says whether this
    deployment runs the simulator's jobs (``DELPHI_SIMULATION_ENABLED``); without it the call
    could never run, so it is refused (503) rather than queued, once the case itself is known
    to be valid (404 and 409 come first)."""
    case = get_case(session, case_id)
    if case is None:
        raise NotFoundError("No case with this id.")
    if case.status is CaseStatus.DISPOSED:
        raise DelphiError(
            "A disposed case takes no more evidence.", code=ProblemCode.INVALID_STATE_TRANSITION
        )
    if case.subject_payment_id is None:
        raise _invalid("A simulated outreach call is about a held payment.")
    if not simulator:
        raise DelphiError(
            "This deployment does not run the simulator, so no simulated call can be placed.",
            code=ProblemCode.NOT_INITIALISED,
        )
    if OUTREACH in observed_sources(session, case_id):
        return False
    j = jobs.c
    attempts = session.execute(
        select(j.status).where(
            j.type == JobType.SIM_OUTREACH_CALL.value,
            j.params["case_id"].astext == str(case_id),
        )
    ).scalars()
    statuses = list(attempts)
    if any(s in (JobStatus.QUEUED.value, JobStatus.RUNNING.value) for s in statuses):
        return False  # the call is under way; its record arrives over SSE
    enqueue(
        session,
        clock,
        JobType.SIM_OUTREACH_CALL,
        idempotency_key=f"outreach:{case_id}:{len(statuses) + 1}",
        params={"case_id": str(case_id), "payment_id": str(case.subject_payment_id)},
        created_by=requested_by,
    )
    return True
