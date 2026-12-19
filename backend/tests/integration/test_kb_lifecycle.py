"""The typology shadow and promotion lifecycle on a real database (docs/07 §1, docs/11 §5–6,
docs/16 §2, FR-SCT-05/06/07, #119): a BACKTESTED draft enters shadow as a SHADOW KB version,
a second engineer promotes it once it has enough shadow evaluations (four-eyes, the shadow
minimum, the stale-parent rule), and a RETIRED version can be rolled back."""

from __future__ import annotations

import io
import json
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import joblib
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from delphi.api.security import Permission, Principal, current_principal
from delphi.kb.lifecycle import count_shadow_evaluations, promote, shadow_report
from delphi.kb.store import KbStatus, active_version, get_version, insert_version
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.locks import KB_LIFECYCLE_LOCK_KEY
from delphi.platform.settings import Environment
from delphi.platform.tables import audit_log
from delphi.scout.api import queue_items, run_scout, shadow_draft, typology_drafts
from delphi.scout.run import new_items_since_last_run
from delphi.scout.tables import scout_runs
from delphi.sensing.api import model_hypotheses
from delphi.sensing.artifacts import ArtifactKind, TrainedModel, model_artifacts, store_artifact
from delphi.sensing.prior import _BLOB_FORMAT as PRIOR_BLOB_FORMAT

from ._db import OWN_DATABASE
from .test_cases import BROWSER, Env, _investigator, env, writer  # noqa: F401 - fixtures
from .test_scout_drafts import DRAFTS, VALID, _patch, candidate  # noqa: F401 - fixtures
from .test_scout_queue import _decided

KB = "/api/v1/kb/versions"
MINIMUM = 200  # kb/engine.yaml scout.shadow_min_sessions (not DEMO)


@pytest.fixture
def as_user(env: Env, writer: tuple[TestClient, Principal]) -> Callable[[], TestClient]:  # noqa: F811
    """A function that switches the client to a new real user with every permission."""
    client, _ = writer

    def switch() -> TestClient:
        user = _investigator(env)
        client.app.dependency_overrides[current_principal] = lambda: Principal(  # type: ignore[attr-defined]
            user.user_id, frozenset(Permission)
        )
        return client

    return switch


# With no MULE scorer ACTIVE here, MULE is KB-only (0.5): a new typology at 0.4 keeps the
# open-mass sum at exactly 0.9 (docs/06 §11, #366); the default 0.5 would break it.
FITTING_SHARE = 0.4


def _backtested(
    env: Env,  # noqa: F811
    client: TestClient,
    draft: UUID,
    share: float | None = FITTING_SHARE,
) -> None:
    """Edit the candidate into a valid DRAFT, then mark its revision backtested (the backtest
    job itself is #118's, tested there). ``share`` None keeps the default open_mass_share."""
    body = VALID if share is None else {**VALID, "open_mass_share": share}
    saved = _patch(client, draft, body, '"1"')
    assert saved.status_code == 200, saved.text
    with env.owner.begin() as conn:
        conn.execute(
            text(
                "UPDATE delphi.typology_drafts SET status = 'BACKTESTED',"
                " backtested_revision = revision, backtest_report = jsonb_build_object("
                " 'kb_version_id', (SELECT id FROM delphi.kb_versions WHERE status = 'ACTIVE'))"
                " WHERE id = :d"
            ),
            {"d": draft},
        )


def _version(session: Any, draft: UUID) -> int:
    version: int = session.execute(
        select(typology_drafts.c.version).where(typology_drafts.c.id == draft)
    ).scalar_one()
    return version


def _evaluations(env: Env, version_id: int, n: int) -> None:  # noqa: F811
    with env.owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO delphi.shadow_evaluations (kb_version_id, subject_type, subject_id,"
                " posterior, decision, agrees, at)"
                " SELECT :v, 'GUARDIAN_SESSION', gen_random_uuid(), '{}', 'RELEASE', true, now()"
                " FROM generate_series(1, :n)"
            ),
            {"v": version_id, "n": n},
        )


def _queued(env: Env) -> set[UUID]:  # noqa: F811
    """The unexplained queue under the ACTIVE version."""
    with env.sessions() as s:
        version = active_version(s)
        assert version is not None
        return {i.subject_id for i in queue_items(s, version.kb, limit=200)}


def _post(client: TestClient, path: str, body: dict[str, Any] | None = None) -> Any:
    return client.post(path, json=body, headers=BROWSER)


def _shadow(client: TestClient, draft: UUID, etag: str | None = None) -> Any:
    """Put the draft in shadow as the draft page does: with the ETag of the draft it shows."""
    if etag is None:
        etag = client.get(f"{DRAFTS}/{draft}").headers["ETag"]
    return client.post(f"{DRAFTS}/{draft}/shadow", headers={**BROWSER, "If-Match": etag})


