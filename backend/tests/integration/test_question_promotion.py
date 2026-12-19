"""Promoting a question-bank batch to ACTIVE (docs/07 §1 and §9, FR-KB-04, FR-KB-05, #522): the
guard over the API, and the promoted wording reaching a customer through the Guardian."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from sqlalchemy import select

from delphi.guardian.service import GuardianService, IssuedProbe, NextProbe
from delphi.guardian.store import Runner, SessionMode
from delphi.kb.model import QuestionVariant
from delphi.kb.question_promotion import promote_question_batch
from delphi.kb.question_variants import approve_batch, question_variants
from delphi.kb.store import KbStatus, active_version, get_version, insert_version, kb_versions
from delphi.platform.tables import audit_log, users
from delphi.probes.registry import CLASSIFIER_NAMES

from .test_guardian_active import KAMALA_PASSIVE, KAMALA_PRIOR, story_prior
from .test_guardian_service import Env as GuardianEnv
from .test_guardian_service import make_env
from .test_question_variants import (
    FDE,
    PROBE,
    URL,
    Env,
    FakeLlm,
    _by_language,
    _reword_the_active_question,
    env,  # noqa: F401 - pytest fixture
)

KB = "/api/v1/kb/versions"


def _promote(env: Env, version_id: int) -> Any:  # noqa: F811
    return env.client.post(f"{KB}/{version_id}/promote")


def _batch(env: Env) -> tuple[int, dict[str, Any], dict[str, Any]]:  # noqa: F811
    """A batch's CANDIDATE holding the approved Telugu draft, beside a rejected Hindi one and a
    Tamil one still waiting for review."""
    env.job(FakeLlm(), ["te", "hi", "ta"])
    te, hi, ta = _by_language(env.pending(), "te", "hi", "ta")
    env.review(te["id"], decision="APPROVE")
    env.review(hi["id"], decision="REJECT")
    made = env.approve_batch()
    assert made.status_code == 201, made.text
    return made.json()["kb_version_id"], te, ta


def test_a_batch_goes_straight_to_active(env: Env) -> None:  # noqa: F811
    version_id, te, _ta = _batch(env)
    promoted = _promote(env, version_id)
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["status"] == "ACTIVE"
    assert promoted.json()["approved_by"] == str(FDE.user_id)
    with env.platform.sessions() as s:
        active = active_version(s)
        assert active is not None and active.id == version_id and active.parent_id is not None
        parent = get_version(s, active.parent_id)
        entry = s.execute(
            select(audit_log.c.payload).where(audit_log.c.action == "kb.version.promoted")
        ).scalar_one()
    assert parent is not None and parent.status is KbStatus.RETIRED
    # Only the approved draft: never the rejected one, nor the one still PENDING_REVIEW.
    before = {v.text for v in parent.kb.question_bank[PROBE].variants}
    after = {v.text for v in active.kb.question_bank[PROBE].variants}
    assert after - before == {te["text"]}
    assert entry["question_variant_count"] == 1 and entry["question_variant_ids"] == [te["id"]]
    assert (entry["retired"], entry["from"]) == (parent.id, "CANDIDATE")
    again = _promote(env, version_id)  # ACTIVE already
    assert (again.status_code, again.json()["code"]) == (409, "INVALID_STATE_TRANSITION")


def test_a_batch_on_an_older_active_is_stale(env: Env) -> None:  # noqa: F811
    version_id, te, _ta = _batch(env)
    _reword_the_active_question(env)
    stale = _promote(env, version_id)
    assert (stale.status_code, stale.json()["code"]) == (409, "KB_STALE_PARENT")
    # The way on: reject it, and its variant waits for the next batch again.
    assert env.client.post(f"{KB}/{version_id}/reject", json={}).status_code == 200
    waiting = {"status": "APPROVED", "included": "false"}
    items = env.client.get(f"{URL}/variants", params=waiting).json()["items"]
    assert [v["id"] for v in items] == [te["id"]]


def _tampered(env: Env, version_id: int, case: str) -> int:  # noqa: F811
    """Another CANDIDATE claiming the batch's variants, with something else changed too."""
    if case == "elsewhere":  # approved after the batch, so it waits for the next one
        (ta,) = _by_language(env.pending(), "ta")
        assert env.review(ta["id"], decision="APPROVE").status_code == 200
    with env.platform.sessions.begin() as s:
        stored = get_version(s, version_id)
        assert stored is not None
        kb = stored.kb
        entry = kb.question_bank[PROBE]
        *kept, added = entry.variants
        if case == "engine":
            threshold = kb.config.engine.unexplained_routing_threshold / 2
            engine = kb.config.engine.model_copy(
                update={"unexplained_routing_threshold": threshold}
            )
            kb = kb.model_copy(update={"config": kb.config.model_copy(update={"engine": engine})})
        else:
            variants: list[QuestionVariant] = {
                "reworded": [kept[0].model_copy(update={"text": "Why?"}), *kept[1:], added],
                "dropped": [*kept[1:], added],
                "another": [*entry.variants, added.model_copy(update={"variant_id": "PQ-te-9"})],
                "edited": [*kept, added.model_copy(update={"text": "Something else?"})],
                "pending": [*kept, added.model_copy(update={"status": "PENDING_REVIEW"})],
                # The approved words, under other answer options (#551).
                "options": [*kept, added.model_copy(update={"options": _other_options(added)})],
                "reordered": [*kept, added.model_copy(update={"options": added.options[::-1]})],
                # The approved words under an id the question already uses (#551).
                "duplicate": [*kept, added.model_copy(update={"variant_id": kept[0].variant_id})],
                # The variant as approved, but its approval names another version (#551).
                "elsewhere": list(entry.variants),
            }[case]
            bank = {
                **kb.question_bank,
                PROBE: entry.model_copy(update={"variants": tuple(variants)}),
            }
            kb = kb.model_copy(update={"question_bank": bank})
        tampered = insert_version(
            s,
            env.clock,
            kb,
            status=KbStatus.CANDIDATE,
            change_summary=case,
            parent_id=stored.parent_id,
        )
        q = question_variants.c
        if case == "elsewhere":  # a batch through the Tamil row; Telugu's names the real batch
            s.execute(
                question_variants.update()
                .where(q.status == "APPROVED", q.included_in_kb_version.is_(None))
                .values(included_in_kb_version=tampered)
            )
        else:
            s.execute(
                question_variants.update()
                .where(q.included_in_kb_version == version_id)
                .values(included_in_kb_version=tampered)
            )
    return tampered


