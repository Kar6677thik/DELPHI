"""Money moving down a mule ring (docs/14 §4, #17).

A credit that reaches a mule starts a *flow* there. After a log-normal dwell (median 12 min
at layer 1, 25 min deeper, σ 0.8), the mule forwards it as one onward transfer: 1–3 payments
to one account of the next layer. Once every payment of the transfer is resolved, what arrived
starts the next flow. At the final layer the credit is cashed out (channel ``CASH_OUT``, to the
bank's cash-out account) with probability 0.4, else it stays. Each flow draws from
``keyed_rng(seed, "flow", n)``, numbered in the order flows start, which the history's
chronological pass fixes (a demo story's flows draw from their own streams, ``stream``).

The history makes the payments: a home-bank mule's is an app session (MULE_FORWARDING,
decided by B1); an external mule's, and every cash-out, is not.
"""

from __future__ import annotations

import heapq
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from uuid import UUID

import numpy as np

from delphi.sim.draws import choice
from delphi.sim.generator_config import GeneratorConfig
from delphi.sim.ids import IdStream
from delphi.sim.mules import MuleNetwork
from delphi.sim.population import ACTIVE, FULL_KYC, HOME_BANK, Account
from delphi.sim.rng import keyed_rng

CASH_OUT = "CASH_OUT"
_PAISE_PER_INR = 100
_SECONDS_PER_MINUTE = 60


@dataclass(frozen=True, slots=True)
class Hop:
    """One payment of an onward transfer or a cash-out."""

    flow: int
    payer: UUID
    payee: UUID
    amount_paise: int
    at: datetime
    channel: str
    session: bool  # a home-bank mule's app session


@dataclass(slots=True)
class _Flow:
    to: UUID
    pending: int
    received: int = 0


def _split(rng: np.random.Generator, amount_paise: int, parts: int) -> list[int]:
    """``parts`` whole-rupee amounts that add up to ``amount_paise`` (the last takes the rest)."""
    rupees = amount_paise // _PAISE_PER_INR
    parts = max(1, min(parts, rupees))
    cuts = sorted(int(rng.integers(1, rupees)) for _ in range(parts - 1)) if parts > 1 else []
    edges = [0, *cuts, rupees]
    shares = [(b - a) * _PAISE_PER_INR for a, b in pairwise(edges)]
    shares[-1] += amount_paise - rupees * _PAISE_PER_INR
    return [s for s in shares if s > 0]


