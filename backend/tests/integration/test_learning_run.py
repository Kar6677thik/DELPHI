"""RUN_LEARNING on a real database (docs/12 §2, FR-LRN-01/02, #120): labelled sessions of ACTIVE's
lineage update its likelihood rows into a CANDIDATE version with a diff report; runs accumulate
on the newest pending candidate, move through the backlog oldest first, never read a subject
twice, and one runs at a time."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text, update

from delphi.guardian.tables import guardian_sessions
from delphi.kb.issues import Issue
from delphi.kb.store import KbStatus, active_version, get_version, kb_versions
from delphi.learning import run as learning
from delphi.learning.dirichlet import LearningParams
from delphi.learning.run import (
    learning_contributions,
    learning_runs,
    learning_skips,
    request_learning_run,
    run_learning,
)
from delphi.platform.errors import DelphiError, ProblemCode
from delphi.platform.locks import LEARNING_REQUEST_LOCK_KEY, LEARNING_RUN_LOCK_KEY

from ._db import OWN_DATABASE
from .test_cases import T0, Env, env  # noqa: F401 - fixtures
from .test_scout_queue import _decided
from .test_scout_run import _with_outcomes

P_MODEL = {"GENUINE": 0.7, "ATO": 0.1, "APP_DIGITAL_ARREST": 0.1, "APP_INVESTMENT": 0.1}
PARAMS = LearningParams(holdout_share=0.2)


def _labelled(
    env: Env,  # noqa: F811
    minutes: int,
    outcome: str | None,
    hypothesis: str = "GENUINE",
    *,
    known_at: datetime = T0,
    source: str = "INVESTIGATOR_DISPOSITION",
) -> UUID:
    session_id = _decided(env, unexplained=False, minutes=minutes)
    if outcome is not None:
        _with_outcomes(env, session_id, {"CALL_STATUS": outcome})
    with env.owner.begin() as conn:
        conn.execute(
            update(guardian_sessions)
            .where(guardian_sessions.c.id == session_id)
            .values(p_model=P_MODEL, anomaly_percentile=0.5)
        )
        payment = conn.execute(
            select(guardian_sessions.c.payment_id).where(guardian_sessions.c.id == session_id)
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO delphi.labels (id, subject_type, subject_id, hypothesis_key,"
                " label_source, known_at) VALUES (gen_random_uuid(), 'PAYMENT', :p, :h, :s, :t)"
            ),
            {"p": payment, "h": hypothesis, "s": source, "t": known_at},
        )
    return session_id


def _run(
    env: Env,  # noqa: F811
    max_subjects: int = 1_000,
    job_id: UUID | None = None,
) -> dict[str, Any]:
    with env.sessions.begin() as s:
        return run_learning(s, env.clock, job_id=job_id, params=PARAMS, max_subjects=max_subjects)


def _skipped(env: Env) -> set[UUID]:  # noqa: F811
    with env.owner.connect() as conn:
        return {r.subject_id for r in conn.execute(select(learning_skips))}


def _counted(env: Env) -> set[UUID]:  # noqa: F811
    with env.owner.connect() as conn:
        return {r.subject_id for r in conn.execute(select(learning_contributions))}


def _ess(env: Env, version_id: int) -> float:  # noqa: F811
    with env.sessions() as s:
        version = get_version(s, version_id)
    assert version is not None
    return version.kb.hypotheses["GENUINE"].likelihoods["CALL_STATUS"].ess


def _waiting_on(env: Env, key: int, timeout_s: float = 10.0) -> bool:  # noqa: F811
    """Whether another connection waits on advisory lock ``key``, polled until ``timeout_s``."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with env.owner.connect() as conn:
            waiting = conn.execute(
                text(
                    f"SELECT count(*) FROM pg_locks WHERE {OWN_DATABASE} AND locktype = 'advisory'"
                    " AND objid = :k AND NOT granted"
                ),
                {"k": key},
            ).scalar_one()
        if waiting:
            return True
        time.sleep(0.05)
    return False


