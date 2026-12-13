"""The offline history snapshots (docs/13 §2): the same ``CustomerHistory`` as the online path,
built for every customer at once from dataframes of the `bank` tables, for training and
evaluation.

Each customer's snapshot holds their whole history; ``build_payment_features`` only looks at
what came before each payment (the leakage guard), so one snapshot serves all their payments.
The parity test checks that these snapshots give the online path's features.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from operator import attrgetter
from typing import Any
from uuid import UUID

import numpy as np
import pandas as pd
from sqlalchemy import Connection, Select, select

from delphi.sensing.config import AccountFeatureConfig, FeatureConfig
from delphi.sensing.features import (
    ACCOUNT_FEATURES,
    AccountHistory,
    CustomerHistory,
    IntArray,
    PaymentView,
    build_account_features,
    build_payment_feature_rows,
    payment_feature_names,
)
from delphi.sim import api as bank

_EPOCH = pd.Timestamp("1970-01-01", tz="UTC")
_US = pd.Timedelta(microseconds=1)


def _us(times: pd.Series[Any]) -> IntArray:
    """Timestamps as integer microseconds since the epoch (exact, like ``features.to_us``)."""
    stamps = pd.to_datetime(times, utc=True)
    return np.asarray(((stamps - _EPOCH) // _US).to_numpy(), dtype=np.int64)


@dataclass(frozen=True, slots=True)
class _Payment:
    """A payment row, typed, as the offline snapshot needs it."""

    payer_account_id: str
    payee_account_id: str
    amount_paise: int
    channel: str
    at_us: int
    device_id: str | None
    customer_id: str | None
    session_duration_s: float | None
    remote_access_active: bool | None


# itertuples gives loosely typed scalars; these say what each column holds.
def _int(value: Any) -> int:
    return int(value)


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _optional_float(value: Any) -> float | None:
    return None if value is None or pd.isna(value) else float(value)


def _optional_bool(value: Any) -> bool | None:
    return None if value is None or pd.isna(value) else bool(value)


def _frame(conn: Connection, query: Select[Any]) -> pd.DataFrame:
    result = conn.execute(query)
    return _normalised(pd.DataFrame(result.fetchall(), columns=list(result.keys())))


# A UUID's text is 8-4-4-4-12 lowercase hex digits: where each of its 32 digits goes.
_HEX_DIGITS = np.frombuffer(b"0123456789abcdef", dtype=np.uint8)
_DIGIT_AT = np.array([*range(8), *range(9, 13), *range(14, 18), *range(19, 23), *range(24, 36)])


def _uuid_strings(ids: Sequence[UUID]) -> list[str]:
    """``[str(u) for u in ids]`` in one numpy pass: ``str`` per id was most of building the
    frames on `eval` (#302)."""
    if not ids:
        return []
    raw = np.frombuffer(b"".join(u.bytes for u in ids), dtype=np.uint8).reshape(len(ids), 16)
    digits = np.empty((len(ids), 32), dtype=np.uint8)
    digits[:, 0::2] = _HEX_DIGITS[raw >> 4]
    digits[:, 1::2] = _HEX_DIGITS[raw & 0x0F]
    text = np.full((len(ids), 36), ord("-"), dtype=np.uint8)
    text[:, _DIGIT_AT] = digits
    strings: list[str] = text.view("S36").ravel().astype(str).tolist()
    return strings


def _id_strings(values: pd.Series[Any]) -> pd.Series[Any]:
    """Each value as its ``str`` if it is a UUID, else missing: the Series the per-value
    ``map`` gave, its inferred dtype included. Each distinct id is converted once, keyed by its
    128-bit int, which hashes in C where a UUID's ``__hash__`` is Python: a payer or payee
    column repeats a few thousand accounts (#302)."""
    first: dict[int, int] = {}
    distinct: list[UUID] = []
    codes = np.full(len(values), -1, dtype=np.intp)  # -1: not a UUID
    for n, value in enumerate(values.tolist()):
        if isinstance(value, UUID):
            code = first.get(value.int)
            if code is None:
                code = first[value.int] = len(distinct)
                distinct.append(value)
            codes[n] = code
    names = np.array([*_uuid_strings(distinct), None], dtype=object)
    return pd.Series(names[codes], index=values.index, name=values.name)  # dtype as map's


def _normalised(frame: pd.DataFrame) -> pd.DataFrame:
    for column in frame.columns:  # ids as strings, as the online path keys them
        if frame[column].dtype != object:  # numbers, times, strings: no UUID or list inside
            continue
        # One pass over the column's value types, not a pandas map per check (#302).
        kinds = set(map(type, frame[column]))
        if any(issubclass(kind, UUID) for kind in kinds):
            frame[column] = _id_strings(frame[column])
        elif any(issubclass(kind, list) for kind in kinds):  # uuid[] columns
            frame[column] = frame[column].map(lambda v: tuple(str(i) for i in v or ()))
    return frame


@dataclass(frozen=True, slots=True)
class BankFrames:
    """The `bank` rows the payment features read, one dataframe per table."""

    customers: pd.DataFrame
    accounts: pd.DataFrame
    payments: pd.DataFrame
    telemetry: pd.DataFrame
    payees: pd.DataFrame
    devices: pd.DataFrame
    logins: pd.DataFrame
    crm_events: pd.DataFrame
    complaints: pd.DataFrame
    # bank.account_scores (the mule scorer's cache, docs/13 §6): one row per account
    account_scores: pd.DataFrame = field(
        default_factory=lambda: pd.DataFrame(columns=["account_id", "p_mule", "computed_at"])
    )


def load_bank_frames(conn: Connection) -> BankFrames:
    c, a, p, t = bank.customers, bank.accounts, bank.payments, bank.session_telemetry
    return BankFrames(
        customers=_frame(conn, select(c.c.id, c.c.age, c.c.is_vulnerable)),
        accounts=_frame(conn, select(a.c.id, a.c.customer_id, a.c.opened_at, a.c.kyc_level)),
        payments=_frame(
            conn,
            select(
                p.c.id,
                p.c.payer_account_id,
                p.c.payee_account_id,
                p.c.amount_paise,
                p.c.channel,
                p.c.initiated_at,
                p.c.device_id,
                p.c.status,
                p.c.executed_at,
            ),
        ),
        telemetry=_frame(
            conn, select(t.c.payment_id, t.c.session_duration_s, t.c.remote_access_active)
        ),
        payees=_frame(
            conn,
            select(bank.payees.c.customer_id, bank.payees.c.account_id, bank.payees.c.added_at),
        ),
        devices=_frame(
            conn,
            select(
                bank.devices.c.id,
                bank.devices.c.customer_id,
                bank.devices.c.first_seen_at,
                bank.devices.c.fingerprint,
            ),
        ),
        logins=_frame(
            conn,
            select(
                bank.login_events.c.id,
                bank.login_events.c.customer_id,
                bank.login_events.c.at,
                bank.login_events.c.city,
            ),
        ),
        crm_events=_frame(
            conn,
            select(bank.crm_events.c.customer_id, bank.crm_events.c.type, bank.crm_events.c.at),
        ),
        complaints=_frame(
            conn,
            select(bank.complaints.c.reported_at, bank.complaints.c.counterparty_account_ids),
        ),
        account_scores=_frame(
            conn,
            select(
                bank.account_scores.c.account_id,
                bank.account_scores.c.p_mule,
                bank.account_scores.c.computed_at,
            ),
        ),
    )


# The columns ``load_bank_frames`` reads, per table: the in-memory path builds the same frames.
FRAME_COLUMNS: dict[str, tuple[str, ...]] = {
    "customers": ("id", "age", "is_vulnerable"),
    "accounts": ("id", "customer_id", "opened_at", "kyc_level"),
    "payments": (
        "id",
        "payer_account_id",
        "payee_account_id",
        "amount_paise",
        "channel",
        "initiated_at",
        "device_id",
        "status",
        "executed_at",
    ),
    "session_telemetry": ("payment_id", "session_duration_s", "remote_access_active"),
    "payees": ("customer_id", "account_id", "added_at"),
    "devices": ("id", "customer_id", "first_seen_at", "fingerprint"),
    "login_events": ("id", "customer_id", "at", "city"),
    "crm_events": ("customer_id", "type", "at"),
    "complaints": ("reported_at", "counterparty_account_ids"),
}


def frames_from_records(records: Mapping[str, Sequence[Any]]) -> BankFrames:
    """``BankFrames`` from a generated dataset's rows (``delphi.sim.api.dataset_records``),
    without a database: the evaluation harness trains and scores in memory (docs/22 §1)."""

    def frame(table: str) -> pd.DataFrame:
        columns = FRAME_COLUMNS[table]
        row = attrgetter(*columns)  # every table has two columns or more: a tuple per row
        rows = [row(r) for r in records.get(table, ())]
        return _normalised(pd.DataFrame.from_records(rows, columns=list(columns)))

    return BankFrames(
        customers=frame("customers"),
        accounts=frame("accounts"),
        payments=frame("payments"),
        telemetry=frame("session_telemetry"),
        payees=frame("payees"),
        devices=frame("devices"),
        logins=frame("login_events"),
        crm_events=frame("crm_events"),
        complaints=frame("complaints"),
    )


class OfflineHistories:
    """Every customer's snapshot, and the payments to score with them."""

    def __init__(self, frames: BankFrames, config: FeatureConfig) -> None:
        self.config = config
        accounts = frames.accounts
        self._customer_of: dict[str, str | None] = dict(
            zip(accounts["id"], accounts["customer_id"], strict=True)
        )
        self._opened_us: dict[str, int] = dict(
            zip(accounts["id"], _us(accounts["opened_at"]).tolist(), strict=True)
        )
        scores = frames.account_scores
        self._mule_scores: dict[str, tuple[int, float]] = {
            str(a): (t, float(p))
            for a, t, p in zip(
                scores["account_id"],
                _us(scores["computed_at"]).tolist() if len(scores) else [],
                scores["p_mule"],
                strict=True,
            )
        }
        payments = frames.payments.assign(
            at_us=_us(frames.payments["initiated_at"]),
            customer_id=frames.payments["payer_account_id"].map(self._customer_of),
        )
        telemetry = frames.telemetry.set_index("payment_id")
        joined = payments.join(telemetry, on="id")
        # Whole columns as lists, zipped: itertuples boxes every value through pandas, which
        # was most of this loop's time on `eval`'s 2.6M payments (#302). Same values.
        columns = (
            "id",
            "payer_account_id",
            "payee_account_id",
            "amount_paise",
            "channel",
            "at_us",
            "device_id",
            "customer_id",
            "session_duration_s",
            "remote_access_active",
        )
        self._payments: dict[str, _Payment] = {
            str(pid): _Payment(
                payer_account_id=str(payer),
                payee_account_id=str(payee),
                amount_paise=_int(amount),
                channel=str(channel),
                at_us=_int(at),
                device_id=_optional_str(device),
                customer_id=_optional_str(customer),
                session_duration_s=_optional_float(duration),
                remote_access_active=_optional_bool(remote),
            )
            for pid, payer, payee, amount, channel, at, device, customer, duration, remote in zip(
                *(joined[c].tolist() for c in columns), strict=True
            )
        }

        own = payments[payments["customer_id"].notna()].sort_values(["at_us", "id"], kind="stable")
        devices = frames.devices.assign(first_us=_us(frames.devices["first_seen_at"]))
        logins = frames.logins.assign(at_us=_us(frames.logins["at"])).sort_values(
            ["at_us", "id"], kind="stable"
        )
        crm = frames.crm_events
        limits = crm[crm["type"].isin(config.limit_increase_event_types)]
        limits = limits.assign(at_us=_us(limits["at"])).sort_values("at_us")
        payees = frames.payees.assign(added_us=_us(frames.payees["added_at"]))
        # Each table grouped once into whole columns and per-customer spans, in each table's
        # row order (a stable sort, as groupby keeps it), not a DataFrame per customer: on
        # `eval` that was 100k small frames (#302). Same values, same order.
        pay = _Grouped(own, ("at_us", "amount_paise", "payee_account_id"))
        saved = _Grouped(payees, ("account_id", "added_us"))
        owned = _Grouped(devices, ("id", "first_us"))
        seen = _Grouped(logins, ("at_us", "city"))
        raised = _Grouped(limits, ("at_us",))

        self._histories: dict[str, CustomerHistory] = {}
        for cid_value, age, vulnerable in zip(
            frames.customers["id"].tolist(),
            frames.customers["age"].tolist(),
            frames.customers["is_vulnerable"].tolist(),
            strict=True,
        ):
            cid = str(cid_value)
            self._histories[cid] = CustomerHistory(
                customer_id=cid,
                age_years=_int(age),
                is_vulnerable=bool(vulnerable),
                payment_at_us=pay.ints(cid, "at_us"),
                payment_amount_paise=pay.ints(cid, "amount_paise"),
                payment_payee=tuple(pay.values(cid, "payee_account_id")),
                payee_added_at_us=dict(
                    zip(saved.values(cid, "account_id"), saved.values(cid, "added_us"), strict=True)
                ),
                device_first_seen_us=dict(
                    zip(owned.values(cid, "id"), owned.values(cid, "first_us"), strict=True)
                ),
                login_at_us=seen.ints(cid, "at_us"),
                login_city=tuple(seen.values(cid, "city")),
                limit_increase_at_us=raised.ints(cid, "at_us"),
            )

    def snapshot(self, payment_id: str) -> tuple[PaymentView, CustomerHistory]:
        row = self._payments[payment_id]
        if row.customer_id is None:
            raise LookupError(f"payment {payment_id} is not made by a customer of the bank")
        history = self._histories[row.customer_id]
        device = row.device_id
        payment = PaymentView(
            id=payment_id,
            payer_account_id=row.payer_account_id,
            payee_account_id=row.payee_account_id,
            amount_paise=row.amount_paise,
            channel=row.channel,
            initiated_at_us=row.at_us,
            device_id=device,
            payee_account_opened_at_us=self._opened_us[row.payee_account_id],
            payee_p_mule=self._payee_p_mule(row.payee_account_id, row.at_us),
            session_duration_s=row.session_duration_s,
            remote_access_active=row.remote_access_active,
        )
        return payment, history

    def _payee_p_mule(self, payee: str, at_us: int) -> float:
        """The payee's cached mule score if it was computed before the payment, else the
        fallback (docs/13 §3, §6): a score the bank did not have yet must not leak in."""
        cached = self._mule_scores.get(payee)
        if cached is not None and cached[0] < at_us:
            return cached[1]
        return self.config.mule_score_fallback

    def features(self, payment_ids: Iterable[str]) -> pd.DataFrame:
        """One row of payment features per payment, columns in ``payment_feature_names``."""
        ids = list(payment_ids)
        snapshots = [self.snapshot(i) for i in ids]
        # All at once: the same features as build_payment_features row by row (#302).
        payments = [payment for payment, _ in snapshots]
        histories = [history for _, history in snapshots]
        rows = build_payment_feature_rows(payments, histories, self.config)
        names = list(payment_feature_names(self.config))
        # columns= keeps the shape when there are no payments (an empty training split).
        return pd.DataFrame(rows, index=pd.Index(ids, name="payment_id"), columns=names)


class _Grouped:
    """A table's columns, whole, and each customer's span of rows in them.

    The rows keep the frame's order within a customer: a stable sort by customer, as
    ``groupby(sort=False)`` keeps each group's rows in frame order. Rows with no customer
    are left out, as ``groupby`` drops them."""

    def __init__(self, frame: pd.DataFrame, columns: tuple[str, ...]) -> None:
        rows = frame[frame["customer_id"].notna()]
        rows = rows.assign(_key=rows["customer_id"].map(str)).sort_values("_key", kind="stable")
        keys: list[str] = rows["_key"].tolist()
        self._lists: dict[str, list[Any]] = {c: rows[c].tolist() for c in columns}
        self._arrays: dict[str, IntArray] = {}
        self._spans: dict[str, tuple[int, int]] = {}
        start = 0
        for i in range(1, len(keys) + 1):
            if i == len(keys) or keys[i] != keys[start]:
                self._spans[keys[start]] = (start, i)
                start = i

    def values(self, customer_id: str, column: str) -> list[Any]:
        start, end = self._spans.get(customer_id, (0, 0))
        return self._lists[column][start:end]

    def ints(self, customer_id: str, column: str) -> IntArray:
        array = self._arrays.get(column)
        if array is None:
            array = np.asarray(self._lists[column], dtype=np.int64)
            self._arrays[column] = array
        start, end = self._spans.get(customer_id, (0, 0))
        return array[start:end].copy()


def _by(frame: pd.DataFrame, key: str) -> Mapping[str, pd.DataFrame]:
    return {str(k): g for k, g in frame.groupby(key, sort=False)}


def _ints(frame: pd.DataFrame | None, column: str) -> IntArray:
    if frame is None:
        return np.zeros(0, dtype=np.int64)
    return np.asarray(frame[column].to_numpy(), dtype=np.int64)


class OfflineAccountHistories:
    """Every account's snapshot (docs/13 §6), from the same frames, for the mule scorer."""

    def __init__(self, frames: BankFrames, config: AccountFeatureConfig) -> None:
        self.config = config
        accounts = frames.accounts
        opened = _us(accounts["opened_at"]).tolist()
        self._accounts: dict[str, tuple[int, str]] = {
            str(r.id): (t, str(r.kyc_level))
            for r, t in zip(accounts.itertuples(index=False), opened, strict=True)
        }
        payments = frames.payments
        fingerprint_of = dict(zip(frames.devices["id"], frames.devices["fingerprint"], strict=True))
        executed = payments[payments["status"] == config.executed_status]
        executed = executed.assign(at_us=_us(executed["executed_at"])).sort_values(
            ["at_us", "id"], kind="stable"
        )
        self._inbound = _by(executed, "payee_account_id")
        self._outbound = _by(executed, "payer_account_id")
        uses = payments.assign(
            at_us=_us(payments["initiated_at"]),
            fingerprint=payments["device_id"].map(fingerprint_of),
        ).sort_values(["at_us", "id"], kind="stable")
        self._uses = _by(uses, "payer_account_id")
        self._uses_by_print = _by(uses[uses["fingerprint"].notna()], "fingerprint")
        complaints = frames.complaints.assign(at_us=_us(frames.complaints["reported_at"]))
        named = complaints.explode("counterparty_account_ids").dropna(
            subset=["counterparty_account_ids"]
        )
        self._complaints = _by(named.sort_values("at_us"), "counterparty_account_ids")

    def snapshot(self, account_id: str) -> AccountHistory:
        if account_id not in self._accounts:
            raise LookupError(f"no account {account_id}")
        opened_us, kyc = self._accounts[account_id]
        inbound = self._inbound.get(account_id)
        outbound = self._outbound.get(account_id)
        own = self._uses.get(account_id)
        prints = (
            sorted({f for f in own["fingerprint"] if isinstance(f, str)}) if own is not None else []
        )
        shared = [self._uses_by_print[f] for f in prints if f in self._uses_by_print]
        others = pd.concat(shared).sort_values(["at_us", "id"], kind="stable") if shared else None
        if others is not None:
            others = others[others["payer_account_id"] != account_id]
        complaints = self._complaints.get(account_id)
        return AccountHistory(
            account_id=account_id,
            opened_at_us=opened_us,
            kyc_level=kyc,
            inbound_at_us=_ints(inbound, "at_us"),
            inbound_amount_paise=_ints(inbound, "amount_paise"),
            inbound_payer=_strs(inbound, "payer_account_id"),
            outbound_at_us=_ints(outbound, "at_us"),
            outbound_amount_paise=_ints(outbound, "amount_paise"),
            outbound_channel=_strs(outbound, "channel"),
            device_use_at_us=_ints(own, "at_us"),
            device_use_fingerprint=(
                tuple(_optional_str(f) for f in own["fingerprint"]) if own is not None else ()
            ),
            shared_use_at_us=_ints(others, "at_us"),
            shared_use_fingerprint=_strs(others, "fingerprint"),
            shared_use_account=_strs(others, "payer_account_id"),
            complaint_at_us=_ints(complaints, "at_us"),
        )

    def features(self, account_ids: Iterable[str], as_of_us: int) -> pd.DataFrame:
        """One row of account features per account, as of one time (``ACCOUNT_FEATURES``)."""
        ids = list(account_ids)
        rows = [build_account_features(self.snapshot(i), as_of_us, self.config) for i in ids]
        return pd.DataFrame(
            rows, index=pd.Index(ids, name="account_id"), columns=list(ACCOUNT_FEATURES)
        )


def _strs(frame: pd.DataFrame | None, column: str) -> tuple[str, ...]:
    return tuple(str(v) for v in frame[column]) if frame is not None else ()
