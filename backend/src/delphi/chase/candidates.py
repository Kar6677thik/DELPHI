"""Scored freeze candidates (docs/10 §4, FR-CHS-02, FR-CHS-03, #112).

``Scored`` is the chase operation's ``CandidateSource``: for every account still holding at
least ``min_trace_inr`` of taint it loads what ``delphi.chase.scoring`` needs and stores the
scores and the ranking with the candidate.

- **Headroom:** the balance now less the account's active liens (PLACED, TICKET_SENT), from any
  operation: the most a new lien could hold (FR-CHS-05).
- **p_mule:** the mule scorer's stored score (docs/13 §6: ``MULE_SWEEP`` keeps one per
  account), read for every candidate in one statement on the operation's own connection
  (``StoredMuleScores``). An account the sweep has not scored yet takes the docs/13 §6
  fallback, logged; nothing is scored on demand inside a Chase request.
- **Dwell time:** from the account's ledger over the last 30 days, as far as Chase can see it
  (docs/10 §2: up to ``now − visibility_lag``), and at most its latest ``DWELL_MAX_ENTRIES``
  entries, so a busy account costs a bounded read. The balance before the first entry read is
  the opening balance, which leaves first.
- **Latency:** an account at the home bank is liened internally; any other needs a ticket.

Like the tracer's loader, it reads the `bank` tables `delphi.sim.api` re-exports, never
`sim_truth` (FR-CHS-01).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

import structlog
from sqlalchemy import any_, cast, func, select, true
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session

from delphi.chase.ledger import to_us, visible_until
from delphi.chase.operations import (
    PAISE_PER_INR,
    TracedCandidate,
    active_liens_paise,
    visibility_lag,
)
from delphi.chase.scoring import (
    DWELL_WINDOW_DAYS,
    Candidate,
    Move,
    dwell_minutes,
    score,
    times_to_out,
)
from delphi.chase.tracer import TraceResult
from delphi.kb.model import KnowledgeBase
from delphi.sim import api as bank

log = structlog.get_logger(__name__)

# The most ledger entries read per candidate for its dwell time: the latest ones in the window.
# A busy account's dwell is then measured over its most recent entries, not all 30 days.
DWELL_MAX_ENTRIES = 1_000


def _uuids(accounts: Sequence[UUID]) -> Any:
    """The accounts as one `uuid[]` parameter: one bind however many candidates there are."""
    return cast(list(accounts), ARRAY(PG_UUID(as_uuid=True)))


class MuleScorePort(Protocol):
    """The stored p_mule of each candidate that has one, as of ``as_of`` (docs/13 §6), read on
    the caller's session: a Chase request never takes a second connection for its scores. An
    account left out has not been scored yet."""

    def p_mules(
        self, session: Session, accounts: Sequence[UUID], as_of: datetime
    ) -> dict[UUID, float]: ...


@dataclass(frozen=True, slots=True)
class StoredMuleScores:
    """The scores ``MULE_SWEEP`` stored in ``bank.account_scores``, in one statement. A score
    computed at or after ``as_of`` is not used: it was not known yet."""

    def p_mules(
        self, session: Session, accounts: Sequence[UUID], as_of: datetime
    ) -> dict[UUID, float]:
        s = bank.account_scores.c
        return {
            r.account_id: float(r.p_mule)
            for r in session.execute(
                select(s.account_id, s.p_mule).where(
                    s.account_id == any_(_uuids(accounts)), s.computed_at < as_of
                )
            )
        }


@dataclass(frozen=True, slots=True)
class _Ledger:
    """One account's visible moves in the dwell window, and its balance before them."""

    opening_paise: int
    moves: list[Move]