def test_a_run_learns_a_candidate_and_the_next_run_builds_on_it(env: Env) -> None:  # noqa: F811
    # Genuine customers here are on a call with a known contact, rare for GENUINE in KB v1.
    sessions = [_labelled(env, m, "ON_CALL_KNOWN_CONTACT") for m in range(10)]
    first = _run(env)
    c1 = first["candidate_kb_version_id"]
    assert c1 is not None
    assert (first["subjects"], first["observations"], first["held_out"]) == (8, 8, 2)
    [row] = first["top_rows"]
    assert (row["source"], row["hypothesis"], row["observations_added"]) == (
        "CALL_STATUS",
        "GENUINE",
        8,
    )
    losses = first["held_out_log_loss"]
    assert losses["candidate"] < losses["parent"]  # the held-out two are better explained
    with env.sessions() as s:
        candidate = get_version(s, c1)
        active = active_version(s)
    assert candidate is not None and active is not None
    assert candidate.status is KbStatus.CANDIDATE and candidate.parent_id == active.id
    assert first["base_kb_version_id"] == active.id
    assert "8 labelled subjects, 8 observations" in candidate.change_summary
    assert _ess(env, c1) == pytest.approx(28.0)  # KB v1's 20 + 8
    assert _counted(env) == set(sessions[:8])  # the held-out two are not counted

    # The held-out two are learned by the next run (too few to hold any out), on top of the
    # pending candidate: its learning is kept, not replaced (#351 review).
    second = _run(env)
    assert (second["subjects"], second["observations"], second["held_out"]) == (2, 2, 0)
    assert second["base_kb_version_id"] == c1
    c2 = second["candidate_kb_version_id"]
    assert c2 is not None and _ess(env, c2) == pytest.approx(30.0)  # 20 + 8 + 2
    with env.sessions() as s:
        later = get_version(s, c2)
    assert later is not None and later.parent_id == active.id
    third = _run(env)
    assert third["rows_changed"] == 0 and third["candidate_kb_version_id"] is None
    with env.owner.connect() as conn:
        runs = conn.execute(select(func.count()).select_from(learning_runs)).scalar_one()
    assert _counted(env) == set(sessions) and runs == 3


def test_a_rejected_candidate_is_not_built_on(env: Env) -> None:  # noqa: F811
    for m in range(10):
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    c1 = _run(env)["candidate_kb_version_id"]
    with env.owner.begin() as conn:
        conn.execute(
            update(kb_versions).where(kb_versions.c.id == c1).values(status=KbStatus.REJECTED.value)
        )
    second = _run(env)  # the two held out by the first run
    with env.sessions() as s:
        active = active_version(s)
    assert active is not None and second["base_kb_version_id"] == active.id
    assert _ess(env, second["candidate_kb_version_id"]) == pytest.approx(22.0)