def test_a_draft_goes_through_shadow_to_active_with_four_eyes(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    editor = as_user()
    queued = _queued(env)  # the candidate's cluster: the collect-refund sessions
    assert queued
    _backtested(env, editor, candidate)
    shadowed = _shadow(editor, candidate)
    assert shadowed.status_code == 200, shadowed.text
    draft = shadowed.json()
    assert draft["status"] == "IN_SHADOW" and draft["issues"] == []
    version_id = draft["shadow_kb_version_id"]
    shadow = editor.get(f"{KB}/{version_id}").json()
    assert shadow["status"] == "SHADOW" and shadow["parent_id"] == env.kb_version_id
    assert "APP_COLLECT_REFUND" in shadow["content"]["hypotheses"]

    # The editor may not approve their own change, even with every permission.
    own = _post(editor, f"{DRAFTS}/{candidate}/promote")
    assert own.status_code == 409 and own.json()["code"] == "FOUR_EYES_REQUIRED"
    approver = as_user()
    early = _post(approver, f"{DRAFTS}/{candidate}/promote")
    assert early.status_code == 409 and early.json()["code"] == "SHADOW_INSUFFICIENT"
    _evaluations(env, version_id, MINIMUM - 1)
    assert _post(approver, f"{DRAFTS}/{candidate}/promote").json()["code"] == "SHADOW_INSUFFICIENT"
    _evaluations(env, version_id, 1)

    promoted = _post(approver, f"{DRAFTS}/{candidate}/promote")
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["status"] == "PROMOTED" and promoted.json()["rolled_back"] is False
    assert _queued(env) < queued  # its cluster, attributed to APP_COLLECT_REFUND, has left
    with env.sessions() as s:
        active = active_version(s)
        old = get_version(s, env.kb_version_id)
        actions = set(s.execute(select(audit_log.c.action)).scalars())
    assert active is not None and active.id == version_id
    assert active.approved_by is not None and old is not None
    assert old.status is KbStatus.RETIRED and old.retired_at is not None
    assert {"scout.draft.shadowed", "kb.version.promoted", "scout.draft.promoted"} <= actions
    again = _post(approver, f"{DRAFTS}/{candidate}/promote")
    assert again.status_code == 409 and again.json()["code"] == "INVALID_STATE_TRANSITION"

    # Rollback: KB v1 is ACTIVE again, with the reason; the promoted version is retired.
    assert _post(approver, f"{KB}/{env.kb_version_id}/rollback", {"reason": ""}).status_code == 422
    back = _post(approver, f"{KB}/{env.kb_version_id}/rollback", {"reason": "misattributions"})
    assert back.status_code == 200, back.text
    assert back.json()["status"] == "ACTIVE" and back.json()["rollback_reason"] == "misattributions"
    assert approver.get(f"{KB}/{version_id}").json()["status"] == "RETIRED"
    # KB v1 has no APP_COLLECT_REFUND: the items need triage again (docs/11 §6), and the draft,
    # still PROMOTED, reads as rolled back.
    assert _queued(env) == queued
    rolled = approver.get(f"{DRAFTS}/{candidate}").json()
    assert rolled["status"] == "PROMOTED" and rolled["rolled_back"] is True


def test_only_a_backtested_draft_enters_shadow_and_one_at_a_time(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    editor = as_user()
    early = _shadow(editor, candidate)
    assert early.status_code == 409  # still a CANDIDATE
    _backtested(env, editor, candidate)
    with env.sessions.begin() as s:  # another version already in shadow
        active = active_version(s)
        assert active is not None
        insert_version(
            s, env.clock, active.kb, status=KbStatus.SHADOW, change_summary="x", parent_id=active.id
        )
    busy = _shadow(editor, candidate)
    assert busy.status_code == 409 and "in shadow" in busy.json()["detail"]


def test_shadow_takes_only_the_draft_the_engineer_reviewed(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """#362: someone edits and backtests the draft while a page still shows the old revision.
    The click names the version that page loaded, so it is refused, not applied to a revision
    the engineer never saw."""
    editor = as_user()
    _backtested(env, editor, candidate)
    reviewed = editor.get(f"{DRAFTS}/{candidate}").headers["ETag"]
    renamed = _patch(as_user(), candidate, {"name": "Collect-refund, renamed"}, reviewed)
    assert renamed.status_code == 200, renamed.text
    with env.owner.begin() as conn:  # and its new revision backtested
        conn.execute(
            text(
                "UPDATE delphi.typology_drafts SET status = 'BACKTESTED',"
                " backtested_revision = revision WHERE id = :d"
            ),
            {"d": candidate},
        )

    stale = _shadow(editor, candidate, reviewed)
    assert stale.status_code == 412, stale.text
    assert stale.json()["code"] == "VERSION_CONFLICT"
    missing = editor.post(f"{DRAFTS}/{candidate}/shadow", headers=BROWSER)
    assert missing.status_code == 422 and "If-Match" in missing.json()["detail"]
    draft = editor.get(f"{DRAFTS}/{candidate}").json()
    assert draft["status"] == "BACKTESTED" and draft["shadow_kb_version_id"] is None

    # Reloaded, the engineer sees the new revision and can put that one in shadow.
    shadowed = _shadow(editor, candidate)
    assert shadowed.status_code == 200, shadowed.text
    assert shadowed.json()["revision"] == draft["revision"]


def test_rejecting_a_draft_in_shadow_rejects_its_version(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    editor = as_user()
    _backtested(env, editor, candidate)
    version_id = _shadow(editor, candidate).json()["shadow_kb_version_id"]
    # The version goes with its draft, not on its own.
    alone = _post(editor, f"{KB}/{version_id}/reject", {"reason": "no"})
    assert alone.status_code == 409
    rejected = _post(editor, f"{DRAFTS}/{candidate}/reject", {"reason": "too broad"})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "REJECTED"
    assert rejected.json()["rejected_reason"] == "too broad"
    assert editor.get(f"{KB}/{version_id}").json()["status"] == "REJECTED"
    with env.owner.connect() as conn:
        assert conn.execute(select(typology_drafts.c.status)).scalar_one() == "REJECTED"


def test_a_version_built_on_an_older_active_is_stale(env: Env) -> None:  # noqa: F811
    """docs/07 §1: promotion needs the version's parent to be the current ACTIVE."""
    approver = _investigator(env)
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        older = insert_version(
            s, env.clock, active.kb, status=KbStatus.RETIRED, change_summary="older"
        )
        stale = insert_version(
            s, env.clock, active.kb, status=KbStatus.SHADOW, change_summary="x", parent_id=older
        )
    _evaluations(env, stale, MINIMUM)
    with pytest.raises(DelphiError) as raised, env.sessions.begin() as s:
        promote(
            s,
            env.clock,
            stale,
            by=approver.user_id,
            demo=False,
            model_hypotheses=model_hypotheses(s),
        )
    assert raised.value.code is ProblemCode.KB_STALE_PARENT


def _activate_mule_scorer(env: Env) -> None:  # noqa: F811
    """An ACTIVE MULE artifact: the promotion check reads only that one is ACTIVE."""
    model = TrainedModel(
        kind=ArtifactKind.MULE,
        blob=b"model",
        metrics={},
        feature_list=("a",),
        training_cutoff=env.clock.now(),
        gate_passed=True,
    )
    with env.sessions.begin() as s:
        store_artifact(s, env.clock, model, dataset_id=None, job_id=None)


def test_a_draft_breaking_the_open_mass_sum_is_refused_until_a_mule_scorer_covers_mule(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """docs/06 §11 (#366): with no MULE scorer, MULE (0.5) and the new typology at the default
    0.5 are both KB-only, 1.0 in all: refused before the old ACTIVE is retired. Once a MULE
    scorer is ACTIVE, MULE leaves the open-mass split and the same version is promoted."""
    editor = as_user()
    _backtested(env, editor, candidate, share=None)
    shadowed = _shadow(editor, candidate)
    assert shadowed.status_code == 200, shadowed.text
    version_id = shadowed.json()["shadow_kb_version_id"]
    _evaluations(env, version_id, MINIMUM)
    approver = as_user()
    for path in (f"{DRAFTS}/{candidate}/promote", f"{KB}/{version_id}/promote"):
        refused = _post(approver, path)
        assert refused.status_code == 422 and refused.json()["code"] == "KB_VALIDATION_FAILED"
        assert "APP_COLLECT_REFUND" in refused.json()["detail"]
        assert "MULE" in refused.json()["detail"]
    with env.sessions() as s:
        active = active_version(s)
        shadow = get_version(s, version_id)
    assert active is not None and active.id == env.kb_version_id
    assert shadow is not None and shadow.status is KbStatus.SHADOW
    assert approver.get(f"{DRAFTS}/{candidate}").json()["status"] == "IN_SHADOW"

    _activate_mule_scorer(env)
    promoted = _post(approver, f"{DRAFTS}/{candidate}/promote")
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["status"] == "PROMOTED"


def test_model_hypotheses_follow_the_active_sensing_models(env: Env) -> None:  # noqa: F811
    """Before a PRIOR model is trained, its configured classes; MULE only with a MULE scorer."""
    with env.sessions() as s:
        before = model_hypotheses(s)
    assert before["GUARDIAN_PAYMENT"] == {"GENUINE", "ATO", "APP_DIGITAL_ARREST", "APP_INVESTMENT"}
    assert before["CASE_ACCOUNT_REVIEW"] == {"GENUINE", "MULE"}
    assert "CASE_PAYMENT_HOLD" not in before
    _activate_mule_scorer(env)
    with env.sessions() as s:
        assert "MULE" in model_hypotheses(s)["GUARDIAN_PAYMENT"]


def _prior_model(env: Env, *classes: str) -> TrainedModel:  # noqa: F811
    """A PRIOR artifact with these classes: the open-mass check reads only its classes."""
    blob = io.BytesIO()
    joblib.dump({"format": PRIOR_BLOB_FORMAT, "classes": list(classes)}, blob)
    return TrainedModel(
        kind=ArtifactKind.PRIOR,
        blob=blob.getvalue(),
        metrics={},
        feature_list=("a",),
        training_cutoff=env.clock.now(),
        gate_passed=True,
    )


def _active_prior(env: Env) -> list[Any]:  # noqa: F811
    with env.sessions() as s:
        return list(
            s.execute(
                select(model_artifacts.c.id).where(
                    model_artifacts.c.kind == ArtifactKind.PRIOR.value,
                    model_artifacts.c.status == "ACTIVE",
                )
            ).scalars()
        )


def test_a_prior_model_that_breaks_the_open_mass_sum_is_not_activated(
    env: Env,  # noqa: F811
) -> None:
    """docs/06 §11 (#464): under KB v1 with no MULE scorer, MULE (0.5) is KB-only. A PRIOR model
    without APP_INVESTMENT adds its 0.5: 1.0 in all, so it is refused, nothing is stored, and
    the current PRIOR model stays ACTIVE. With a MULE scorer ACTIVE, the same model activates."""
    full = ("GENUINE", "ATO", "APP_DIGITAL_ARREST", "APP_INVESTMENT")
    with env.sessions.begin() as s:
        current = store_artifact(
            s, env.clock, _prior_model(env, *full), dataset_id=None, job_id=None
        )
    narrow = _prior_model(env, *full[:3])
    with pytest.raises(DelphiError) as refused, env.sessions.begin() as s:
        store_artifact(s, env.clock, narrow, dataset_id=None, job_id=None)
    assert refused.value.code is ProblemCode.KB_VALIDATION_FAILED
    assert "APP_INVESTMENT" in refused.value.detail and "MULE" in refused.value.detail
    assert _active_prior(env) == [current.id]
    with env.sessions() as s:
        stored = s.execute(
            select(func.count()).where(model_artifacts.c.kind == ArtifactKind.PRIOR.value)
        ).scalar_one()
    assert stored == 1

    _activate_mule_scorer(env)
    with env.sessions.begin() as s:
        activated = store_artifact(s, env.clock, narrow, dataset_id=None, job_id=None)
    assert _active_prior(env) == [activated.id]


@pytest.mark.parametrize("blob", [b"not a model", None], ids=["undecodable", "bad-sha256"])
def test_an_unreadable_active_prior_does_not_block_an_activation(
    env: Env,  # noqa: F811
    blob: bytes | None,
) -> None:
    """#477: an ACTIVE PRIOR blob that fails its SHA-256 or can't be decoded counts as the
    configured classes for the open-mass check, so activating a MULE scorer still works."""
    full = ("GENUINE", "ATO", "APP_DIGITAL_ARREST", "APP_INVESTMENT")
    with env.sessions.begin() as s:
        prior = store_artifact(s, env.clock, _prior_model(env, *full), dataset_id=None, job_id=None)
    with env.owner.begin() as conn:
        if blob is None:  # the stored bytes change, the checksum doesn't
            conn.execute(
                text("UPDATE delphi.model_artifacts SET blob = blob || '\\x00' WHERE id = :i"),
                {"i": prior.id},
            )
        else:  # undecodable bytes with a matching checksum
            conn.execute(
                text(
                    "UPDATE delphi.model_artifacts SET blob = :b, sha256 = sha256(:b) WHERE id = :i"
                ),
                {"b": blob, "i": prior.id},
            )
    with env.sessions() as s:
        assert model_hypotheses(s)["GUARDIAN_PAYMENT"] == set(full)
    _activate_mule_scorer(env)
    with env.sessions() as s:
        assert "MULE" in model_hypotheses(s)["GUARDIAN_PAYMENT"]


def test_a_draft_promotion_checks_a_prior_model_activated_while_it_waited(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """#476 review: with a MULE scorer ACTIVE, the draft's typology (0.5) is the only KB-only
    one, so it passes; a PRIOR model without APP_INVESTMENT passes on its own too. Together they
    are 1.0. The promotion waits for the activation, then reads the models it commits against,
    so it is refused rather than passing against the old PRIOR."""
    _activate_mule_scorer(env)
    editor = as_user()
    _backtested(env, editor, candidate, share=None)
    version_id = _shadow(editor, candidate).json()["shadow_kb_version_id"]
    _evaluations(env, version_id, MINIMUM)
    approver = as_user()
    results: list[Any] = []
    racer = threading.Thread(
        target=lambda: results.append(_post(approver, f"{DRAFTS}/{candidate}/promote"))
    )
    with env.sessions.begin() as s:  # holds the lifecycle lock until it commits
        narrow = _prior_model(env, "GENUINE", "ATO", "APP_DIGITAL_ARREST")
        activated = store_artifact(s, env.clock, narrow, dataset_id=None, job_id=None)
        racer.start()
        assert _waiting_on_lifecycle_lock(env), "the promotion did not wait for the lock"
    racer.join(10)
    [answer] = results
    assert answer.status_code == 422 and answer.json()["code"] == "KB_VALIDATION_FAILED"
    assert "APP_INVESTMENT" in answer.json()["detail"]
    assert _active_prior(env) == [activated.id]
    with env.sessions() as s:
        active = active_version(s)
    assert active is not None and active.id == env.kb_version_id


def test_a_rollback_that_breaks_the_open_mass_sum_is_refused(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """docs/06 §11 (#464): a version promoted while a MULE scorer covered MULE breaks the sum
    once that scorer is gone, so rolling back to it is refused and the ACTIVE version stays."""
    _activate_mule_scorer(env)
    editor = as_user()
    _backtested(env, editor, candidate, share=None)
    version_id = _shadow(editor, candidate).json()["shadow_kb_version_id"]
    _evaluations(env, version_id, MINIMUM)
    approver = as_user()
    assert _post(approver, f"{DRAFTS}/{candidate}/promote").status_code == 200
    back = _post(approver, f"{KB}/{env.kb_version_id}/rollback", {"reason": "misattributions"})
    assert back.status_code == 200, back.text
    with env.owner.begin() as conn:  # the MULE scorer goes (docs/06 §11: retiring one)
        conn.execute(
            text("UPDATE delphi.model_artifacts SET status = 'RETIRED' WHERE kind = 'MULE'")
        )

    refused = _post(approver, f"{KB}/{version_id}/rollback", {"reason": "bring it back"})
    assert refused.status_code == 422 and refused.json()["code"] == "KB_VALIDATION_FAILED"
    assert "APP_COLLECT_REFUND" in refused.json()["detail"]
    assert "MULE" in refused.json()["detail"]
    with env.sessions() as s:
        active = active_version(s)
        kept = get_version(s, version_id)
    assert active is not None and active.id == env.kb_version_id
    assert kept is not None and kept.status is KbStatus.RETIRED

    _activate_mule_scorer(env)
    again = _post(approver, f"{KB}/{version_id}/rollback", {"reason": "bring it back"})
    assert again.status_code == 200, again.text
    assert again.json()["status"] == "ACTIVE"


def test_a_candidate_is_not_promoted_directly_and_a_viewer_cannot_promote(
    env: Env,  # noqa: F811
    writer: tuple[TestClient, Principal],  # noqa: F811
) -> None:
    client, _ = writer
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        cand = insert_version(
            s,
            env.clock,
            active.kb,
            status=KbStatus.CANDIDATE,
            change_summary="x",
            parent_id=active.id,
        )
    refused = _post(client, f"{KB}/{cand}/promote")  # an investigator: no `fde`
    assert refused.status_code == 403
    approver = _investigator(env)
    client.app.dependency_overrides[current_principal] = lambda: Principal(  # type: ignore[attr-defined]
        approver.user_id, frozenset(Permission)
    )
    direct = _post(client, f"{KB}/{cand}/promote")
    assert direct.status_code == 409 and direct.json()["code"] == "INVALID_STATE_TRANSITION"


def _promotable_shadow(env: Env, created_by: UUID | None = None) -> int:  # noqa: F811
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        version_id = insert_version(
            s,
            env.clock,
            active.kb,
            status=KbStatus.SHADOW,
            change_summary="manual",
            parent_id=active.id,
            created_by=created_by,
        )
    _evaluations(env, version_id, MINIMUM)
    return version_id


def test_the_kb_route_applies_the_drafts_four_eyes_rule(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """#347 review: promoting a draft's version through /kb/versions still refuses its editor."""
    editor = as_user()
    _backtested(env, editor, candidate)
    version_id = _shadow(editor, candidate).json()["shadow_kb_version_id"]
    _evaluations(env, version_id, MINIMUM)
    own = _post(editor, f"{KB}/{version_id}/promote")
    assert own.status_code == 409 and own.json()["code"] == "FOUR_EYES_REQUIRED"
    other = _post(as_user(), f"{KB}/{version_id}/promote")
    assert other.status_code == 200 and other.json()["status"] == "ACTIVE"
    assert editor.get(f"{DRAFTS}/{candidate}").json()["status"] == "PROMOTED"


def test_a_version_from_no_draft_is_not_promoted_by_its_creator(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
) -> None:
    creator = as_user()
    me = creator.app.dependency_overrides[current_principal]().user_id  # type: ignore[attr-defined]
    version_id = _promotable_shadow(env, created_by=me)
    own = _post(creator, f"{KB}/{version_id}/promote")
    assert own.status_code == 409 and own.json()["code"] == "FOUR_EYES_REQUIRED"
    assert _post(as_user(), f"{KB}/{version_id}/promote").status_code == 200


def test_a_draft_built_on_a_retired_active_is_stale(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """#347 review: the stale-parent rule through the drafts route."""
    editor = as_user()
    _backtested(env, editor, candidate)
    version_id = _shadow(editor, candidate).json()["shadow_kb_version_id"]
    _evaluations(env, version_id, MINIMUM)
    with env.sessions.begin() as s:  # another version became ACTIVE meanwhile
        active = active_version(s)
        assert active is not None
        newer = insert_version(
            s, env.clock, active.kb, status=KbStatus.RETIRED, change_summary="newer"
        )
    with env.owner.begin() as conn:
        conn.execute(
            text("UPDATE delphi.kb_versions SET status = 'RETIRED' WHERE id = :a"),
            {"a": env.kb_version_id},
        )
        conn.execute(
            text("UPDATE delphi.kb_versions SET status = 'ACTIVE' WHERE id = :n"), {"n": newer}
        )
    stale = _post(as_user(), f"{DRAFTS}/{candidate}/promote")
    assert stale.status_code == 409 and stale.json()["code"] == "KB_STALE_PARENT"


def test_a_backtest_against_a_retired_active_does_not_enter_shadow(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """#119: the backtest compared the draft with an ACTIVE that has since been retired, so
    entering shadow refuses until the draft is backtested again."""
    editor = as_user()
    _backtested(env, editor, candidate)
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        newer = insert_version(
            s, env.clock, active.kb, status=KbStatus.RETIRED, change_summary="newer"
        )
    with env.owner.begin() as conn:
        conn.execute(
            text("UPDATE delphi.kb_versions SET status = 'RETIRED' WHERE id = :a"),
            {"a": env.kb_version_id},
        )
        conn.execute(
            text("UPDATE delphi.kb_versions SET status = 'ACTIVE' WHERE id = :n"), {"n": newer}
        )
    stale = _shadow(editor, candidate)
    assert stale.status_code == 409 and stale.json()["code"] == "KB_STALE_PARENT"
    assert editor.get(f"{DRAFTS}/{candidate}").json()["status"] == "BACKTESTED"


def test_demo_needs_the_demo_minimum(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
) -> None:
    """#347 review: under DELPHI_ENV=demo the minimum is scout.shadow_min_sessions_demo (10)."""
    client = as_user()
    platform = client.app.state.platform  # type: ignore[attr-defined]
    client.app.state.platform = replace(  # type: ignore[attr-defined]
        platform, settings=platform.settings.model_copy(update={"env": Environment.DEMO})
    )
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        version_id = insert_version(
            s, env.clock, active.kb, status=KbStatus.SHADOW, change_summary="x", parent_id=active.id
        )
    _evaluations(env, version_id, 9)
    short = _post(client, f"{KB}/{version_id}/promote")
    assert short.status_code == 409 and short.json()["code"] == "SHADOW_INSUFFICIENT"
    _evaluations(env, version_id, 1)
    assert _post(client, f"{KB}/{version_id}/promote").status_code == 200


def test_only_a_retired_version_is_rolled_back(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
) -> None:
    refused = _post(as_user(), f"{KB}/{env.kb_version_id}/rollback", {"reason": "why"})
    assert refused.status_code == 409 and refused.json()["code"] == "INVALID_STATE_TRANSITION"


def test_a_version_that_was_never_active_is_not_rolled_back(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
) -> None:
    """#347 review: the demo reset retires a leftover SHADOW; RETIRED alone does not make it a
    version that once served, so rolling back to it would skip promotion's checks."""
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        never = insert_version(
            s, env.clock, active.kb, status=KbStatus.RETIRED, change_summary="old shadow"
        )
    refused = _post(as_user(), f"{KB}/{never}/rollback", {"reason": "why"})
    assert refused.status_code == 409 and "never ACTIVE" in refused.json()["detail"]


def _waiting_on_lifecycle_lock(env: Env, timeout_s: float = 10.0) -> bool:  # noqa: F811
    """Whether another connection waits on the lifecycle advisory lock, polled until
    ``timeout_s``."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with env.owner.connect() as conn:
            waiting = conn.execute(
                text(
                    f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE} AND locktype = 'advisory'"
                    " AND objid = :k AND NOT granted"
                ),
                {"k": KB_LIFECYCLE_LOCK_KEY},
            ).scalar_one()
        if waiting:
            return True
        time.sleep(0.05)
    return False


def test_a_reject_racing_a_shadow_waits_and_then_refuses(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """#347 review: a reject of the version waits for the shadow that is creating it, then sees
    its draft and refuses, so a version is never REJECTED under a draft still IN_SHADOW."""
    editor = as_user()
    _backtested(env, editor, candidate)
    user_id = editor.app.dependency_overrides[current_principal]().user_id  # type: ignore[attr-defined]
    results: list[Any] = []
    with env.sessions.begin() as s:  # holds the lifecycle lock until it commits
        active = active_version(s)
        assert active is not None
        row = shadow_draft(
            s, env.clock, active, candidate, expected_version=_version(s, candidate), by=user_id
        )
        version_id = row.shadow_kb_version_id
        racer = threading.Thread(
            target=lambda: results.append(
                _post(editor, f"{KB}/{version_id}/reject", {"reason": "x"})
            )
        )
        racer.start()
        # Commit only once the reject is waiting on the lifecycle lock: without the route's
        # lock it never waits, and this fails (#347 review).
        assert _waiting_on_lifecycle_lock(env), "the reject did not wait for the lock"
        assert results == []
    racer.join(10)
    [answer] = results
    assert answer.status_code == 409 and "reject the draft" in answer.json()["detail"]
    assert editor.get(f"{KB}/{version_id}").json()["status"] == "SHADOW"


def test_a_promotion_racing_a_shadow_waits_and_keeps_the_drafts_rule(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """#347 review: a promotion of the version waits for the shadow creating it, then applies
    the draft's four-eyes rule (the editor is refused), not the creator-only rule."""
    editor = as_user()
    _backtested(env, editor, candidate)
    user_id = editor.app.dependency_overrides[current_principal]().user_id  # type: ignore[attr-defined]
    results: list[Any] = []
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        row = shadow_draft(
            s, env.clock, active, candidate, expected_version=_version(s, candidate), by=user_id
        )
        version_id = row.shadow_kb_version_id
        racer = threading.Thread(
            target=lambda: results.append(_post(editor, f"{KB}/{version_id}/promote"))
        )
        racer.start()
        assert _waiting_on_lifecycle_lock(env), "the promotion did not wait for the lock"
    racer.join(10)
    [answer] = results
    assert answer.status_code == 409 and answer.json()["code"] == "FOUR_EYES_REQUIRED"


def test_the_shadow_report_compares_the_shadow_with_active(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """docs/11 §5: agreement with ACTIVE, the disagreements, and what the new typology explains."""
    editor = as_user()
    assert editor.get(f"{DRAFTS}/{candidate}/shadow-report").status_code == 409  # not in shadow
    _backtested(env, editor, candidate)
    version_id = _shadow(editor, candidate).json()["shadow_kb_version_id"]
    new = {"APP_COLLECT_REFUND": 0.7, "GENUINE": 0.3}
    old = {"APP_COLLECT_REFUND": 0.1, "GENUINE": 0.9}
    with env.owner.begin() as conn:
        for posterior, decision, agrees in (
            (new, "HOLD_FOR_REVIEW", False),
            (old, "RELEASE", True),
            (old, "RELEASE", True),
            (new, "PROTECTIVE_HOLD", True),
        ):
            conn.execute(
                text(
                    "INSERT INTO delphi.shadow_evaluations (kb_version_id, subject_type,"
                    " subject_id, posterior, decision, agrees, at)"
                    " VALUES (:v, 'GUARDIAN_SESSION', gen_random_uuid(), CAST(:p AS jsonb), :d,"
                    " :a, now())"
                ),
                {"v": version_id, "p": json.dumps(posterior), "d": decision, "a": agrees},
            )
    report = editor.get(f"{DRAFTS}/{candidate}/shadow-report")
    assert report.status_code == 200, report.text
    body = report.json()
    assert (body["evaluations"], body["agreeing"], body["agreement_rate"]) == (4, 3, 0.75)
    assert body["new_hypotheses"] == ["APP_COLLECT_REFUND"] and body["attributed_to_new"] == 2
    [disagreement] = body["disagreements"]
    assert disagreement["shadow_decision"] == "HOLD_FOR_REVIEW"
    assert body["shadow_only_sources"] == []  # VALID enables no source
    # #525: the minimum a promotion needs, as it checks it: KB v1's, fewer in DEMO mode.
    assert body["minimum_sessions"] == 200
    platform = editor.app.state.platform  # type: ignore[attr-defined]
    demo = replace(
        platform, settings=platform.settings.model_copy(update={"env": Environment.DEMO})
    )
    editor.app.state.platform = demo  # type: ignore[attr-defined]
    try:
        assert editor.get(f"{DRAFTS}/{candidate}/shadow-report").json()["minimum_sessions"] == 10
    finally:
        editor.app.state.platform = platform  # type: ignore[attr-defined]


def test_the_report_counts_each_subject_once_and_names_shadow_only_sources(
    env: Env,  # noqa: F811
) -> None:
    """A subject evaluated twice counts once, by its latest evaluation, in the report and in the
    promotion minimum; a source ACTIVE has disabled and the shadow enables is listed."""
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        source = active.kb.sources["COLLECT_INTENT_CHECK"]
        assert not source.enabled
        kb = active.kb.model_copy(
            update={
                "sources": {
                    **active.kb.sources,
                    "COLLECT_INTENT_CHECK": source.model_copy(update={"enabled": True}),
                }
            }
        )
        version_id = insert_version(
            s, env.clock, kb, status=KbStatus.SHADOW, change_summary="x", parent_id=active.id
        )
    subject = uuid4()
    with env.owner.begin() as conn:
        for agrees, at in ((False, "2026-01-01T00:00:00Z"), (True, "2026-01-02T00:00:00Z")):
            conn.execute(
                text(
                    "INSERT INTO delphi.shadow_evaluations (kb_version_id, subject_type,"
                    " subject_id, posterior, decision, agrees, at)"
                    " VALUES (:v, 'GUARDIAN_SESSION', :s, '{\"GENUINE\": 1.0}', 'RELEASE', :a,"
                    " CAST(:at AS timestamptz))"
                ),
                {"v": version_id, "s": subject, "a": agrees, "at": at},
            )
    _evaluations(env, version_id, 1)
    with env.sessions() as s:
        report = shadow_report(s, version_id)
        assert count_shadow_evaluations(s, version_id) == 2
    assert (report["evaluations"], report["agreeing"], report["disagreements"]) == (2, 2, [])
    assert report["shadow_only_sources"] == ["COLLECT_INTENT_CHECK"]


def test_a_promotion_during_a_scout_run_never_gives_a_duplicate_candidate(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """RUN_SCOUT reads ACTIVE without the lifecycle lock. A promotion committing after that read
    leaves the run holding the old KB, which lacks the new key, so the queue lets the promoted
    cluster's members through. The run checks ACTIVE again before writing drafts, so it writes
    no CANDIDATE for a typology ACTIVE already has (#119, #424 review). No sleeps: the run is
    handed the KB it would have read before the promotion."""
    editor = as_user()
    _backtested(env, editor, candidate)
    version_id = _shadow(editor, candidate).json()["shadow_kb_version_id"]
    _evaluations(env, version_id, MINIMUM)
    approver = as_user()
    assert _post(approver, f"{DRAFTS}/{candidate}/promote").status_code == 200
    with env.sessions() as s:
        before = get_version(s, env.kb_version_id)  # what the run read before the promotion
        assert before is not None and "APP_COLLECT_REFUND" not in before.kb.hypotheses
        stale = before.kb
        # Under the old KB, the promoted cluster's members are still queued: the race is real.
        assert _queued(env) == set() and len(queue_items(s, stale, limit=200)) > 0
    with env.sessions.begin() as s:
        run_scout(s, env.clock, stale, max_items=500)
    with env.owner.connect() as conn:
        drafts = list(conn.execute(text("SELECT status FROM delphi.typology_drafts")).scalars())
        runs = list(conn.execute(text("SELECT n_clusters FROM delphi.scout_runs")).scalars())
    assert drafts == ["PROMOTED"]
    assert sorted(runs) == [0, 1]  # the fixture's run found the cluster; this one wrote none


def test_a_run_that_saw_a_promotion_mid_run_is_no_auto_trigger_checkpoint(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """A run whose re-check finds ACTIVE changed may leave a cluster to the next run. Its items
    entered before it started, so counting from its start would never count them toward an
    automatic run (#119, #432 review). Such a run records `active_changed` and the trigger then
    counts in the lookback; the next run that sees no change is the checkpoint again."""
    editor = as_user()
    _backtested(env, editor, candidate)
    version_id = _shadow(editor, candidate).json()["shadow_kb_version_id"]
    _evaluations(env, version_id, MINIMUM)
    assert _post(as_user(), f"{DRAFTS}/{candidate}/promote").status_code == 200
    with env.sessions() as s:
        before = get_version(s, env.kb_version_id)  # what the run read before the promotion
        assert before is not None
        stale = before.kb
        current = active_version(s)
        assert current is not None
        threshold = current.kb.config.scout.auto_trigger_new_items
    for minute in range(threshold):  # waiting in the queue before the run starts
        _decided(env, unexplained=True, minutes=10 + minute)
    env.clock.advance(timedelta(hours=1))
    with env.sessions.begin() as s:
        changed = run_scout(s, env.clock, stale, max_items=500)
    with env.sessions() as s:
        assert new_items_since_last_run(s, current.kb, env.clock.now()) == threshold
    env.clock.advance(timedelta(minutes=1))
    with env.sessions.begin() as s:
        settled = run_scout(s, env.clock, current.kb, max_items=500)
    with env.sessions() as s:
        assert new_items_since_last_run(s, current.kb, env.clock.now()) == 0
    with env.owner.connect() as conn:
        flags = dict(
            conn.execute(
                select(scout_runs.c.id, scout_runs.c.params["active_changed"].as_boolean())
            ).all()
        )
    assert flags[changed] is True and flags[settled] is False


def _active_moves_on(env: Env) -> int:  # noqa: F811
    """Another version becomes ACTIVE (as a rollback or promotion would): its id."""
    with env.sessions.begin() as s:
        active = active_version(s)
        assert active is not None
        newer = insert_version(
            s, env.clock, active.kb, status=KbStatus.RETIRED, change_summary="newer"
        )
    with env.owner.begin() as conn:
        conn.execute(
            text("UPDATE delphi.kb_versions SET status = 'RETIRED' WHERE status = 'ACTIVE'")
        )
        conn.execute(
            text("UPDATE delphi.kb_versions SET status = 'ACTIVE' WHERE id = :n"), {"n": newer}
        )
    return newer


def test_a_stale_shadow_is_recreated_on_the_current_active(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """#352, docs/07 §1 "Recreate on current ACTIVE": the draft's revision becomes a new SHADOW
    version on ACTIVE, the stale one is REJECTED (`superseded by rebase`), and the draft, still
    IN_SHADOW, is promoted from the new one."""
    editor = as_user()
    _backtested(env, editor, candidate)
    stale = _shadow(editor, candidate).json()["shadow_kb_version_id"]
    _evaluations(env, stale, MINIMUM)
    # Nothing to recreate while the parent is ACTIVE.
    current = _post(editor, f"{DRAFTS}/{candidate}/rebase")
    assert current.status_code == 409 and current.json()["code"] == "INVALID_STATE_TRANSITION"
    newer = _active_moves_on(env)
    approver = as_user()
    refused = _post(approver, f"{DRAFTS}/{candidate}/promote")
    assert refused.status_code == 409 and refused.json()["code"] == "KB_STALE_PARENT"

    rebased = _post(approver, f"{DRAFTS}/{candidate}/rebase")
    assert rebased.status_code == 200, rebased.text
    body = rebased.json()
    fresh = body["shadow_kb_version_id"]
    assert body["status"] == "IN_SHADOW" and fresh != stale
    assert rebased.headers["ETag"] == f'"{body["version"]}"'
    with env.sessions() as s:
        new_version = get_version(s, fresh)
        old_version = get_version(s, stale)
        assert new_version is not None and old_version is not None
        assert new_version.status is KbStatus.SHADOW and new_version.parent_id == newer
        assert old_version.status is KbStatus.REJECTED
        assert count_shadow_evaluations(s, fresh) == 0  # its shadow starts from none
        reasons = s.execute(
            select(audit_log.c.payload["reason"].astext).where(
                audit_log.c.action == "kb.version.rejected",
                audit_log.c.entity_id == str(stale),
            )
        ).scalars()
        assert list(reasons) == ["superseded by rebase"]
        assert (
            s.execute(
                select(func.count()).where(
                    audit_log.c.action == "scout.draft.rebased",
                    audit_log.c.entity_id == str(candidate),
                )
            ).scalar_one()
            == 1
        )
    # A rebase did not make the approver an editor: four-eyes still lets them promote it.
    _evaluations(env, fresh, MINIMUM)
    promoted = _post(approver, f"{DRAFTS}/{candidate}/promote")
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["status"] == "PROMOTED"
    assert approver.get(f"{KB}/{fresh}").json()["status"] == "ACTIVE"


def test_only_a_draft_in_shadow_is_rebased(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    editor = as_user()
    _backtested(env, editor, candidate)
    answer = _post(editor, f"{DRAFTS}/{candidate}/rebase")
    assert answer.status_code == 409 and answer.json()["code"] == "INVALID_STATE_TRANSITION"
    assert _post(editor, f"{DRAFTS}/{uuid4()}/rebase").status_code == 404


def test_a_draft_reject_takes_the_lifecycle_lock_first(
    env: Env,  # noqa: F811
    as_user: Callable[[], TestClient],
    candidate: UUID,  # noqa: F811
) -> None:
    """#352: rejecting a draft in shadow locks its row, then writes kb_versions. It takes the
    lifecycle lock before the row, as the demo reset does before its table locks, so the two
    queue instead of deadlocking."""
    editor = as_user()
    _backtested(env, editor, candidate)
    version_id = _shadow(editor, candidate).json()["shadow_kb_version_id"]
    results: list[Any] = []
    holder = env.owner.connect()
    tx = holder.begin()
    holder.execute(select(func.pg_advisory_xact_lock(KB_LIFECYCLE_LOCK_KEY)))
    racer = threading.Thread(
        target=lambda: results.append(
            _post(editor, f"{DRAFTS}/{candidate}/reject", {"reason": "too broad"})
        )
    )
    racer.start()
    try:
        assert _waiting_on_lifecycle_lock(env), "the reject did not wait for the lock"
        with env.owner.connect() as conn:  # nor does it hold the draft's row yet
            locked = conn.execute(
                text("SELECT id FROM delphi.typology_drafts WHERE id = :d FOR UPDATE NOWAIT"),
                {"d": candidate},
            ).first()
        assert locked is not None
        tx.commit()
    finally:
        holder.close()
        racer.join(10)
    [answer] = results
    assert answer.status_code == 200, answer.text
    assert editor.get(f"{KB}/{version_id}").json()["status"] == "REJECTED"
