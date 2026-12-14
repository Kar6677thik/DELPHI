"""The payment features (docs/13 §2–3, FR-SNS-01): one function over a history snapshot.

``build_payment_features(payment, history, config)`` is the only place a payment feature is
defined. The online path (``delphi.sensing.history``) loads the snapshot from PostgreSQL; the
offline path (``delphi.sensing.offline``) builds the same snapshots from dataframes. So training
and serving cannot drift apart (FR-SNS-02, the parity test). ``build_payment_feature_rows``
computes the same features, bit for bit, for many payments at once (training, #302): it only
batches the windows' searches and sums, and shares the rest with the one-payment function.

**Leakage guard.** ``as_of`` is the payment's initiation time, and only events strictly before
it count: every window below is cut with ``searchsorted(..., as_of, "left")``, and a payee or
device first seen at or after ``as_of`` counts as not there yet. A snapshot may therefore hold
later events (the offline one holds the customer's whole history) without changing a feature.

Times are integer microseconds since the Unix epoch (UTC), amounts integer paise.

Where docs/13 §3 is silent (the gap fills, also listed there):
- windows count the customer's earlier payments from any of their accounts, whatever their
  status, and never the payment being scored;
- with no earlier payment, ``amount_z_30d`` and ``hour_deviation`` are 0 and
  ``amount_ratio_max_lifetime`` is 1;
- ``hour_deviation`` is the circular distance from the circular median local hour of the
  earlier payments: the hours are cut at the largest empty arc of the clock, so a customer who
  pays around midnight has a median near midnight, not near noon;
- ``device_age_days`` counts only the customer's own devices (``bank.devices.customer_id``). A
  device recorded under another customer has never been this customer's, so it is new to them
  (age 0): the account-takeover case DEVICE_POSTURE is there to catch;
- ``sum_24h_ratio_30d`` divides by the 30-day daily mean, floored like the z-score's std;
- ``login_new_city`` is 0 when the last login is the customer's first (TD-8);
- ``limit_change_24h`` stays 0: the bank records no limit changes yet.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from numpy.typing import NDArray

from delphi.sensing.config import AccountFeatureConfig, FeatureConfig

IntArray = NDArray[np.int64]

_US_PER_SECOND = 1_000_000
_US_PER_MINUTE = 60 * _US_PER_SECOND
_US_PER_HOUR = 60 * _US_PER_MINUTE
_US_PER_DAY = 24 * _US_PER_HOUR
_HOURS_PER_DAY = 24
_PAISE_PER_INR = 100
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_TEN_MINUTES_US = 10 * _US_PER_MINUTE
_NEW_PAYEES_DAYS = 7  # docs/13 §3 `new_payees_7d`

# Inputs to a passive-probe classifier: observations, so never inputs to the prior model
# (docs/13 §3, the double-count guard). They are still computed for the Scout and the DD pack.
PROBE_INPUT_FEATURES = frozenset(
    {"is_new_device", "device_age_days", "remote_access_active", "payee_p_mule"}
)


def to_us(at: datetime) -> int:
    """A timezone-aware time as integer microseconds since the epoch (exact)."""
    if at.tzinfo is None:
        raise ValueError("times must be timezone-aware")
    return (at - _EPOCH) // timedelta(microseconds=1)


def payment_feature_names(config: FeatureConfig) -> tuple[str, ...]:
    """Every payment feature, in a fixed order (the model's columns follow it)."""
    return (
        "amount_log10",
        "amount_z_30d",
        "amount_ratio_max_lifetime",
        "hour_sin",
        "hour_cos",
        "hour_deviation",
        "is_new_payee",
        "payee_age_days",
        "payee_account_age_days",
        "payee_p_mule",
        "device_age_days",
        "is_new_device",
        "count_10m",
        "count_24h",
        "sum_24h_ratio_30d",
        "distinct_payees_24h",
        "new_payees_7d",
        "limit_change_24h",
        "login_new_city",
        "age_years",
        "is_vulnerable",
        *(f"channel_{c}" for c in config.channels),
        "session_duration_s",
        "remote_access_active",
    )


def prior_feature_names(config: FeatureConfig) -> tuple[str, ...]:
    """The prior model's inputs: every payment feature but the probe inputs."""
    return tuple(f for f in payment_feature_names(config) if f not in PROBE_INPUT_FEATURES)


@dataclass(frozen=True, slots=True)
class PaymentView:
    """The payment being scored, with what the bank knows about its payee and session."""

    id: str
    payer_account_id: str
    payee_account_id: str
    amount_paise: int
    channel: str
    initiated_at_us: int
    device_id: str | None
    payee_account_opened_at_us: int
    payee_p_mule: float
    session_duration_s: float | None  # from session telemetry; None without a session
    remote_access_active: bool | None
    # A demo story's scripted local hour (docs/14 §10, #291): the hour features use it.
    local_hour: float | None = None


def _empty() -> IntArray:
    return np.zeros(0, dtype=np.int64)


@dataclass(frozen=True, slots=True)
class CustomerHistory:
    """What the bank knew about the paying customer. Each event array is sorted by time; later
    events may be present (they are ignored, see the leakage guard)."""

    customer_id: str
    age_years: int
    is_vulnerable: bool
    # The customer's payments, as payer, from any of their accounts.
    payment_at_us: IntArray = field(default_factory=_empty)
    payment_amount_paise: IntArray = field(default_factory=_empty)
    payment_payee: tuple[str, ...] = ()
    # Saved payees: payee account → when it was saved.
    payee_added_at_us: Mapping[str, int] = field(default_factory=dict)
    # The customer's devices: device → first seen.
    device_first_seen_us: Mapping[str, int] = field(default_factory=dict)
    login_at_us: IntArray = field(default_factory=_empty)
    login_city: tuple[str, ...] = ()
    limit_increase_at_us: IntArray = field(default_factory=_empty)
    # Derived: each payee's first index in ``payment_payee`` ("paid before?" in O(1)).
    first_payment_index: Mapping[str, int] = field(init=False, repr=False, compare=False)
    # Derived once per history, not once per payment (#302): the amounts in rupees, the saved
    # payees' times in order, and the payments' local hours for each UTC offset asked for.
    payment_amount_inr: NDArray[np.float64] = field(init=False, repr=False, compare=False)
    payee_added_sorted_us: IntArray = field(init=False, repr=False, compare=False)
    _local_hours_by_offset: dict[int, list[float]] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        first: dict[str, int] = {}
        for i, payee in enumerate(self.payment_payee):
            first.setdefault(payee, i)
        object.__setattr__(self, "first_payment_index", first)
        object.__setattr__(self, "payment_amount_inr", self.payment_amount_paise / _PAISE_PER_INR)
        added = np.sort(np.fromiter(self.payee_added_at_us.values(), dtype=np.int64))
        object.__setattr__(self, "payee_added_sorted_us", added)
        object.__setattr__(self, "_local_hours_by_offset", {})

    def payment_local_hours(self, offset_minutes: int) -> list[float]:
        """Every payment's local clock hour, in payment order (computed once per offset)."""
        hours = self._local_hours_by_offset.get(offset_minutes)
        if hours is None:
            hours = _local_hours(self.payment_at_us, offset_minutes).tolist()
            self._local_hours_by_offset[offset_minutes] = hours
        return hours


def _days(us: int) -> float:
    return us / _US_PER_DAY


def _local_hours(at_us: IntArray | int, offset_minutes: int) -> NDArray[np.float64]:
    local = np.asarray(at_us, dtype=np.int64) + offset_minutes * _US_PER_MINUTE
    return (local % _US_PER_DAY).astype(np.float64) / _US_PER_HOUR


def circular_median(hours: NDArray[np.float64]) -> float:
    """The median of clock hours, cut at the largest empty arc of the 24-hour clock.

    The hours are rotated so the cut is at 0, the ordinary median is taken, and the result is
    rotated back. [23.5, 23.7, 0.5, 0.6] gives about 0.1, not the linear median's 12.
    """
    return _circular_median_of_sorted(
        sorted(float(h) % _HOURS_PER_DAY for h in np.asarray(hours, dtype=np.float64))
    )


def _circular_median_of_sorted(ordered: list[float]) -> float:
    """``circular_median`` of hours already in [0, 24) and sorted.

    In plain Python: it runs once per payment on a few dozen hours, where NumPy's per-call
    overhead was most of its cost (#302). The rotated hours need no second sort: the hours from
    the cut on come first, shifted down by ``cut``, then those below it, shifted up by 24 - cut.
    Both shifts keep the order, and every value is the same float ``(h - cut) % 24`` gives.
    """
    n = len(ordered)
    gaps = [ordered[i + 1] - ordered[i] for i in range(n - 1)]
    gaps.append(ordered[0] + _HOURS_PER_DAY - ordered[-1])  # the last one wraps around
    widest = max(range(n), key=gaps.__getitem__)  # the first of equal gaps, as argmax
    cut = ordered[(widest + 1) % n]
    split = bisect_left(ordered, cut)
    rotated = [(h - cut) % _HOURS_PER_DAY for h in ordered[split:]]
    rotated += [(h - cut) % _HOURS_PER_DAY for h in ordered[:split]]
    middle = n // 2
    median = rotated[middle] if n % 2 else (rotated[middle - 1] + rotated[middle]) / 2
    return (median + cut) % _HOURS_PER_DAY


def _since(at_us: IntArray, start_us: int, end: int) -> slice:
    """The indices of events with ``start_us <= at < end`` (``end`` = the earlier-events cut)."""
    return slice(int(at_us.searchsorted(start_us, "left")), end)


@dataclass(frozen=True, slots=True)
class _Windows:
    """What a payment's features read from the customer's earlier events: the windows' counts
    and sums. ``build_payment_features`` computes it for one payment, and
    ``build_payment_feature_rows`` for many at once; ``_features`` turns it into the features."""

    n: int  # earlier payments
    count_10m: int
    count_24h: int
    mean_30d: float | None  # None with no payment in the 30-day window
    std_30d: float
    sum_30d: float
    sum_24h: float
    lifetime_max: float
    median_hour: float | None  # the earlier payments' circular median hour; None without any
    distinct_payees_24h: int
    new_payees_7d: int
    limit_change_24h: bool
    login_new_city: bool


def build_payment_features(
    payment: PaymentView, history: CustomerHistory, config: FeatureConfig
) -> dict[str, float]:
    """docs/13 §3, for one payment, as of its initiation time."""
    as_of = payment.initiated_at_us
    baseline_us = config.baseline_days * _US_PER_DAY

    # The customer's earlier payments (strictly before as_of).
    n = int(history.payment_at_us.searchsorted(as_of, "left"))
    at, amounts_inr = history.payment_at_us[:n], history.payment_amount_inr[:n]
    in_30d = amounts_inr[_since(at, as_of - baseline_us, n)]
    day = _since(at, as_of - _US_PER_DAY, n)
    in_24h = amounts_inr[day]

    week_ago = as_of - _NEW_PAYEES_DAYS * _US_PER_DAY
    added_sorted = history.payee_added_sorted_us

    # Logins: is the last one, before this payment, from a city never seen before?
    logins = int(history.login_at_us.searchsorted(as_of, "left"))
    cities = history.login_city[:logins]

    limits = history.limit_increase_at_us
    windows = _Windows(
        n=n,
        count_10m=n - int(at.searchsorted(as_of - _TEN_MINUTES_US, "left")),
        count_24h=in_24h.size,
        mean_30d=float(in_30d.mean()) if in_30d.size else None,
        std_30d=float(in_30d.std()) if in_30d.size else 0.0,
        sum_30d=float(in_30d.sum()),
        sum_24h=float(in_24h.sum()),
        lifetime_max=float(amounts_inr.max()) if n else 0.0,
        median_hour=(
            _circular_median_of_sorted(
                sorted(history.payment_local_hours(config.local_utc_offset_minutes)[:n])
            )
            if n
            else None
        ),
        distinct_payees_24h=len(set(history.payment_payee[day])),
        new_payees_7d=_count(added_sorted, as_of) - _count(added_sorted, week_ago),
        limit_change_24h=_count(limits, as_of) > _count(limits, as_of - _US_PER_DAY),
        login_new_city=logins > 1 and cities[-1] not in cities[:-1],
    )
    return _features(payment, history, config, windows)


def _features(
    payment: PaymentView, history: CustomerHistory, config: FeatureConfig, windows: _Windows
) -> dict[str, float]:
    """The features of one payment, from its windows (the part both builders share)."""
    as_of = payment.initiated_at_us
    amount_inr = payment.amount_paise / _PAISE_PER_INR
    floor = config.amount_floor_inr
    baseline_us = config.baseline_days * _US_PER_DAY
    n = windows.n

    if windows.mean_30d is not None:
        amount_z_30d = (amount_inr - windows.mean_30d) / max(windows.std_30d, floor)
    else:
        amount_z_30d = 0.0
    daily_mean_30d = windows.sum_30d / config.baseline_days

    hour = (
        payment.local_hour
        if payment.local_hour is not None
        else float(_local_hours(as_of, config.local_utc_offset_minutes))
    )
    if windows.median_hour is not None:
        gap = abs(hour - windows.median_hour) % _HOURS_PER_DAY
        hour_deviation = min(gap, _HOURS_PER_DAY - gap)
    else:
        hour_deviation = 0.0

    # The payee: saved when, and paid before?
    payee = payment.payee_account_id
    added = history.payee_added_at_us.get(payee)
    saved = added is not None and added < as_of
    ever_paid = history.first_payment_index.get(payee, n) < n
    if not saved:
        is_new_payee = True
        payee_age_us = 0
    else:
        assert added is not None
        payee_age_us = as_of - added
        is_new_payee = payee_age_us < config.new_payee_hours * _US_PER_HOUR or (
            not ever_paid and payee_age_us < baseline_us
        )

    # The device the session runs on: only the customer's own devices have an age.
    first_seen = history.device_first_seen_us.get(payment.device_id or "")
    device_age_us = as_of - first_seen if first_seen is not None and first_seen < as_of else 0
    device_age_days = min(_days(device_age_us), config.device_age_cap_days)

    features: dict[str, float] = {
        "amount_log10": math.log10(amount_inr),
        "amount_z_30d": amount_z_30d,
        "amount_ratio_max_lifetime": amount_inr / windows.lifetime_max if n else 1.0,
        "hour_sin": math.sin(2 * math.pi * hour / _HOURS_PER_DAY),
        "hour_cos": math.cos(2 * math.pi * hour / _HOURS_PER_DAY),
        "hour_deviation": hour_deviation,
        "is_new_payee": float(is_new_payee),
        "payee_age_days": min(_days(payee_age_us), config.payee_age_cap_days),
        "payee_account_age_days": min(
            max(_days(as_of - payment.payee_account_opened_at_us), 0.0),
            config.payee_account_age_cap_days,
        ),
        "payee_p_mule": payment.payee_p_mule,
        "device_age_days": device_age_days,
        "is_new_device": float(device_age_days < config.new_device_days),
        "count_10m": float(windows.count_10m),
        "count_24h": float(windows.count_24h),
        "sum_24h_ratio_30d": windows.sum_24h / max(daily_mean_30d, floor),
        "distinct_payees_24h": float(windows.distinct_payees_24h),
        "new_payees_7d": float(windows.new_payees_7d),
        "limit_change_24h": float(windows.limit_change_24h),
        "login_new_city": float(windows.login_new_city),
        "age_years": float(history.age_years),
        "is_vulnerable": float(history.is_vulnerable),
        **{f"channel_{c}": float(payment.channel == c) for c in config.channels},
        "session_duration_s": payment.session_duration_s or 0.0,
        "remote_access_active": float(bool(payment.remote_access_active)),
    }
    return features


def _count(at_us: IntArray, as_of: int) -> int:
    return int(at_us.searchsorted(as_of, "left"))


# ------------------------------------------------------------------ many payments at once (#302)

# How many window elements one batch step gathers into a matrix: a memory bound (≈ 32 MiB of
# float64), not a model number. Any value gives the same features.
_BATCH_ELEMENTS = 1 << 22


def build_payment_feature_rows(
    payments: Sequence[PaymentView], histories: Sequence[CustomerHistory], config: FeatureConfig
) -> list[dict[str, float]]:
    """``build_payment_features`` for many payments at once, each with its customer's history:
    the same features, bit for bit, for training and evaluation (docs/13 §2, #302).

    The windows' searches run once per customer, and their sums once per window length over a
    matrix of every window of that length. A row's sum over the matrix's last axis is the
    pairwise sum NumPy takes over the same values alone, so the means, standard deviations and
    sums are the same floats as ``in_30d.mean()`` and the rest; the counts, maxima and medians
    are exact. A unit test checks the equality on a generated dataset and on long windows."""
    if len(payments) != len(histories):
        raise ValueError("one history per payment")
    as_of = np.fromiter((p.initiated_at_us for p in payments), dtype=np.int64, count=len(payments))
    found = _Searches(as_of, histories, config)
    mean_30d, std_30d, sum_30d = _moments(
        found.amounts, found.base + found.start_30d, found.n - found.start_30d
    )
    sum_24h, distinct_24h = _day_sums(found)
    cut, low, high = _median_parts(found.hours, found.base, found.n)

    columns = zip(
        found.n.tolist(),
        (found.n - found.start_10m).tolist(),
        (found.n - found.start_24h).tolist(),
        (found.n - found.start_30d).tolist(),
        mean_30d.tolist(),
        std_30d.tolist(),
        sum_30d.tolist(),
        sum_24h.tolist(),
        found.lifetime_max.tolist(),
        cut.tolist(),
        low.tolist(),
        high.tolist(),
        distinct_24h.tolist(),
        found.new_payees_7d.tolist(),
        found.limit_change.tolist(),
        found.login_new_city.tolist(),
        strict=True,
    )
    out: list[dict[str, float]] = []
    for payment, history, column in zip(payments, histories, columns, strict=True):
        (earlier, c10, c24, c30, mean, std, s30, s24, peak, at_cut, lo, hi, *rest) = column
        distinct, new7, limit, login = rest
        windows = _Windows(
            n=earlier,
            count_10m=c10,
            count_24h=c24,
            mean_30d=mean if c30 else None,
            std_30d=std,
            sum_30d=s30,
            sum_24h=s24,
            lifetime_max=peak,
            median_hour=_median_hour(earlier, at_cut, lo, hi) if earlier else None,
            distinct_payees_24h=distinct,
            new_payees_7d=new7,
            limit_change_24h=limit,
            login_new_city=login,
        )
        out.append(_features(payment, history, config, windows))
    return out


class _Searches:
    """Each payment's window bounds in its customer's events (one search per customer and
    window), and the customers' payments joined into whole columns, customer after customer."""

    def __init__(
        self, as_of: IntArray, histories: Sequence[CustomerHistory], config: FeatureConfig
    ) -> None:
        rows = as_of.size
        # Each distinct history once, with its payments' rows.
        members: dict[int, list[int]] = {}
        unique: list[CustomerHistory] = []
        for i, history in enumerate(histories):
            group = members.get(id(history))
            if group is None:
                group = members[id(history)] = []
                unique.append(history)
            group.append(i)

        self.n, self.start_30d, self.start_24h, self.start_10m, self.new_payees_7d, self.base = (
            np.zeros(rows, dtype=np.int64) for _ in range(6)
        )  # base: the customer's first payment in the joined columns
        self.limit_change = np.zeros(rows, dtype=bool)
        self.login_new_city = np.zeros(rows, dtype=bool)
        self.lifetime_max = np.zeros(rows, dtype=np.float64)
        amounts: list[NDArray[np.float64]] = []
        hours: list[NDArray[np.float64]] = []
        previous: list[IntArray] = []
        joined = 0
        for history in unique:
            idx = np.asarray(members[id(history)], dtype=np.int64)
            self._search(idx, as_of[idx], history, config)
            self.base[idx] = joined
            amounts.append(history.payment_amount_inr)
            hours.append(
                np.asarray(
                    history.payment_local_hours(config.local_utc_offset_minutes), dtype=np.float64
                )
            )
            previous.append(_previous_occurrences(history.payment_payee))
            joined += history.payment_at_us.size
        self.amounts = _joined(amounts, np.float64)
        self.hours = _joined(hours, np.float64)
        self.previous_payee = _joined(previous, np.int64)  # an index within the customer

    def _search(
        self, idx: IntArray, times: IntArray, history: CustomerHistory, config: FeatureConfig
    ) -> None:
        at = history.payment_at_us
        earlier = at.searchsorted(times, "left")
        self.n[idx] = earlier
        self.start_30d[idx] = at.searchsorted(times - config.baseline_days * _US_PER_DAY, "left")
        self.start_24h[idx] = at.searchsorted(times - _US_PER_DAY, "left")
        self.start_10m[idx] = at.searchsorted(times - _TEN_MINUTES_US, "left")
        added = history.payee_added_sorted_us
        self.new_payees_7d[idx] = added.searchsorted(times, "left") - added.searchsorted(
            times - _NEW_PAYEES_DAYS * _US_PER_DAY, "left"
        )
        limits = history.limit_increase_at_us
        self.limit_change[idx] = limits.searchsorted(times, "left") > limits.searchsorted(
            times - _US_PER_DAY, "left"
        )
        if history.login_city:
            logins = history.login_at_us.searchsorted(times, "left")
            first_city = _first_occurrences(history.login_city)
            self.login_new_city[idx] = (logins > 1) & first_city[np.maximum(logins - 1, 0)]
        if at.size:
            running_max = np.maximum.accumulate(history.payment_amount_inr)
            self.lifetime_max[idx] = np.where(
                earlier > 0, running_max[np.maximum(earlier - 1, 0)], 0.0
            )


def _moments(
    values: NDArray[np.float64], starts: IntArray, lengths: IntArray
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[np.float64]]:
    """Each window's mean, standard deviation and sum, as ``mean()``, ``std()`` and ``sum()``
    take them on the window's slice (0 for an empty window)."""
    mean, std, total = (np.zeros(lengths.size, dtype=np.float64) for _ in range(3))
    for chosen, index in _windows(starts, lengths):
        window = values[index]
        length = index.shape[1]
        sums = window.sum(axis=1)
        means = sums / length
        deviation = window - means[:, None]
        deviation *= deviation
        total[chosen] = sums
        mean[chosen] = means
        std[chosen] = np.sqrt(deviation.sum(axis=1) / length)
    return mean, std, total


def _day_sums(found: _Searches) -> tuple[NDArray[np.float64], IntArray]:
    """The 24-hour window's sum, and its distinct payees: a payment counts once, if no earlier
    payment in the window has its payee."""
    start = found.start_24h
    total = np.zeros(start.size, dtype=np.float64)
    distinct = np.zeros(start.size, dtype=np.int64)
    for chosen, index in _windows(found.base + start, found.n - start):
        total[chosen] = found.amounts[index].sum(axis=1)
        distinct[chosen] = (found.previous_payee[index] < start[chosen, None]).sum(axis=1)
    return total, distinct


def _median_parts(
    hours: NDArray[np.float64], base: IntArray, n: IntArray
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[np.float64]]:
    """For the circular median hour of each payment's earlier payments: where the clock is cut,
    and the two middle values (``_circular_median_of_sorted``, one prefix length at a time)."""
    cut, low, high = (np.zeros(n.size, dtype=np.float64) for _ in range(3))
    for chosen, index in _windows(base, n):
        ordered = np.sort(hours[index], axis=1)
        length = index.shape[1]
        gaps = np.empty_like(ordered)
        gaps[:, :-1] = np.diff(ordered, axis=1)
        gaps[:, -1] = ordered[:, 0] + _HOURS_PER_DAY - ordered[:, -1]
        widest = gaps.argmax(axis=1)  # the first of equal gaps, as max() in the one-row code
        line = np.arange(chosen.size)
        cuts = ordered[line, (widest + 1) % length]
        split = (ordered < cuts[:, None]).sum(axis=1)  # bisect_left
        middle = length // 2
        cut[chosen] = cuts
        high[chosen] = ordered[line, (split + middle) % length]
        low[chosen] = ordered[line, (split + middle - 1) % length]
    return cut, low, high


def _median_hour(n: int, cut: float, low: float, high: float) -> float:
    """The end of ``_circular_median_of_sorted``, from the two middle values it reads."""
    upper = (high - cut) % _HOURS_PER_DAY
    median = upper if n % 2 else ((low - cut) % _HOURS_PER_DAY + upper) / 2
    return (median + cut) % _HOURS_PER_DAY


def _windows(starts: IntArray, lengths: IntArray) -> Iterator[tuple[IntArray, IntArray]]:
    """The non-empty windows, grouped by length and cut into batches: each batch's rows, and
    the matrix of the joined-column indices of their windows (one row per window, in order)."""
    order = np.argsort(lengths, kind="stable")
    ordered = lengths[order]
    for group in np.split(order, np.flatnonzero(np.diff(ordered)) + 1):
        length = int(lengths[group[0]]) if group.size else 0
        if length == 0:
            continue
        step = max(1, _BATCH_ELEMENTS // length)
        for first in range(0, group.size, step):
            chosen = group[first : first + step]
            yield chosen, starts[chosen, None] + np.arange(length, dtype=np.int64)


def _joined(parts: list[NDArray[Any]], dtype: type[np.generic]) -> NDArray[Any]:
    return np.concatenate(parts).astype(dtype, copy=False) if parts else np.zeros(0, dtype)


def _first_occurrences(values: Sequence[str]) -> NDArray[np.bool_]:
    """Whether each value is the first of its kind (a city never seen before)."""
    seen: set[str] = set()
    first = np.zeros(len(values), dtype=bool)
    for i, value in enumerate(values):
        if value not in seen:
            seen.add(value)
            first[i] = True
    return first


def _previous_occurrences(values: Sequence[str]) -> IntArray:
    """Each value's previous index in ``values``, or -1 for its first."""
    last: dict[str, int] = {}
    previous = np.empty(len(values), dtype=np.int64)
    for i, value in enumerate(values):
        previous[i] = last.get(value, -1)
        last[value] = i
    return previous


# --------------------------------------------------------------------------- account features

ACCOUNT_FEATURES = (
    "inbound_distinct_payers_48h",
    "inbound_count_7d",
    "inbound_sum_7d_log",
    "median_dwell_minutes_7d",
    "outbound_to_inbound_ratio_7d",
    "account_age_days",
    "kyc_minimal",
    "device_shared_accounts_30d",
    "cash_out_share_7d",
    "complaints_linked",
)


@dataclass(frozen=True, slots=True)
class AccountHistory:
    """What the bank knew about an account (any bank's: docs/13 §6, A-06). Each event array is
    sorted by time; later events may be present and are ignored.

    - ``inbound_*`` / ``outbound_*``: its executed credits and debits, by execution time;
    - ``device_use_*``: its own payments (any status) by initiation time, and the device
      fingerprint each was made from (``None`` without a device);
    - ``shared_use_*``: payments by *other* accounts from a fingerprint this account used;
    - ``complaint_at_us``: complaints that name the account as a counterparty.
    """

    account_id: str
    opened_at_us: int
    kyc_level: str
    inbound_at_us: IntArray = field(default_factory=_empty)
    inbound_amount_paise: IntArray = field(default_factory=_empty)
    inbound_payer: tuple[str, ...] = ()
    outbound_at_us: IntArray = field(default_factory=_empty)
    outbound_amount_paise: IntArray = field(default_factory=_empty)
    outbound_channel: tuple[str, ...] = ()
    device_use_at_us: IntArray = field(default_factory=_empty)
    device_use_fingerprint: tuple[str | None, ...] = ()
    shared_use_at_us: IntArray = field(default_factory=_empty)
    shared_use_fingerprint: tuple[str, ...] = ()
    shared_use_account: tuple[str, ...] = ()
    complaint_at_us: IntArray = field(default_factory=_empty)


def build_account_features(
    history: AccountHistory, as_of_us: int, config: AccountFeatureConfig
) -> dict[str, float]:
    """docs/13 §6, for one account, as of ``as_of_us``. Gap fills (also in docs/13 §6):
    ``inbound_sum_7d_log`` is log10(1 + ₹ sum); ``median_dwell_minutes_7d`` is the median time
    from each 7-day credit to the account's next debit, credits not yet followed by one left
    out, and the whole window when none is; ``outbound_to_inbound_ratio_7d`` floors the inbound
    sum at ₹100; ``cash_out_share_7d`` is the share of the 7-day debit amount cashed out;
    ``device_shared_accounts_30d`` counts other accounts that paid, in 30 days, from a device
    fingerprint this account paid from in those 30 days."""
    flow_us = int(config.flow_days * _US_PER_DAY)
    week = as_of_us - flow_us

    n_in = _count(history.inbound_at_us, as_of_us)
    in_at = history.inbound_at_us[:n_in]
    recent_in = slice(_count(in_at, week), n_in)
    in_7d = history.inbound_amount_paise[recent_in] / _PAISE_PER_INR
    payers_from = _count(in_at, as_of_us - int(config.inbound_payers_hours * _US_PER_HOUR))
    payers = set(history.inbound_payer[payers_from:n_in])

    n_out = _count(history.outbound_at_us, as_of_us)
    out_at = history.outbound_at_us[:n_out]
    recent_out = slice(_count(out_at, week), n_out)
    out_7d = history.outbound_amount_paise[recent_out] / _PAISE_PER_INR
    cashed = sum(
        amount
        for amount, channel in zip(out_7d, history.outbound_channel[recent_out], strict=True)
        if channel == config.cash_out_channel
    )

    dwells = []
    for credit in in_at[recent_in]:
        nxt = int(np.searchsorted(out_at, credit, "right"))  # the first debit after the credit
        if nxt < n_out:
            dwells.append((int(out_at[nxt]) - int(credit)) / _US_PER_MINUTE)
    dwell = float(np.median(dwells)) if dwells else flow_us / _US_PER_MINUTE

    share_from = as_of_us - int(config.device_share_days * _US_PER_DAY)
    own = slice(
        _count(history.device_use_at_us, share_from), _count(history.device_use_at_us, as_of_us)
    )
    prints = {f for f in history.device_use_fingerprint[own] if f is not None}
    others = slice(
        _count(history.shared_use_at_us, share_from), _count(history.shared_use_at_us, as_of_us)
    )
    sharers = {
        account
        for account, fingerprint in zip(
            history.shared_use_account[others], history.shared_use_fingerprint[others], strict=True
        )
        if fingerprint in prints and account != history.account_id
    }

    in_sum, out_sum = float(in_7d.sum()), float(out_7d.sum())
    return {
        "inbound_distinct_payers_48h": float(len(payers)),
        "inbound_count_7d": float(in_7d.size),
        "inbound_sum_7d_log": math.log10(1 + in_sum),
        "median_dwell_minutes_7d": dwell,
        "outbound_to_inbound_ratio_7d": out_sum / max(in_sum, config.amount_floor_inr),
        "account_age_days": min(
            max(_days(as_of_us - history.opened_at_us), 0.0), config.account_age_cap_days
        ),
        "kyc_minimal": float(history.kyc_level == config.minimal_kyc_level),
        "device_shared_accounts_30d": float(len(sharers)),
        "cash_out_share_7d": cashed / out_sum if out_sum else 0.0,
        "complaints_linked": float(_count(history.complaint_at_us, as_of_us)),
    }
