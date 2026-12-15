"""Question variants drafted in the app, their review and "approve batch", on a real database
(docs/07 §9, docs/15, docs/16 "KB", FR-KB-05, #110)."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text

from delphi.api.app import create_app
from delphi.api.idempotency import job_key
from delphi.api.security import Permission, Principal, current_principal
from delphi.kb.canonical import content_sha256
from delphi.kb.loader import load_and_validate
from delphi.kb.question_variants import (
    Batch,
    QuestionVariantsJob,
    approve_batch,
    canonical_variant,
    question_variants,
    source_sha256,
)
from delphi.kb.store import (
    KbStatus,
    active_version,
    ensure_kb_v1,
    get_version,
    insert_version,
    kb_versions,
)
from delphi.llm.port import LlmRequest, LlmResult, LlmStatus
from delphi.llm.schemas import QuestionVariant, QuestionVariants, VariantOption
from delphi.llm.service import LlmService
from delphi.platform.clock import FixedClock
from delphi.platform.db import make_session_factory, migration_head
from delphi.platform.jobs import Job, JobContext, JobQueue, JobType, enqueue
from delphi.platform.settings import Settings
from delphi.platform.tables import audit_log, jobs, users
from delphi.platform.wiring import Platform
from delphi.probes.questions import serve_question
from delphi.probes.registry import CLASSIFIER_NAMES

from ._db import MIGRATIONS_DIR, OWN_DATABASE, engine_as, upgrade

T0 = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
KB_DIR = Path(__file__).resolve().parents[3] / "kb"
KB_V1 = load_and_validate(KB_DIR, CLASSIFIER_NAMES)
PROBE = "PURPOSE_QUESTION"
FDE = Principal(UUID(int=20), frozenset(Permission))
BROWSER = {"X-Delphi-Csrf": "1", "Origin": "http://testserver"}
URL = "/api/v1/question-bank"
SOURCE = canonical_variant(KB_V1, PROBE)
DRAFTING = frozenset({JobType.LLM_QUESTION_VARIANTS})


def _draft(language: str, text: str) -> QuestionVariant:
    return QuestionVariant(
        language=cast(Any, language),
        text=text,
        options=[VariantOption(key=o.key, text=f"{language}:{o.text}") for o in SOURCE.options],
    )


DRAFTS = QuestionVariants(
    variants=[
        _draft("te", "ఈ చెల్లింపు దేనికోసం?"),
        _draft("hi", "यह भुगतान किसलिए है?"),
        _draft("ta", "இந்த கட்டணம் எதற்காக?"),  # not asked for: dropped
    ]
)


@dataclass
class FakeLlm:
    """A stand-in provider that returns ``parsed`` and records each request."""

    parsed: Any = field(default_factory=lambda: DRAFTS)
    seen: list[LlmRequest] = field(default_factory=list)

    @property
    def name(self) -> str:
        return "fake"

    def generate(self, request: LlmRequest) -> LlmResult:
        self.seen.append(request)
        return LlmResult(LlmStatus.OK, self.parsed, "fake", "fake-model", 100, 50, 7)


@dataclass
class Env:
    platform: Platform
    client: TestClient
    engine: Engine
    clock: FixedClock

    @property
    def queue(self) -> JobQueue:
        return JobQueue(self.platform.sessions, self.clock)

    def claim(self, languages: list[str]) -> JobContext:
        """A drafting job, queued and claimed by worker ``w1``."""
        params = {"probe_key": PROBE, "languages": languages}
        with self.platform.sessions.begin() as s:
            enqueue(
                s,
                self.clock,
                JobType.LLM_QUESTION_VARIANTS,
                idempotency_key=str(uuid4()),
                params=params,
            )
        job = self.queue.claim("w1", DRAFTING)
        assert job is not None
        return JobContext(job=job, queue=self.queue, worker_id="w1")

    def job(self, llm: FakeLlm | None, languages: list[str], ctx: JobContext | None = None) -> Any:
        service = LlmService(self.platform.sessions, self.clock, llm, 1_000_000)
        handler = QuestionVariantsJob(self.platform.sessions, self.clock, service)
        return handler(ctx or self.claim(languages))

    def pending(self) -> list[dict[str, Any]]:
        body = self.client.get(f"{URL}/variants", params={"status": "PENDING_REVIEW"}).json()
        return cast(list[dict[str, Any]], body["items"])

    def review(self, variant_id: str, **body: Any) -> Any:
        return self.client.post(f"{URL}/variants/{variant_id}/review", json=body)

    def approve_batch(self) -> Any:
        return self.client.post(f"{URL}/approve-batch", headers={"Idempotency-Key": str(uuid4())})


@pytest.fixture
def env(create_database: Callable[[], str]) -> Iterator[Env]:
    url = create_database()
    upgrade(url)
    engine = engine_as(url, "delphi_app")
    clock = FixedClock(T0)
    platform = Platform(
        settings=Settings(database_url=url, migrations_dir=MIGRATIONS_DIR),
        engine=engine,
        sessions=make_session_factory(engine),
        clock=clock,
        started_at=T0,
        migration_head=migration_head(MIGRATIONS_DIR),
    )
    with platform.sessions.begin() as s:
        ensure_kb_v1(s, clock, KB_V1)
        s.execute(  # idempotency keys and jobs point at their user
            users.insert().values(
                id=FDE.user_id,
                username="fde",
                display_name="FDE",
                password_hash="unused",
                role="FDE_ENGINEER",
                disabled=False,
                created_at=T0,
                version=1,
            )
        )
    app = create_app(platform)
    app.dependency_overrides[current_principal] = lambda: FDE
    yield Env(platform, TestClient(app, headers=BROWSER), engine, clock)
    engine.dispose()


def _rows(env: Env) -> list[Any]:
    """In the queue's own order. Under FixedClock the drafts share `created_at`, and uuid7 ids
    made in the same millisecond have no order, so tests match rows by language (#307 review)."""
    q = question_variants.c
    with env.engine.connect() as conn:
        return list(conn.execute(select(question_variants).order_by(q.created_at, q.id)))


def _by_language(items: list[dict[str, Any]], *languages: str) -> list[dict[str, Any]]:
    """The listed variants for ``languages``, in that order, whatever order the list has."""
    found = {i["language"]: i for i in items}
    assert sorted(found) == sorted(languages) and len(items) == len(languages)
    return [found[language] for language in languages]


def test_the_job_drafts_one_pending_variant_per_language_asked_for(env: Env) -> None:
    llm = FakeLlm()
    ctx = env.claim(["te", "hi"])
    result = env.job(llm, ["te", "hi"], ctx)
    assert result["drafted"] == 2
    rows = _rows(env)
    assert sorted((r.language, r.status, r.generated_by) for r in rows) == [
        ("hi", "PENDING_REVIEW", "LLM"),
        ("te", "PENDING_REVIEW", "LLM"),
    ]
    assert all(r.llm_call_id is not None and r.job_id == ctx.job.id for r in rows)
    # The model was given the canonical English variant and the languages.
    [request] = llm.seen
    assert request.user_payload["text"] == SOURCE.text
    assert request.user_payload["languages"] == ["te", "hi"]
    # A retry of the same job finds what its earlier attempt committed.
    assert env.job(FakeLlm(), ["te", "hi"], ctx)["drafted"] == 2
    assert len(_rows(env)) == 2


def test_an_attempt_that_lost_its_lease_drafts_nothing(env: Env) -> None:
    """#307 review: the first attempt's lease runs out during its model call and a second
    attempt claims the job. The first then writes nothing, so reviewers get one set of drafts:
    the second attempt's."""
    stale = env.claim(["te", "hi"])
    taken: list[Job | None] = []

    class TakenOver(FakeLlm):
        def generate(self, request: LlmRequest) -> LlmResult:
            config = env.queue.config
            env.clock.advance(config.lease + config.retry_backoff + timedelta(seconds=1))
            taken.append(env.queue.claim("w2", DRAFTING))
            return super().generate(request)

    assert env.job(TakenOver(), ["te", "hi"], stale) is None
    assert _rows(env) == []
    [job] = taken
    assert job is not None and job.id == stale.job.id
    holder = JobContext(job=job, queue=env.queue, worker_id="w2")
    assert env.job(FakeLlm(), ["te", "hi"], holder)["drafted"] == 2
    assert sorted(r.language for r in _rows(env)) == ["hi", "te"]


def test_a_demo_reset_during_the_model_call_leaves_no_draft(env: Env) -> None:
    """#372: a reset that replaces the ACTIVE KB commits while the job waits on its model call.
    The reset holds the drafts' table until it commits, so the job reads the ACTIVE KB after it
    and drafts nothing from the version the reset took away."""
    ctx = env.claim(["te"])
    pause = threading.Event()  # only to wait between polls
    result: list[Any] = []
    with env.engine.connect() as reset, reset.begin():
        # As the reset does (docs/14 §10): its table locks, then the KB change, then commit.
        reset.execute(text("LOCK TABLE delphi.question_variants IN EXCLUSIVE MODE"))
        reset.execute(text("UPDATE delphi.kb_versions SET status = 'RETIRED' WHERE id = 1"))
        drafting = threading.Thread(target=lambda: result.append(env.job(FakeLlm(), ["te"], ctx)))
        drafting.start()
        with env.engine.connect() as conn:
            for _ in range(200):  # until the job waits on the reset's lock
                waiting = conn.execute(
                    text(
                        f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE} AND NOT granted"
                        " AND relation = 'delphi.question_variants'::regclass"
                    )
                ).scalar_one()
                if waiting:
                    break
                pause.wait(0.05)
            assert waiting
    drafting.join(timeout=30)
    assert result == [{"drafted": 0, "reason": "the ACTIVE KB changed during the model call"}]
    assert _rows(env) == []