def _other_options(variant: QuestionVariant) -> tuple[Any, ...]:
    first, *rest = variant.options
    return (first.model_copy(update={"text": f"{first.text}!"}), *rest)


@pytest.mark.parametrize(
    "case",
    [
        "engine",
        "reworded",
        "dropped",
        "another",
        "edited",
        "pending",
        "options",
        "reordered",
        "duplicate",
        "elsewhere",
    ],
)
def test_the_guard_refuses_anything_but_the_approved_variants(
    env: Env,  # noqa: F811
    case: str,
) -> None:
    version_id, _te, _ta = _batch(env)
    refused = _promote(env, _tampered(env, version_id, case))
    assert (refused.status_code, refused.json()["code"]) == (422, "KB_VALIDATION_FAILED")
    assert "cannot be promoted as a question-bank batch" in refused.json()["detail"]
    with env.platform.sessions() as s:
        statuses = s.execute(select(kb_versions.c.status)).scalars().all()
    assert statuses.count("ACTIVE") == 1 and "RETIRED" not in statuses


# ------------------------------------------------------------------ served to a customer


@pytest.fixture
def guardian(create_database: Callable[[], str]) -> Iterator[GuardianEnv]:
    yield from make_env(create_database)


def _first_question(env: GuardianEnv, svc: GuardianService) -> IssuedProbe:  # noqa: F811
    """A Telugu-speaking customer's payment, up to the first question shown on the phone."""
    session = svc.start(env.payment(480_000), mode=SessionMode.LIVE, runner=Runner.API)
    asyncio.run(svc.passive(session.id))
    step = svc.plan(session.id)
    assert isinstance(step, NextProbe) and step.probe_key == PROBE
    issued = svc.issue(step.probe_run_id)
    assert isinstance(issued, IssuedProbe) and issued.question is not None
    return issued


def test_the_promoted_variant_is_served_to_the_next_customer(guardian: GuardianEnv) -> None:
    """FR-KB-05: the same running service serves English before the promotion, as KB v1 has no
    Telugu, and the approved Telugu wording to the next customer after it, with no restart."""
    svc = guardian.service(story_prior(KAMALA_PRIOR), KAMALA_PASSIVE, explore=False)
    running = svc.start(guardian.payment(480_000), mode=SessionMode.LIVE, runner=Runner.API)
    before = _first_question(guardian, svc).question
    assert before is not None and before.language == "en"

    with guardian.sessions.begin() as s:
        s.execute(
            users.insert().values(
                id=FDE.user_id,
                username="fde",
                display_name="FDE",
                password_hash="unused",
                role="FDE_ENGINEER",
                disabled=False,
                created_at=guardian.clock.now(),
                version=1,
            )
        )
        source = active_version(s)
        assert source is not None
        options = [
            {"key": o.key, "text": f"te:{o.text}"}
            for o in source.kb.question_bank[PROBE].variants[0].options
        ]
        s.execute(
            question_variants.insert(),
            [
                {
                    "id": variant_id,
                    "probe_key": PROBE,
                    "language": "te",
                    "text": wording,
                    "options": options,
                    "status": status,
                    "generated_by": "HUMAN",
                    "created_at": guardian.clock.now(),
                    "reviewed_by": FDE.user_id if status == "APPROVED" else None,
                    "reviewed_at": guardian.clock.now() if status == "APPROVED" else None,
                }
                for variant_id, wording, status in (
                    (FDE.user_id, "ఈ చెల్లింపు దేనికోసం?", "APPROVED"),
                    (running.id, "ఇంకా సమీక్షించలేదు", "PENDING_REVIEW"),
                )
            ],
        )
    with guardian.sessions.begin() as s:
        batch = approve_batch(s, guardian.clock, user=FDE.user_id, classifiers=CLASSIFIER_NAMES)
    still = _first_question(guardian, svc).question
    assert still is not None and still.language == "en"  # a CANDIDATE is never served

    with guardian.sessions.begin() as s:
        promoted = promote_question_batch(
            s,
            guardian.clock,
            batch.kb_version_id,
            by=FDE.user_id,
            model_hypotheses={},
            classifiers=CLASSIFIER_NAMES,
        )
    assert promoted is not None and promoted.status is KbStatus.ACTIVE
    after = _first_question(guardian, svc).question
    assert after is not None
    assert (after.language, after.text) == ("te", "ఈ చెల్లింపు దేనికోసం?")

    # A session that was already running keeps the version it started with.
    asyncio.run(svc.passive(running.id))
    step = svc.plan(running.id)
    assert isinstance(step, NextProbe)
    issued = svc.issue(step.probe_run_id)
    assert isinstance(issued, IssuedProbe) and issued.question is not None
    assert issued.question.language == "en"