class Forwarder:
    def __init__(
        self,
        config: GeneratorConfig,
        rings: Iterable[Sequence[Sequence[UUID]]],
        bank_of: Mapping[UUID, str],
        *,
        seed: int,
        start: datetime,
        stream: tuple[str, ...] = ("flow",),
    ):
        """``rings``: each ring's account ids by layer, layer 1 first; ``bank_of``: their banks.
        Flow ``n`` draws from ``keyed_rng(seed, *stream, n)``."""
        self.cfg = config.forwarding
        self.seed = seed
        self.stream = stream
        # One shared tuple of layers per ring, not one per account (#394 review).
        frozen = [tuple(map(tuple, layers)) for layers in rings]
        self.layer_of = {
            account: (ring, layer)
            for ring in frozen
            for layer, accounts in enumerate(ring)
            for account in accounts
        }
        self.bank_of = dict(bank_of)
        ids = IdStream(seed, "cash_out_account")
        self.cash_accounts = {
            bank: Account(
                id=ids.next(),
                customer_id=None,
                bank_code=bank,
                is_merchant=False,
                merchant_category=None,
                opened_at=start - timedelta(days=self.cfg.cash_account_age_days),
                kyc_level=FULL_KYC,
                status=ACTIVE,
                balance_paise=0,
                phone_number=None,
                vpa=None,
            )
            for bank in (HOME_BANK, *config.population.external_banks)
        }
        self.flows: list[_Flow | None] = []

    @classmethod
    def of_network(
        cls, config: GeneratorConfig, network: MuleNetwork, *, seed: int, start: datetime
    ) -> Forwarder:
        """The history's forwarder, over every ring of the network."""
        return cls(
            config,
            (ring.layers for ring in network.rings),
            {a.id: a.bank_code for a in network.accounts},
            seed=seed,
            start=start,
        )

    def is_mule(self, account: UUID) -> bool:
        return account in self.layer_of

    def arrive(self, account: UUID, amount_paise: int, at: datetime) -> list[Hop]:
        """A credit reaches a mule: the payments that will move it on."""
        flow = len(self.flows)
        rng = keyed_rng(self.seed, *self.stream, str(flow))
        layers, layer = self.layer_of[account]
        dwell = self.cfg.first_layer_dwell_minutes if layer == 0 else self.cfg.deeper_dwell_minutes
        # Whole seconds: an exp-derived fraction could differ in its last bit across platforms.
        minutes = dwell.median * math.exp(dwell.sigma * rng.standard_normal())
        at += timedelta(seconds=int(minutes * _SECONDS_PER_MINUTE))
        if layer == len(layers) - 1:
            if rng.random() >= self.cfg.cash_out_share:
                self.flows.append(None)  # the money stays
                return []
            sink = self.cash_accounts[self.bank_of[account]].id
            self.flows.append(_Flow(sink, 1))
            return [Hop(flow, account, sink, amount_paise, at, CASH_OUT, session=False)]
        following = layers[layer + 1]
        target = following[int(rng.integers(len(following)))]
        parts = int(rng.integers(int(self.cfg.splits.min), int(self.cfg.splits.max) + 1))
        session = self.bank_of[account] == HOME_BANK
        hops = []
        for amount in _split(rng, amount_paise, parts):
            channel = choice(rng, self.cfg.channel)
            hops.append(Hop(flow, account, target, amount, at, channel, session))
            gap = self.cfg.split_gap_minutes
            gap_minutes = gap.min + (gap.max - gap.min) * rng.random()
            at += timedelta(seconds=int(gap_minutes * _SECONDS_PER_MINUTE))
        self.flows.append(_Flow(target, len(hops)))
        return hops

    def resolve(self, flow: int, executed_paise: int, at: datetime) -> list[Hop]:
        """A payment of the flow is done (``executed_paise`` = 0 if held, declined or never
        made). After the last one, what arrived moves on from the next mule."""
        state = self.flows[flow]
        if state is None:
            return []
        state.pending -= 1
        state.received += executed_paise
        if state.pending or not state.received or not self.is_mule(state.to):
            return []
        return self.arrive(state.to, state.received, at)


def plan_flows(forwarder: Forwarder, credits: Iterable[tuple[UUID, int, datetime]]) -> list[Hop]:
    """Every payment that moves ``credits`` (account, amount, when) down their rings, each
    payment taken as made in full, in due order. A demo story schedules them all at once
    (docs/14 §10): what a lien holds back at run time is the live tick's (docs/14 §8).

    ``forwarder`` must be fresh: flow ``n`` draws from the ``n``-th stream, so a forwarder
    that has already planned (or failed part-way) would give a retry another schedule."""
    if forwarder.flows:
        raise ValueError("plan_flows needs a fresh Forwarder: this one has already planned")
    queue: list[tuple[datetime, int, Hop]] = []
    order = 0

    def push(hops: list[Hop]) -> None:
        nonlocal order
        for hop in hops:
            heapq.heappush(queue, (hop.at, order, hop))
            order += 1

    for account, amount, at in credits:
        push(forwarder.arrive(account, amount, at))
    planned: list[Hop] = []
    while queue:
        _, _, hop = heapq.heappop(queue)
        planned.append(hop)
        push(forwarder.resolve(hop.flow, hop.amount_paise, hop.at))
    return planned