def test_without_a_model_no_variant_is_drafted(env: Env) -> None:
    assert env.job(None, ["te"]) == {
        "drafted": 0,
        "reason": "no model output passed validation",
    }
    assert _rows(env) == []


def test_a_draft_with_other_option_keys_is_refused_by_the_validators(env: Env) -> None:
    wrong = QuestionVariants(
        variants=[
            QuestionVariant(
                language="te", text="?", options=[VariantOption(key="YES", text="అవును")]
            )
        ]
    )
    assert env.job(FakeLlm(parsed=wrong), ["te"])["drafted"] == 0


@pytest.mark.parametrize("text", ["", "   "])
def test_a_blank_draft_is_refused_by_the_validators(env: Env, text: str) -> None:
    """#307 review: refused as invalid output, not left to the table's CHECK, which would roll
    back the response's other drafts and retry the model call. ``model_construct`` stands in
    for a provider whose parse let it through (the schema refuses "")."""
    blank = QuestionVariants.model_construct(
        variants=[
            QuestionVariant.model_construct(
                language="te",
                text=text,
                options=[VariantOption(key=o.key, text=o.text) for o in SOURCE.options],
            )
        ]
    )
    assert env.job(FakeLlm(parsed=blank), ["te"])["drafted"] == 0
    assert _rows(env) == []


