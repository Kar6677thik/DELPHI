"""ENG-S3 (docs/21 §3, FR-CHS-03, #116): Ravi's complaint at T0 and Ring-7's schedule.

End to end on a real database seeded with the `test` profile and its personas: the `DEMO_STORY`
S3 job releases Ravi's ₹3,00,000 to Ring-7 10 minutes before T0, schedules the ring's onward
transfers (those already due have moved) and files the complaint. An investigator then starts
the chase from the complaint, with the api's scored candidates, and approves the top 3.

- the top 3 candidates have net > 0;
- every lien amount ≤ the traced taint;
- conservation holds: Σ T_now + leakage + in flight + pruned = the reported ₹3,00,000.

Needs PostgreSQL (DELPHI_TEST_DATABASE_URL), like the integration tests. If it fails because of
the simulator, fix the persona script (docs/21 §3), never KB v1.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from delphi.chase.api import approve_liens, chase_candidates, create_operation, liens
from delphi.chase.ledger import CASH_OUT_CHANNEL, load_trace_inputs
from delphi.chase.tracer import conservation_gap, trace
from delphi.cli import chase_candidates_for
from delphi.kb.model import KnowledgeBase
from delphi.platform.accounts import Role
from delphi.platform.jobs import JobStatus

from ..integration.conftest import admin_url, create_database  # noqa: F401 - pytest fixtures
from ..integration.test_demo_story import Bank, seeded  # noqa: F401 - pytest fixture
from ..integration.test_demo_story_s3 import AMOUNT, run_s3
from ..integration.test_guardian_phone_api import _user

TOP = 3


def test_eng_s3(seeded: Bank, kb: KnowledgeBase) -> None:  # noqa: F811
    story = run_s3(seeded)
    assert story["status"] == JobStatus.SUCCEEDED, story["error"]
    complaint = UUID(story["result"]["complaint_id"])
    investigator = _user(seeded.env(), Role.INVESTIGATOR)

    with seeded.sessions.begin() as s:
        operation = create_operation(
            s,
            seeded.clock,
            complaint_id=complaint,
            payment_ids=[],
            created_by=investigator.user_id,
            source=chase_candidates_for(),
        )
    k = chase_candidates.c
    with seeded.sessions() as s:
        top = s.execute(
            select(k.id, k.account_id, k.taint_paise, k.net_paise)
            .where(k.operation_id == operation, k.rank <= TOP)
            .order_by(k.rank)
        ).all()
    assert len(top) == TOP
    assert all(c.net_paise is not None and c.net_paise > 0 for c in top), top

    with seeded.sessions.begin() as s:
        approve_liens(
            s, seeded.clock, operation, [c.id for c in top], approved_by=investigator.user_id
        )
    with seeded.sessions() as s:
        placed = s.execute(
            select(liens.c.account_id, liens.c.amount_paise, liens.c.taint_at_approval_paise).where(
                liens.c.operation_id == operation
            )
        ).all()
    assert len(placed) == TOP
    taint = {c.account_id: c.taint_paise for c in top}
    for lien in placed:
        assert 0 < lien.amount_paise <= lien.taint_at_approval_paise
        assert lien.amount_paise <= taint[lien.account_id]

    floor = round(kb.config.chase.min_trace_inr * 100)
    with seeded.app.connect() as conn:
        sources, moves = load_trace_inputs(
            conn,
            [UUID(p) for p in story["result"]["payment_ids"]],
            until=seeded.clock.now(),
            min_trace_paise=floor,
        )
    traced = trace(sources, moves, min_trace_paise=floor, cash_out_channel=CASH_OUT_CHANNEL)
    assert traced.initial_paise == AMOUNT
    assert conservation_gap(traced) == 0
