"""The chase graph (docs/10 §7, #115): the accounts the taint reached and the payments that
carried it, from the operation's last trace.

Each trace and re-trace stores its flows (``store_flows``); ``operation_graph`` reads them back
with the reported payments, so a read never traces again and the graph matches the stored
candidates. The reported payments are the hop-0 → hop-1 edges: the victim's account is hop 0.
A reported cash-out has no payee on the graph (the money left) unless the last trace still
holds its taint there, and a reported payment is never also an onward edge, even when the
tracer carried taint through it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from delphi.chase.ledger import CASH_OUT_CHANNEL
from delphi.chase.tables import chase_candidates, chase_flows
from delphi.chase.tracer import TraceResult
from delphi.sim import api as bank

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_VICTIM_HOP = 0
_FIRST_HOP = 1


@dataclass(frozen=True, slots=True)
class GraphNode:
    account_id: UUID
    bank_code: str
    internal: bool  # at this bank (docs/10 §7: the node's border)
    hop: int  # 0: the victim's account; 1: the reported payments' payees
    taint_now_paise: int  # 0 once the taint has left (a candidate's taint, else 0)
    p_mule: float | None  # the candidate's score; None if not scored or not a candidate


@dataclass(frozen=True, slots=True)
class GraphEdge:
    payment_id: UUID
    from_account_id: UUID
    to_account_id: UUID | None  # None: cashed out, or in flight
    at: datetime
    taint_paise: int
    in_flight: bool
    reported: bool  # a reported payment, victim → first hop


@dataclass(frozen=True, slots=True)
class ChaseGraph:
    nodes: list[GraphNode]
    edges: list[GraphEdge]  # oldest first


def _at(at_us: int) -> datetime:
    return _EPOCH + timedelta(microseconds=at_us)


def store_flows(session: Session, operation_id: UUID, traced: TraceResult) -> None:
    """Replace the operation's flows with ``traced``'s, in its transaction."""
    session.execute(delete(chase_flows).where(chase_flows.c.operation_id == operation_id))
    rows = [
        {
            "operation_id": operation_id,
            "seq": n,
            "payment_id": UUID(f.payment_id),
            "from_account_id": UUID(f.from_account_id),
            "to_account_id": UUID(f.to_account_id) if f.to_account_id else None,
            "from_hop": traced.depth.get(f.from_account_id, _FIRST_HOP),
            "to_hop": traced.depth.get(f.to_account_id) if f.to_account_id else None,
            "at": _at(f.at_us),
            "taint_paise": f.taint_paise,
            "in_flight": f.in_flight,
        }
        for n, f in enumerate(traced.flows)
    ]
    if rows:
        session.execute(chase_flows.insert(), rows)


def account_banks(session: Session, accounts: list[UUID]) -> dict[UUID, str]:
    """Each account's bank code."""
    a = bank.accounts.c
    rows = session.execute(select(a.id, a.bank_code).where(a.id.in_(accounts))).tuples()
    return dict(rows.all())


def operation_graph(
    session: Session, operation_id: UUID, source_payment_ids: list[UUID]
) -> ChaseGraph:
    """The graph of the operation's last trace, nodes by hop then account, edges oldest first."""
    p = bank.payments.c
    reported = session.execute(
        select(
            p.id,
            p.payer_account_id,
            p.payee_account_id,
            p.amount_paise,
            p.channel,
            func.coalesce(p.executed_at, p.initiated_at).label("at"),
        )
        .where(p.id.in_(source_payment_ids))
        .order_by("at", p.id)
    ).all()
    f = chase_flows.c
    flows = session.execute(
        select(chase_flows).where(f.operation_id == operation_id).order_by(f.at, f.seq)
    ).all()
    hops: dict[UUID, int] = {}

    def reach(account: UUID | None, hop: int | None) -> None:
        if account is not None and hop is not None:
            hops[account] = min(hops.get(account, hop), hop)

    k = chase_candidates.c
    held: dict[UUID, tuple[int, float | None]] = {
        c.account_id: (int(c.taint_paise), c.p_mule)
        for c in session.execute(
            select(k.account_id, k.taint_paise, k.p_mule).where(k.operation_id == operation_id)
        )
    }
    # A reported cash-out's money left the accounts: no payee on the graph, unless the last
    # trace still holds its taint there (#383). A candidate a re-trace kept at zero for its
    # lien does not count: the row is history, not where the money is now.
    payee = {
        r.id: None
        if r.channel == CASH_OUT_CHANNEL and held.get(r.payee_account_id, (0, None))[0] <= 0
        else r.payee_account_id
        for r in reported
    }
    # A reported payment the tracer also carried taint through (two reported payments in a
    # chain) is drawn once, as reported, and is not an onward transfer in the feed.
    reported_ids = {r.id for r in reported}
    flows = [r for r in flows if r.payment_id not in reported_ids]
    # The victim's account is a reported payment's payer that no earlier reported payment paid
    # (``reported`` is oldest first): in a chain V→A, A→B, A keeps its traced hop, 1, and in a
    # cycle V→A, A→V, V is still the victim (#377 review).
    paid: set[UUID] = set()
    for r in reported:
        if r.payer_account_id not in paid:
            reach(r.payer_account_id, _VICTIM_HOP)
        paid.add(r.payee_account_id)
        reach(payee[r.id], _FIRST_HOP)
    # A paid payer whose payment in was a reported cash-out has no hop from it: it is still a
    # reported payer, so it is drawn, at hop 1, and its edges with it (#378 review).
    for r in reported:
        if r.payer_account_id not in hops:
            reach(r.payer_account_id, _FIRST_HOP)
    for r in flows:
        reach(r.from_account_id, r.from_hop)
        reach(r.to_account_id, r.to_hop)
    banks = account_banks(session, list(hops))
    nodes = [
        _node(account, hop, banks[account], held.get(account)) for account, hop in hops.items()
    ]
    nodes.sort(key=lambda n: (n.hop, str(n.account_id)))
    edges = [
        GraphEdge(
            r.id,
            r.payer_account_id,
            payee[r.id],
            r.at,
            r.amount_paise,
            in_flight=False,
            reported=True,
        )
        for r in reported
    ] + [
        GraphEdge(
            r.payment_id,
            r.from_account_id,
            r.to_account_id,
            r.at,
            r.taint_paise,
            r.in_flight,
            reported=False,
        )
        for r in flows
    ]
    edges.sort(key=lambda e: e.at)
    return ChaseGraph(nodes, edges)


def _node(
    account: UUID, hop: int, bank_code: str, candidate: tuple[int, float | None] | None
) -> GraphNode:
    taint, p_mule = candidate if candidate is not None else (0, None)
    return GraphNode(
        account_id=account,
        bank_code=bank_code,
        internal=bank_code == bank.HOME_BANK,
        hop=hop,
        taint_now_paise=taint,
        p_mule=p_mule,
    )