def test_the_queue_lists_pending_variants_beside_the_english_original(env: Env) -> None:
    env.job(FakeLlm(), ["te", "hi"])
    items = env.pending()
    for item in _by_language(items, "te", "hi"):
        assert item["original"]["variant_id"] == SOURCE.variant_id
        assert item["original"]["text"] == SOURCE.text
    # The list follows (created_at, id), and the pages follow the list.
    assert [i["id"] for i in items] == [str(r.id) for r in _rows(env)]
    page = env.client.get(f"{URL}/variants", params={"limit": 1}).json()
    assert len(page["items"]) == 1 and page["next_cursor"]
    rest = env.client.get(f"{URL}/variants", params={"cursor": page["next_cursor"]}).json()
    assert [i["id"] for i in page["items"] + rest["items"]] == [i["id"] for i in items]


def test_generate_queues_a_job_for_a_question_probe(env: Env) -> None:
    key = uuid4()
    reply = env.client.post(
        f"{URL}/generate",
        json={"probe_key": PROBE, "languages": ["te", "te", "hi"]},
        headers={"Idempotency-Key": str(key)},
    )
    assert reply.status_code == 202
    with env.engine.connect() as conn:
        job = conn.execute(select(jobs).where(jobs.c.id == UUID(reply.json()["job_id"]))).one()
    assert job.type == "LLM_QUESTION_VARIANTS"
    assert job.params == {"probe_key": PROBE, "languages": ["te", "hi"]}
    # The job's key is the user's (#321, #332): another user's same key is another job.
    assert job.idempotency_key == job_key("LLM_QUESTION_VARIANTS", FDE.user_id, key)
    unknown = env.client.post(
        f"{URL}/generate",
        json={"probe_key": "NO_SUCH_PROBE", "languages": ["te"]},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert unknown.status_code == 404


def test_a_review_is_audited_and_happens_once(env: Env) -> None:
    env.job(FakeLlm(), ["te", "hi"])
    te, hi = _by_language(env.pending(), "te", "hi")
    approved = env.review(te["id"], decision="APPROVE", edited_text="  ఈ డబ్బు ఎందుకు?  ")
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "APPROVED"
    assert approved.json()["text"] == "ఈ డబ్బు ఎందుకు?"
    assert approved.json()["reviewed_by"] == str(FDE.user_id)
    assert env.review(hi["id"], decision="REJECT").json()["status"] == "REJECTED"
    with env.engine.connect() as conn:
        audited = conn.execute(
            select(audit_log.c.entity_id, audit_log.c.actor_id, audit_log.c.payload)
            .where(audit_log.c.action == "question_variant.reviewed")
            .order_by(audit_log.c.id)
        ).all()
    assert [(a.entity_id, a.actor_id) for a in audited] == [
        (te["id"], str(FDE.user_id)),
        (hi["id"], str(FDE.user_id)),
    ]
    assert audited[0].payload["decision"] == "APPROVE"
    assert audited[0].payload["edited"] is True
    assert audited[0].payload["original_text"] == te["text"]
    assert audited[1].payload["edited"] is False
    # Reviewed once only; unknown → 404.
    assert env.review(te["id"], decision="REJECT").status_code == 409
    assert env.review(str(uuid4()), decision="APPROVE").status_code == 404
    assert env.pending() == []


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"decision": "REJECT", "edited_text": "x"}, 422),
        ({"decision": "APPROVE", "edited_text": "See www.example.com"}, 422),
        ({"decision": "APPROVE", "edited_text": "Call 98765 43210"}, 422),
        ({"decision": "APPROVE", "edited_text": "   "}, 422),
    ],
)
def test_a_bad_edit_is_refused(env: Env, body: dict[str, Any], status: int) -> None:
    env.job(FakeLlm(), ["te"])
    [te] = env.pending()
    assert env.review(te["id"], **body).status_code == status
    assert [v["id"] for v in env.pending()] == [te["id"]]  # still pending