def test_runs_read_oldest_first_in_batches_and_move_through_the_backlog(
    env: Env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#351 review: a capped run reads the oldest subjects not yet learned, so the next run
    reaches the ones after them; reads and contribution writes go in batches."""
    monkeypatch.setattr(learning, "BATCH", 2)
    monkeypatch.setattr(learning, "WRITE_BATCH", 2)
    sessions = [_labelled(env, m, "ON_CALL_KNOWN_CONTACT") for m in range(10)]
    first = _run(env, max_subjects=5)  # reads 0-4 in three batches, holds out 4
    assert (first["subjects"], first["held_out"]) == (4, 1)
    assert _counted(env) == set(sessions[:4])  # four rows in two writes
    second = _run(env, max_subjects=5)  # reads 4-8, holds out 8
    assert (second["subjects"], second["held_out"]) == (4, 1)
    assert _counted(env) == set(sessions[:8])


def test_unlabelled_unexplained_and_unobserved_subjects_are_not_read(env: Env) -> None:  # noqa: F811
    _decided(env, unexplained=False, minutes=0)  # no label, no outcome
    for m in range(5):
        _labelled(env, m + 1, "ON_CALL_KNOWN_CONTACT", hypothesis="UNEXPLAINED")
    _labelled(env, 9, None)  # labelled, but no completed probe
    done = _run(env)
    assert done["subjects"] == 0 and done["held_out"] == 0
    assert done["rows_changed"] == 0 and done["candidate_kb_version_id"] is None
    assert _counted(env) == set()


def test_a_candidate_that_fails_validation_fails_the_run_and_stores_nothing(
    env: Env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for m in range(5):
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    monkeypatch.setattr(
        learning,
        "validate_kb",
        lambda kb, names: [Issue("hypotheses.GENUINE.CALL_STATUS", "ESS_RANGE", "too big")],
    )
    with pytest.raises(DelphiError) as raised:
        _run(env)
    assert raised.value.code is ProblemCode.VALIDATION_FAILED
    with env.owner.connect() as conn:
        runs = conn.execute(select(func.count()).select_from(learning_runs)).scalar_one()
        candidates = conn.execute(
            select(func.count())
            .select_from(kb_versions)
            .where(kb_versions.c.status == KbStatus.CANDIDATE.value)
        ).scalar_one()
    assert runs == 0 and candidates == 0 and _counted(env) == set()


def test_a_run_waits_for_the_one_before_it_and_counts_nothing_twice(env: Env) -> None:  # noqa: F811
    for m in range(10):
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    results: list[dict[str, Any]] = []
    with env.sessions.begin() as s:
        first = run_learning(s, env.clock, job_id=None, params=PARAMS, max_subjects=1_000)
        racer = threading.Thread(target=lambda: results.append(_run(env)))
        racer.start()
        assert _waiting_on(env, LEARNING_RUN_LOCK_KEY), "the second run did not wait"
        assert results == []
    racer.join(10)
    [second] = results
    assert first["subjects"] == 8 and second["subjects"] == 2  # only the held-out two


def test_a_second_request_waits_for_the_first_and_is_refused(env: Env) -> None:  # noqa: F811
    errors: list[DelphiError] = []

    def request() -> None:
        try:
            with env.sessions.begin() as s:
                request_learning_run(s, env.clock, idempotency_key=str(uuid4()), created_by=None)
        except DelphiError as e:
            errors.append(e)

    with env.sessions.begin() as s:
        request_learning_run(s, env.clock, idempotency_key=str(uuid4()), created_by=None)
        racer = threading.Thread(target=request)
        racer.start()
        assert _waiting_on(env, LEARNING_REQUEST_LOCK_KEY), "the request did not wait"
    racer.join(10)
    [error] = errors
    assert error.code is ProblemCode.JOB_ALREADY_RUNNING


def test_a_label_not_yet_known_is_not_read_and_does_not_outrank_a_known_one(
    env: Env,  # noqa: F811
) -> None:
    """#351 review: labels are read as known at the run's time, before precedence."""
    later = T0 + timedelta(hours=1)
    future = _labelled(env, 0, "ON_CALL_KNOWN_CONTACT", known_at=later)
    outranked = _labelled(env, 1, "ON_CALL_KNOWN_CONTACT", source="NO_COMPLAINT_60D")
    with env.owner.begin() as conn:  # an investigator's ATO label, known only later
        payment = conn.execute(
            select(guardian_sessions.c.payment_id).where(guardian_sessions.c.id == outranked)
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO delphi.labels (id, subject_type, subject_id, hypothesis_key,"
                " label_source, known_at) VALUES (gen_random_uuid(), 'PAYMENT', :p, 'ATO',"
                " 'INVESTIGATOR_DISPOSITION', :t)"
            ),
            {"p": payment, "t": later},
        )
    first = _run(env)
    [row] = first["top_rows"]
    assert (first["subjects"], row["hypothesis"]) == (1, "GENUINE")  # not ATO, not yet known
    assert _counted(env) == {outranked}
    env.clock.advance(timedelta(hours=2))
    assert _run(env)["subjects"] == 1 and _counted(env) == {outranked, future}


def test_subjects_that_teach_nothing_are_skipped_not_learned(env: Env) -> None:  # noqa: F811
    """#351 review: a label whose hypothesis ACTIVE lacks takes no held-out place, and an
    observation the update skips is not recorded as learned. Such subjects are skipped under
    this ACTIVE: not read again until ACTIVE changes."""
    invalid = _labelled(env, -1, "NO_SUCH_OUTCOME")  # the oldest: it trains
    good = [_labelled(env, m, "ON_CALL_KNOWN_CONTACT") for m in range(8)]
    unknown = [
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT", hypothesis="APP_NOT_IN_THE_KB") for m in (8, 9)
    ]
    first = _run(env)
    # Nine usable (the invalid one and the eight good); the latest good one is held out. The
    # two with an unknown hypothesis neither train nor take its place.
    assert (first["held_out"], first["subjects"], first["observations"]) == (1, 8, 7)
    assert first["skipped"] == 3
    assert _counted(env) == set(good[:7])
    assert _skipped(env) == {invalid, *unknown}
    second = _run(env)  # only the one held out: the skipped ones are not read again
    assert (second["subjects"], second["held_out"], second["skipped"]) == (1, 0, 0)
    assert _counted(env) == set(good)


def test_a_retried_job_returns_its_run(env: Env) -> None:  # noqa: F811
    """#351 review: one run per job (`learning_runs.job_id` is unique)."""
    for m in range(5):
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    with env.sessions.begin() as s:
        job = request_learning_run(
            s, env.clock, idempotency_key=str(uuid4()), created_by=None
        ).job_id
    first = _run(env, job_id=job)
    again = _run(env, job_id=job)
    # The stored report comes back from JSON (lists, not tuples): compare what identifies it.
    assert (again["learning_run_id"], again["candidate_kb_version_id"]) == (
        first["learning_run_id"],
        first["candidate_kb_version_id"],
    )
    assert again["subjects"] == first["subjects"] == 4
    with env.owner.connect() as conn:
        runs = conn.execute(select(func.count()).select_from(learning_runs)).scalar_one()
    assert runs == 1


def test_a_candidate_in_shadow_is_still_built_on(env: Env) -> None:  # noqa: F811
    """#351 review: a learning candidate moved into shadow keeps its learning."""
    for m in range(10):
        _labelled(env, m, "ON_CALL_KNOWN_CONTACT")
    c1 = _run(env)["candidate_kb_version_id"]
    with env.owner.begin() as conn:
        conn.execute(
            update(kb_versions).where(kb_versions.c.id == c1).values(status=KbStatus.SHADOW.value)
        )
    second = _run(env)
    assert second["base_kb_version_id"] == c1
    assert _ess(env, second["candidate_kb_version_id"]) == pytest.approx(30.0)


def test_the_keyset_read_of_decided_sessions_walks_an_index(env: Env) -> None:  # noqa: F811
    """#353: a batch reads decided sessions in (decided_at, id) order from an index instead of
    sorting every qualifying one. Sorting is switched off, so the plan shows whether an index
    gives the order: on this small table the planner would otherwise pick a sort."""
    for m in range(3):
        _labelled(env, m, "NOT_ON_CALL")
    with env.owner.begin() as conn:
        conn.execute(text("SET LOCAL enable_sort = off"))
        plan = "\n".join(
            r[0]
            for r in conn.execute(
                text(
                    "EXPLAIN SELECT id FROM delphi.guardian_sessions"
                    " WHERE status = 'DECIDED' AND (decided_at, id) > (:t, :i)"
                    " ORDER BY decided_at, id LIMIT 2000"
                ),
                {"t": T0, "i": uuid4()},
            )
        )
    assert "guardian_sessions_decided_idx" in plan, plan
    assert "Sort" not in plan, plan
