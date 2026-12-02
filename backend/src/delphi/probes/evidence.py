"""Deterministic outcome rules for the Navigator evidence sources (docs/09 §4, FR-NAV-05).

Each rule maps one evidence source's facts (what its adapter counted over the bank, #102) to one
of the source's outcome keys in ``kb/sources/evidence``. Thresholds come from ``kb/engine.yaml``
(``classifiers:``); the look-back windows are the rules' own (docs/09 §4) and are named here.
Windows are relative to the case's ``as_of`` time, which the adapters apply.

Rules are pure: no I/O, no clock and no randomness. ``CUSTOMER_OUTREACH_CALL`` has no rule: its
outcome is the investigator's recorded result, or a response-model sample in simulation.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from itertools import pairwise
from typing import Any

from delphi.kb.model import ClassifierThresholds
from delphi.probes.classifiers import Classifier

# docs/09 §4: the look-back of each rule, from the case's as_of.
DEVICE_SHARING_WINDOW = timedelta(days=30)
FAN_IN_WINDOW = timedelta(hours=48)
DWELL_WINDOW = timedelta(days=7)
GEO_VELOCITY_WINDOW = timedelta(hours=24)
DWELL_OUT_SHARE = 0.8  # "until 80% of that credit's amount has left the account"
DEVICE_SHARING_MANY = 3  # "n ≥ 3 → SHARED_3_PLUS; 1–2 → SHARED_1_2"
_PAISE_PER_INR = 100
_MINUTES_PER_HOUR = 60

# ---------------------------------------------------------------- observations


@dataclass(frozen=True, slots=True)
class DeviceSharingObs:
    """Other accounts whose owners logged in from a device the subject's owner used (30 days)."""

    other_accounts: int


@dataclass(frozen=True, slots=True)
class FanInObs:
    """Distinct payers into the subject account in the last 48 h with no prior relation to it."""

    unrelated_payers: int


@dataclass(frozen=True, slots=True)
class DwellObs:
    """The credits of the last 7 days (FIFO): for each one that is already 80% gone, the minutes
    that took (``measured_minutes``); and how many are not yet 80% gone by ``as_of``
    (``still_dwelling``). A still-dwelling credit's dwell is unknown but at least its age, so the
    rule counts it as longer than any measured one, never as a measured value."""

    measured_minutes: Sequence[float]
    still_dwelling: int = 0

    @property
    def credits(self) -> int:
        return len(self.measured_minutes) + self.still_dwelling


@dataclass(frozen=True, slots=True)
class AccountProfileObs:
    age_days: float
    kyc_level: str  # bank.accounts.kyc_level: "FULL" or "MINIMAL" (docs/17)


@dataclass(frozen=True, slots=True)
class ComplaintsObs:
    """Complaints naming the subject account, known as of now."""

    count: int


@dataclass(frozen=True, slots=True)
class CrmObs:
    """The payer's CRM events in the KB's look-back (``crm_lookback_days``)."""

    event_types: Sequence[str]


@dataclass(frozen=True, slots=True)
class GeoVelocityObs:
    """The fastest travel implied between two of the payer's logins in the last 24 h (km/h,
    ``None`` with fewer than two), and whether the last login's city was never seen before."""

    max_speed_kmh: float | None
    last_city_new: bool


@dataclass(frozen=True, slots=True)
class PayeeRelationshipObs:
    """Earlier executed payments from the payer to the payee, in paise."""

    prior_amounts_paise: Sequence[int]


# ---------------------------------------------------------------- rules (docs/09 §4 order)


def device_sharing(obs: DeviceSharingObs, t: ClassifierThresholds) -> str:
    if obs.other_accounts >= DEVICE_SHARING_MANY:
        return "SHARED_3_PLUS"
    if obs.other_accounts >= 1:
        return "SHARED_1_2"
    return "NOT_SHARED"


def inbound_fan_in(obs: FanInObs, t: ClassifierThresholds) -> str:
    if obs.unrelated_payers >= t.fan_in_high:
        return "HIGH"
    if obs.unrelated_payers >= t.fan_in_moderate:
        return "MODERATE"
    return "LOW"


def _median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _dwell_median(obs: DwellObs) -> float | None:
    """The median over every credit, a still-dwelling one counting as +∞; ``None`` with none."""
    if obs.credits == 0:
        return None
    return _median([*obs.measured_minutes, *([math.inf] * obs.still_dwelling)])


def median_dwell(obs: DwellObs) -> float | None:
    """The median dwell in minutes for the narrative (docs/15 §7 ``median_dwell_minutes``):
    ``None`` with no credits, or when the median falls on a credit still dwelling (its dwell is
    not known yet)."""
    median = _dwell_median(obs)
    return None if median is None or math.isinf(median) else median


def pass_through_dwell(obs: DwellObs, t: ClassifierThresholds) -> str:
    median = _dwell_median(obs)
    if median is None:
        return "OVER_24_H"  # docs/09 §4: "also OVER_24_H if there are no credits"
    if median < t.dwell_fast_min:
        return "UNDER_30_MIN"
    if median <= t.dwell_slow_h * _MINUTES_PER_HOUR:
        return "BETWEEN_30_MIN_24_H"
    return "OVER_24_H"  # also when the median is a credit still dwelling (+∞)


def account_profile(obs: AccountProfileObs, t: ClassifierThresholds) -> str:
    if obs.age_days < t.new_account_days:
        return "NEW_MINIMAL_KYC" if obs.kyc_level == "MINIMAL" else "NEW_FULL_KYC"
    return "ESTABLISHED"


def linked_complaints(obs: ComplaintsObs, t: ClassifierThresholds) -> str:
    return "ONE_OR_MORE" if obs.count >= 1 else "NONE"