def test_approve_batch_makes_a_candidate_holding_the_approved_variants(env: Env) -> None:
    env.job(FakeLlm(), ["te", "hi"])
    te, hi = _by_language(env.pending(), "te", "hi")
    env.review(te["id"], decision="APPROVE")
    env.review(hi["id"], decision="REJECT")
    waiting = {"status": "APPROVED", "included": "false"}
    before = env.client.get(f"{URL}/variants", params=waiting).json()["items"]
    assert [v["id"] for v in before] == [te["id"]]
    reply = env.approve_batch()
    assert reply.status_code == 201, reply.text
    version_id = reply.json()["kb_version_id"]
    assert reply.json()["variant_ids"] == [te["id"]]
    with env.platform.sessions() as s:
        candidate = get_version(s, version_id)
        active = active_version(s)
    assert candidate is not None and active is not None
    assert candidate.status is KbStatus.CANDIDATE and candidate.parent_id == active.id
    added = [v for v in candidate.kb.question_bank[PROBE].variants if v.text == te["text"]]
    assert [(v.language, v.status) for v in added] == [("te", "APPROVED")]
    assert added[0].variant_id.endswith("-te-1")
    assert [o.key for o in added[0].options] == [o.key for o in SOURCE.options]
    # Included once: the next batch has nothing to bundle.
    included = env.client.get(f"{URL}/variants/{te['id']}").json()
    assert included["included_in_kb_version"] == version_id
    assert env.client.get(f"{URL}/variants", params=waiting).json()["items"] == []
    done = env.client.get(f"{URL}/variants", params={"status": "APPROVED", "included": "true"})
    assert [v["id"] for v in done.json()["items"]] == [te["id"]]
    assert env.approve_batch().status_code == 409


