"""What a case's due-diligence pack shows of the chase (docs/09 §7 section 7, #512): the chases
of the case's subject, with their liens, recorded reasons and CFCFRMS tickets.

A chase is "for the subject" when the case's payment is one of its sources, or, for an account
review, when the reviewed account has a lien in it: only that account's liens are then shown.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from delphi.chase.tables import cfcfrms_tickets, chase_operations, liens


def _iso(value: Any) -> str | None:
    return None if value is None else value.isoformat()


def _lien(r: Any) -> dict[str, Any]:
    return {
        "lien_id": str(r.id),
        "account_id": str(r.account_id),
        "bank": r.bank_code,
        "amount_paise": r.amount_paise,
        "taint_at_approval_paise": r.taint_at_approval_paise,
        "status": r.status,
        "recorded_reasons": r.recorded_reasons,
        "approved_by": str(r.approved_by),
        "approved_at": _iso(r.approved_at),
        "placed_at": _iso(r.placed_at),
        "released_at": _iso(r.released_at),
        "release_reason": r.release_reason,
        "ticket": None
        if r.ticket_id is None  # an account of this bank needs no ticket (docs/10 §5 step 3)
        else {
            "ticket_id": str(r.ticket_id),
            "target_bank": r.target_bank,
            "status": r.ticket_status,
            "sent_at": _iso(r.sent_at),
            "acknowledged_at": _iso(r.acknowledged_at),
        },
    }


def subject_chases(
    session: Session, *, payment_id: UUID | None, account_id: UUID | None
) -> list[dict[str, Any]]:
    """The chases for a case's subject, oldest first, each with its liens in approval order."""
    op, lien, ticket = chase_operations.c, liens.c, cfcfrms_tickets.c
    conditions = []
    if payment_id is not None:
        conditions.append(op.source_payment_ids.contains([payment_id]))
    if account_id is not None:
        conditions.append(op.id.in_(select(lien.operation_id).where(lien.account_id == account_id)))
    if not conditions:
        return []
    operations = session.execute(
        select(op.id, op.status, op.reported_at, op.reported_loss_paise)
        .where(or_(*conditions))
        .order_by(op.created_at, op.id)
    ).all()
    if not operations:
        return []
    of_operations = lien.operation_id.in_([o.id for o in operations])
    rows = session.execute(
        select(
            liens,
            ticket.id.label("ticket_id"),
            ticket.target_bank,
            ticket.status.label("ticket_status"),
            ticket.sent_at,
            ticket.acknowledged_at,
        )
        .outerjoin(cfcfrms_tickets, ticket.lien_id == lien.id)
        .where(
            of_operations
            if payment_id is not None
            else of_operations & (lien.account_id == account_id)
        )
        .order_by(lien.approved_at, lien.id)
    ).all()
    return [
        {
            "operation_id": str(o.id),
            "status": o.status,
            "reported_at": _iso(o.reported_at),
            "reported_loss_paise": o.reported_loss_paise,
            "liens": [_lien(r) for r in rows if r.operation_id == o.id],
        }
        for o in operations
    ]


def chase_subjects(
    session: Session, operation_ids: Collection[UUID]
) -> tuple[set[UUID], set[UUID]]:
    """``subject_chases`` the other way round: the payments and the accounts whose cases show
    these operations."""
    op, lien = chase_operations.c, liens.c
    sources: Iterable[list[UUID]] = session.execute(
        select(op.source_payment_ids).where(op.id.in_(operation_ids))
    ).scalars()
    accounts = session.execute(
        select(lien.account_id).where(lien.operation_id.in_(operation_ids)).distinct()
    ).scalars()
    return {p for ids in sources for p in ids}, set(accounts)