def _ledgers(
    session: Session,
    accounts: Sequence[UUID],
    *,
    since: datetime,
    until: datetime,
    limit: int = DWELL_MAX_ENTRIES,
) -> dict[UUID, _Ledger]:
    """Each account's latest ``limit`` entries in ``[since, until)``, oldest first: one
    statement, at most ``limit`` rows per account (index ``(account_id, at)``). PostgreSQL
    plans the lateral read as one index scan per account; from about 200 candidates on it may
    switch to a bitmap scan over the window, which still returns at most ``limit`` each."""
    e = bank.ledger_entries
    followed = func.unnest(_uuids(accounts)).table_valued("id", name="candidate").render_derived()
    latest = (
        select(e.c.id, e.c.at, e.c.delta_paise, e.c.balance_after_paise)
        .where(e.c.account_id == followed.c.id, e.c.at >= since, e.c.at < until)
        .order_by(e.c.at.desc(), e.c.id.desc())
        .limit(limit)
        .lateral("latest")
    )
    rows = session.execute(
        select(
            followed.c.id.label("account_id"),
            latest.c.at,
            latest.c.delta_paise,
            latest.c.balance_after_paise,
        )
        .select_from(followed.join(latest, true()))
        .order_by(followed.c.id, latest.c.at, latest.c.id)
    )
    opening: dict[UUID, int] = {}
    moves: dict[UUID, list[Move]] = defaultdict(list)
    for r in rows:
        opening.setdefault(r.account_id, r.balance_after_paise - r.delta_paise)
        moves[r.account_id].append(Move(to_us(r.at), r.delta_paise))
    return {a: _Ledger(opening[a], moves[a]) for a in opening}


@dataclass(frozen=True, slots=True)
class Scored:
    """The scored ``CandidateSource`` (docs/10 §4). Time runs REAL unless ``demo_time``."""

    mule: MuleScorePort
    # docs/13 §6 `mule_score_fallback`: what an account the sweep has not scored yet is scored
    # with. Its candidate stores no p_mule, so the screen and the lien say "not scored".
    p_mule_fallback: float
    demo_time: bool = False

    def candidates(
        self, session: Session, kb: KnowledgeBase, traced: TraceResult, now: datetime
    ) -> list[TracedCandidate]:
        chase = kb.config.chase
        floor = round(chase.min_trace_inr * PAISE_PER_INR)
        held = {UUID(a): t for a, t in traced.taint_now.items() if t >= floor}
        if not held:
            return []
        accounts = sorted(held, key=str)
        a = bank.accounts.c
        known = {
            r.id: r
            for r in session.execute(
                select(a.id, a.balance_paise, a.bank_code).where(a.id == any_(_uuids(accounts)))
            )
        }
        liened = active_liens_paise(session, accounts)
        until = visible_until(now, visibility_lag(session, kb))
        since = until - timedelta(days=DWELL_WINDOW_DAYS)
        until_us, since_us = to_us(until), to_us(since)
        ledgers = _ledgers(session, accounts, since=since, until=until)
        scores = self.mule.p_mules(session, accounts, now)
        unscored = {a for a in accounts if a not in scores}
        if unscored:
            log.warning(
                "chase.p_mule_fallback", accounts=len(unscored), fallback=self.p_mule_fallback
            )
        scale = kb.config.time.demo_time_scale if self.demo_time else 1.0
        balances: dict[UUID, int] = {}
        inputs: list[Candidate] = []
        for account in accounts:
            row = known.get(account)
            balances[account] = int(row.balance_paise) if row is not None else 0
            p_mule = scores.get(account, self.p_mule_fallback)
            ledger = ledgers.get(account, _Ledger(0, []))
            times = times_to_out(
                ledger.opening_paise, ledger.moves, since_us=since_us, now_us=until_us
            )
            inputs.append(
                Candidate(
                    account_id=str(account),
                    taint_paise=held[account],
                    balance_paise=balances[account] - liened.get(account, 0),  # the headroom
                    p_mule=p_mule,
                    internal=row is not None and row.bank_code == bank.HOME_BANK,
                    dwell_minutes=dwell_minutes(times, p_mule, chase, scale),
                )
            )
        return [
            TracedCandidate(
                account_id=UUID(s.account_id),
                hop=traced.depth[s.account_id],
                taint_paise=held[UUID(s.account_id)],
                balance_paise=balances[UUID(s.account_id)],
                p_present=s.p_present,
                p_mule=None if UUID(s.account_id) in unscored else s.p_mule,
                erv_paise=s.erv_paise,
                wrongful_cost_paise=s.wrongful_paise,
                net_paise=s.net_paise,
                rank=s.rank,
                recommended=s.recommended,
            )
            for s in score(inputs, chase, scale)
        ]