def test_rejecting_a_batch_puts_its_variants_back_in_the_next_one(env: Env) -> None:
    env.job(FakeLlm(), ["te"])
    [te] = env.pending()
    env.review(te["id"], decision="APPROVE")
    first = env.approve_batch().json()["kb_version_id"]
    rejected = env.client.post(f"/api/v1/kb/versions/{first}/reject", json={"reason": "redo"})
    assert rejected.status_code == 200, rejected.text
    # Approved still, and waiting again: not stranded in the rejected version.
    variant = env.client.get(f"{URL}/variants/{te['id']}").json()
    assert (variant["status"], variant["included_in_kb_version"]) == ("APPROVED", None)
    waiting = {"status": "APPROVED", "included": "false"}
    assert [v["id"] for v in env.client.get(f"{URL}/variants", params=waiting).json()["items"]] == [
        te["id"]
    ]
    again = env.approve_batch()
    assert again.status_code == 201, again.text
    assert again.json()["variant_ids"] == [te["id"]]
    assert again.json()["kb_version_id"] != first


def _approved_row(env: Env, *, probe_key: str = PROBE, keys: list[str] | None = None) -> str:
    """An APPROVED Hindi variant written straight to the table, after the drafted ones: one the
    ACTIVE KB no longer fits (other option keys, or a probe it dropped)."""
    variant_id = uuid4()
    options = [{"key": k, "text": k.lower()} for k in keys or [o.key for o in SOURCE.options]]
    with env.engine.begin() as conn:
        conn.execute(
            question_variants.insert().values(
                id=variant_id,
                probe_key=probe_key,
                language="hi",
                text="यह भुगतान किसलिए है?",
                options=options,
                status="APPROVED",
                generated_by="HUMAN",
                reviewed_by=FDE.user_id,
                reviewed_at=T0,
                created_at=T0 + timedelta(minutes=1),
            )
        )
    return str(variant_id)


def test_an_approval_is_withdrawn_before_a_batch_holds_it(env: Env) -> None:
    """#307 review: the FDE takes an approval back, with a reason, and the next batch goes ahead
    without it. The audit entry keeps what was approved: the text, the approver, the time."""
    env.job(FakeLlm(), ["te", "hi"])
    te, hi = _by_language(env.pending(), "te", "hi")
    env.review(te["id"], decision="APPROVE")
    env.review(hi["id"], decision="APPROVE")
    withdrawn = env.review(te["id"], decision="WITHDRAW", reason="  Reads as a threat.  ")
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["status"] == "REJECTED"
    assert withdrawn.json()["included_in_kb_version"] is None
    with env.engine.connect() as conn:
        [audited] = conn.execute(
            select(audit_log.c.entity_id, audit_log.c.actor_id, audit_log.c.payload).where(
                audit_log.c.action == "question_variant.withdrawn"
            )
        ).all()
    assert (audited.entity_id, audited.actor_id) == (te["id"], str(FDE.user_id))
    approved_at = datetime.fromisoformat(audited.payload.pop("approved_at"))
    assert approved_at == T0
    assert audited.payload == {
        "reason": "Reads as a threat.",
        "probe_key": PROBE,
        "language": "te",
        "text": te["text"],
        "approved_by": str(FDE.user_id),
    }
    batch = env.approve_batch()
    assert batch.status_code == 201, batch.text
    assert (batch.json()["variant_count"], batch.json()["variant_ids"]) == (1, [hi["id"]])
    # Once only, and never a variant that a KB version holds: that version is rejected instead.
    assert env.review(te["id"], decision="WITHDRAW", reason="again").status_code == 409
    held = env.review(hi["id"], decision="WITHDRAW", reason="too late")
    assert held.status_code == 409 and "Reject that version" in held.json()["detail"]