CRM_REPORTS = frozenset({"SIM_SWAP_REPORTED", "DEVICE_LOST_REPORTED"})


def crm_contact_history(obs: CrmObs, t: ClassifierThresholds) -> str:
    if CRM_REPORTS.intersection(obs.event_types):
        return "SIM_SWAP_OR_DEVICE_LOSS_REPORTED"
    return "NONE"


def login_geo_velocity(obs: GeoVelocityObs, t: ClassifierThresholds) -> str:
    if obs.max_speed_kmh is not None and obs.max_speed_kmh > t.impossible_travel_kmh:
        return "IMPOSSIBLE_TRAVEL"
    if obs.last_city_new:
        return "NEW_LOCATION"
    return "USUAL"


def payee_relationship(obs: PayeeRelationshipObs, t: ClassifierThresholds) -> str:
    if not obs.prior_amounts_paise:
        return "NO_PRIOR_RELATION"
    small = t.small_payment_inr * _PAISE_PER_INR
    if all(a < small for a in obs.prior_amounts_paise):
        return "PRIOR_SMALL_PAYMENTS"
    return "ESTABLISHED_PAYEE"


# ---------------------------------------------------------------- registry

EVIDENCE_CLASSIFIERS: Mapping[str, Classifier] = {
    "BENEFICIARY_DEVICE_SHARING": Classifier(
        device_sharing, frozenset({"SHARED_3_PLUS", "SHARED_1_2", "NOT_SHARED"})
    ),
    "INBOUND_FAN_IN": Classifier(inbound_fan_in, frozenset({"HIGH", "MODERATE", "LOW"})),
    "PASS_THROUGH_DWELL": Classifier(
        pass_through_dwell, frozenset({"UNDER_30_MIN", "BETWEEN_30_MIN_24_H", "OVER_24_H"})
    ),
    "ACCOUNT_PROFILE": Classifier(
        account_profile, frozenset({"NEW_MINIMAL_KYC", "NEW_FULL_KYC", "ESTABLISHED"})
    ),
    "LINKED_COMPLAINTS": Classifier(linked_complaints, frozenset({"ONE_OR_MORE", "NONE"})),
    "CRM_CONTACT_HISTORY": Classifier(
        crm_contact_history, frozenset({"SIM_SWAP_OR_DEVICE_LOSS_REPORTED", "NONE"})
    ),
    "LOGIN_GEO_VELOCITY": Classifier(
        login_geo_velocity, frozenset({"IMPOSSIBLE_TRAVEL", "NEW_LOCATION", "USUAL"})
    ),
    "PAYEE_RELATIONSHIP": Classifier(
        payee_relationship,
        frozenset({"NO_PRIOR_RELATION", "PRIOR_SMALL_PAYMENTS", "ESTABLISHED_PAYEE"}),
    ),
}

# The investigator records it (or the simulation samples it): no rule, but a known source.
RECORDED_EVIDENCE: Mapping[str, frozenset[str]] = {
    "CUSTOMER_OUTREACH_CALL": frozenset(
        {"CONFIRMS_COERCION", "CONFIRMS_GENUINE_PURPOSE", "DENIES_INITIATING", "UNREACHABLE"}
    ),
}


# ---------------------------------------------------------------------- shared computations
# The live adapters (`delphi.navigator`) and the evaluation's evidence oracle
# (`delphi.evaluation.evidence`) read the same facts from different stores; these are the
# computations both apply to them, so the two cannot drift apart (#124 review).

EARTH_RADIUS_KM = 6371.0088
_SECONDS_PER_HOUR = 3600
_SECONDS_PER_MINUTE = 60


def great_circle_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """The haversine distance between two points."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def fastest_travel_kmh(logins: Sequence[Any]) -> float | None:
    """The fastest implied travel between consecutive logins (each with ``lat``, ``lon`` and
    ``at``, oldest first), taking at least one second between any two; None for fewer than
    two."""
    speed: float | None = None
    for a, b in pairwise(logins):
        hours = max((b.at - a.at).total_seconds(), 1.0) / _SECONDS_PER_HOUR
        implied = great_circle_km(a.lat, a.lon, b.lat, b.lon) / hours
        speed = implied if speed is None else max(speed, implied)
    return speed


def fifo_dwell(entries: Sequence[Any]) -> DwellObs:
    """docs/09 §4 dwell from an account's ledger entries in the window (each with
    ``delta_paise``, ``balance_after_paise`` and ``at``), oldest first: for each credit, the
    minutes until ``DWELL_OUT_SHARE`` of it had left, first in first out, with the balance
    before the first entry ahead of it in the queue. A credit not that far gone is still
    dwelling. Entries at the same instant are taken in the order given."""
    if not entries:
        return DwellObs(())
    first = entries[0]
    queue: list[list[Any]] = []  # [remaining, amount, credited_at, index or None]
    opening = first.balance_after_paise - first.delta_paise
    if opening > 0:
        queue.append([opening, opening, None, None])
    minutes: list[float | None] = []
    for e in entries:
        if e.delta_paise > 0:
            queue.append([e.delta_paise, e.delta_paise, e.at, len(minutes)])
            minutes.append(None)
            continue
        out = -e.delta_paise
        while out > 0 and queue:
            head = queue[0]
            take = min(out, head[0])
            head[0] -= take
            out -= take
            index = head[3]
            gone = head[1] - head[0] >= DWELL_OUT_SHARE * head[1]
            if index is not None and minutes[index] is None and gone:
                minutes[index] = (e.at - head[2]).total_seconds() / _SECONDS_PER_MINUTE
            if head[0] == 0:
                queue.pop(0)
    measured = tuple(m for m in minutes if m is not None)
    return DwellObs(measured, still_dwelling=len(minutes) - len(measured))