@pytest.mark.parametrize(
    "body",
    [
        {"decision": "WITHDRAW"},
        {"decision": "WITHDRAW", "reason": "   "},
        {"decision": "WITHDRAW", "reason": "x" * 2001},
        {"decision": "WITHDRAW", "reason": "Wrong register", "edited_text": "Why?"},
        {"decision": "APPROVE", "reason": "Fine"},
        {"decision": "REJECT", "reason": "Wrong"},
    ],
)
def test_a_withdrawal_needs_a_reason_and_only_a_withdrawal_takes_one(
    env: Env, body: dict[str, Any]
) -> None:
    env.job(FakeLlm(), ["te"])
    [te] = env.pending()
    env.review(te["id"], decision="APPROVE")
    refused = env.review(te["id"], **body)
    assert refused.status_code == 422, refused.text
    assert env.client.get(f"{URL}/variants/{te['id']}").json()["status"] == "APPROVED"


def test_only_an_approved_variant_is_withdrawn(env: Env) -> None:
    env.job(FakeLlm(), ["te", "hi"])
    te, hi = _by_language(env.pending(), "te", "hi")
    assert env.review(te["id"], decision="WITHDRAW", reason="Not yet").status_code == 409
    env.review(hi["id"], decision="REJECT")
    assert env.review(hi["id"], decision="WITHDRAW", reason="Twice").status_code == 409
    assert env.review(str(uuid4()), decision="WITHDRAW", reason="Who?").status_code == 404
    assert [v["id"] for v in env.pending()] == [te["id"]]


def test_a_batch_that_breaks_a_kb_rule_names_its_variants_by_id(env: Env) -> None:
    """#307 review: the 422 names each variant at fault by the id the FDE withdraws it by, not
    the ``variant_id`` the batch gave it; once it is withdrawn, the rest batch."""
    env.job(FakeLlm(), ["te"])
    [te] = env.pending()
    env.review(te["id"], decision="APPROVE")
    bad = _approved_row(env, keys=["FAMILY_OR_FRIEND"])
    refused = env.approve_batch()
    assert refused.status_code == 422, refused.text
    problem = refused.json()
    assert problem["code"] == "KB_VALIDATION_FAILED"
    assert f"variant {bad} ({PROBE}, hi): [QUESTION_OPTIONS_MISMATCH]" in problem["detail"]
    assert te["id"] not in problem["detail"] and ".yaml:" not in problem["detail"]
    assert all(r.included_in_kb_version is None for r in _rows(env))  # nothing stored
    withdrawn = env.review(bad, decision="WITHDRAW", reason="Options don't match the probe")
    assert withdrawn.status_code == 200, withdrawn.text
    batch = env.approve_batch()
    assert batch.status_code == 201, batch.text
    assert batch.json()["variant_ids"] == [te["id"]]


def test_a_variant_whose_probe_the_active_kb_lacks_is_named_by_id(env: Env) -> None:
    gone = _approved_row(env, probe_key="NO_SUCH_PROBE")
    refused = env.approve_batch()
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "KB_VALIDATION_FAILED"
    assert f"{gone} (NO_SUCH_PROBE, hi)" in refused.json()["detail"]


def test_a_batch_counts_every_variant_and_lists_the_first_ids(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#307 review: the response and the audit entry carry the count and at most
    ``BATCH_IDS_SHOWN`` ids, oldest first; the version and the rows hold them all."""
    monkeypatch.setattr("delphi.kb.question_variants.BATCH_IDS_SHOWN", 1)
    env.job(FakeLlm(), ["te", "hi"])
    for v in env.pending():
        env.review(v["id"], decision="APPROVE")
    reply = env.approve_batch()
    assert reply.status_code == 201, reply.text
    oldest_first = [str(r.id) for r in _rows(env)]
    assert reply.json()["variant_count"] == 2
    assert reply.json()["variant_ids"] == oldest_first[:1]
    assert {r.included_in_kb_version for r in _rows(env)} == {reply.json()["kb_version_id"]}
    with env.engine.connect() as conn:
        payload = conn.execute(
            select(audit_log.c.payload).where(audit_log.c.action == "question_variants.batched")
        ).scalar_one()
    assert payload == {"variant_count": 2, "variant_ids": oldest_first[:1]}


def test_a_variant_approved_during_a_batch_waits_for_the_next(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#307 review: the batch marks the rows it locked, by id. A variant approved after its
    select is APPROVED and unincluded too, but the new version doesn't hold it, so it must stay
    unincluded: marking by status would strand it in a version without it."""
    env.job(FakeLlm(), ["te", "hi"])
    te, hi = _by_language(env.pending(), "te", "hi")
    env.review(te["id"], decision="APPROVE")

    def approve_hi_meanwhile(*args: Any, **kwargs: Any) -> int:
        with env.engine.begin() as conn:  # another transaction, committed mid-batch
            conn.execute(
                question_variants.update()
                .where(question_variants.c.id == UUID(hi["id"]))
                .values(status="APPROVED", reviewed_by=FDE.user_id, reviewed_at=T0)
            )
        return insert_version(*args, **kwargs)

    monkeypatch.setattr("delphi.kb.question_variants.insert_version", approve_hi_meanwhile)
    reply = env.approve_batch()
    assert reply.status_code == 201, reply.text
    assert reply.json()["variant_ids"] == [te["id"]]
    late = env.client.get(f"{URL}/variants/{hi['id']}").json()
    assert (late["status"], late["included_in_kb_version"]) == ("APPROVED", None)


def test_approve_batch_takes_the_kb_versions_before_the_variants(env: Env) -> None:
    """#307 review: the demo reset locks kb_versions, then question_variants. Approve batch
    takes them in the same order, so while it waits for kb_versions it holds no variant: the
    reset's next lock is granted at once, and the two can't deadlock."""
    env.job(FakeLlm(), ["te"])
    [te] = env.pending()
    env.review(te["id"], decision="APPROVE")
    reset = env.engine.connect()
    tx = reset.begin()
    reset.execute(text("LOCK TABLE delphi.kb_versions IN EXCLUSIVE MODE"))
    batches: list[Batch] = []

    def batch() -> None:
        with env.platform.sessions.begin() as s:
            batches.append(
                approve_batch(s, env.clock, user=FDE.user_id, classifiers=CLASSIFIER_NAMES)
            )

    worker = threading.Thread(target=batch)
    worker.start()
    try:
        worker.join(timeout=2)
        assert worker.is_alive()  # waiting for the reset's kb_versions lock
        reset.execute(text("SET LOCAL lock_timeout = '2s'"))
        reset.execute(text("LOCK TABLE delphi.question_variants IN EXCLUSIVE MODE"))
        tx.commit()
    finally:
        reset.close()
        worker.join(timeout=30)
    [done] = batches
    assert [str(i) for i in done.variant_ids] == [te["id"]]


def test_pending_and_unpromoted_variants_are_never_served(env: Env) -> None:
    """FR-KB-05: a drafted variant, pending or approved into a CANDIDATE, never reaches a
    customer: the ACTIVE KB, which sessions are pinned to, is unchanged, so a Telugu customer
    still gets an approved KB v1 variant."""
    env.job(FakeLlm(), ["te", "hi"])
    te, _hi = _by_language(env.pending(), "te", "hi")
    env.review(te["id"], decision="APPROVE")
    assert env.approve_batch().status_code == 201
    drafted = {r.text for r in _rows(env)}
    with env.platform.sessions() as s:
        active = active_version(s)
    assert active is not None and active.content_sha256 == content_sha256(KB_V1)
    served = serve_question(active.kb.question_bank[PROBE], "te", {})
    assert served.text not in drafted
    assert served.variant_id in {
        v.variant_id for v in KB_V1.question_bank[PROBE].variants if v.status == "APPROVED"
    }
    # Through the API too: the ACTIVE version's question bank holds no drafted text.
    body = env.client.get(f"/api/v1/kb/versions/{active.id}").json()
    assert not any(text in str(body) for text in drafted)


def _reword_the_active_question(env: Env) -> None:
    """A new ACTIVE KB whose canonical question for PROBE has other wording, the same probe and
    option keys."""
    entry = KB_V1.question_bank[PROBE]
    variants = tuple(
        v.model_copy(update={"text": f"{v.text} (reworded)"})
        if v.variant_id == SOURCE.variant_id
        else v
        for v in entry.variants
    )
    bank = {**KB_V1.question_bank, PROBE: entry.model_copy(update={"variants": variants})}
    kb = KB_V1.model_copy(update={"question_bank": bank})
    with env.platform.sessions.begin() as s:
        parent = active_version(s)
        assert parent is not None
        s.execute(
            kb_versions.update()
            .where(kb_versions.c.id == parent.id)
            .values(status=KbStatus.RETIRED.value, retired_at=T0)
        )
        insert_version(
            s,
            env.clock,
            kb,
            status=KbStatus.ACTIVE,
            change_summary="the purpose question reworded",
            parent_id=parent.id,
        )


def test_a_draft_records_the_question_it_was_drafted_from(env: Env) -> None:
    """#376: each draft stores the revision of the canonical question it was drafted from."""
    env.job(FakeLlm(), ["te", "hi"])
    assert {r.source_sha256 for r in _rows(env)} == {source_sha256(SOURCE)}


def test_a_batch_refuses_an_approval_given_against_older_wording(env: Env) -> None:
    """#376, docs/07 §9: the ACTIVE KB rewords the question after a variant was drafted, with
    the same probe and option keys. The batch is refused, naming the variant, for the FDE to
    withdraw; nothing is made."""
    env.job(FakeLlm(), ["te"])
    [te] = env.pending()
    env.review(te["id"], decision="APPROVE")
    _reword_the_active_question(env)
    refused = env.approve_batch()
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "KB_VALIDATION_FAILED"
    assert f"variant {te['id']} ({PROBE}, te)" in refused.json()["detail"]
    assert "reworded" in refused.json()["detail"]
    with env.engine.connect() as conn:
        statuses = conn.execute(select(kb_versions.c.status)).scalars().all()
    assert sorted(statuses) == ["ACTIVE", "RETIRED"]  # no CANDIDATE was made
    withdrawn = env.review(te["id"], decision="WITHDRAW", reason="drafted from the old wording")
    assert withdrawn.status_code == 200, withdrawn.text
    assert env.approve_batch().status_code == 409  # nothing waits any more


def test_a_replayed_batch_whose_version_a_reset_deleted_is_refused(env: Env) -> None:
    """#376: a demo reset deletes the batch's CANDIDATE. It puts the batch's variants from
    before the seed back in the waiting pool and deletes those drafted since. A replay of the
    batch with its key then answers 409, not 201 with a version that is gone, and says what to
    do with each kind (#443 review)."""
    env.job(FakeLlm(), ["te"])
    [te] = env.pending()
    env.review(te["id"], decision="APPROVE")
    headers = {"Idempotency-Key": str(uuid4())}
    made = env.client.post(f"{URL}/approve-batch", headers=headers)
    assert made.status_code == 201, made.text
    version_id = made.json()["kb_version_id"]
    assert env.client.post(f"{URL}/approve-batch", headers=headers).status_code == 201
    with env.engine.begin() as conn:  # what the reset does to a batch after the seed
        conn.execute(
            question_variants.update()
            .where(question_variants.c.included_in_kb_version == version_id)
            .values(included_in_kb_version=None)
        )
        conn.execute(kb_versions.delete().where(kb_versions.c.id == version_id))
    replay = env.client.post(f"{URL}/approve-batch", headers=headers)
    assert replay.status_code == 409, replay.text
    detail = replay.json()["detail"]
    assert f"v{version_id}" in detail
    assert "drafted before the seed wait for the next batch" in detail
    assert "draft and review them again" in detail
