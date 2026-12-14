"""The in-memory frames the evaluation harness trains on (docs/22 §1, #302)."""

from __future__ import annotations

from collections import namedtuple
from datetime import UTC, datetime
from uuid import UUID, uuid4

import numpy as np
import pandas as pd

from delphi.sensing.offline import FRAME_COLUMNS, _Grouped, _id_strings, frames_from_records

A, B = UUID(int=1), UUID(int=2)
AT = datetime(2026, 7, 1, tzinfo=UTC)


def _rows(table: str, *rows: tuple[object, ...]) -> list[object]:
    row = namedtuple("row", FRAME_COLUMNS[table])  # type: ignore[misc]
    return [row(*r) for r in rows]


def test_ids_become_strings_and_everything_else_keeps_its_type() -> None:
    frames = frames_from_records(
        {
            "accounts": _rows("accounts", (A, B, AT, "FULL"), (B, None, AT, "MINIMAL")),
            "complaints": _rows("complaints", (AT, [A, B]), (AT, None)),
        }
    )
    accounts = frames.accounts
    assert list(accounts["id"]) == [str(A), str(B)]
    # An id column with a missing value: the UUIDs as strings, the gap missing.
    assert accounts["customer_id"].iloc[0] == str(B)
    assert pd.isna(accounts["customer_id"].iloc[1])
    assert list(accounts["kyc_level"]) == ["FULL", "MINIMAL"]
    assert pd.api.types.is_datetime64_any_dtype(accounts["opened_at"])
    # A uuid[] column: a tuple of strings per row, empty for a missing list.
    assert list(frames.complaints["counterparty_account_ids"]) == [(str(A), str(B)), ()]


def test_a_table_with_no_rows_keeps_its_columns() -> None:
    payments = frames_from_records({}).payments
    assert payments.empty
    assert tuple(payments.columns) == FRAME_COLUMNS["payments"]


def test_grouped_keeps_each_customers_rows_in_frame_order() -> None:
    """Grouped once into whole columns (#302): each customer's rows in the frame's order, as
    a per-customer groupby gave them; rows with no customer dropped; a customer with no rows
    gets empty columns."""
    frame = pd.DataFrame(
        {
            "customer_id": ["c2", "c1", None, "c2", "c1", "c2"],
            "at_us": [5, 1, 9, 3, 7, 2],
            "city": ["x", "a", "z", "y", "b", "w"],
        }
    )
    grouped = _Grouped(frame, ("at_us", "city"))
    for cid, g in frame.groupby("customer_id", sort=False):
        assert grouped.values(str(cid), "city") == list(g["city"])
        ints = grouped.ints(str(cid), "at_us")
        assert ints.dtype == np.int64
        assert ints.tolist() == list(g["at_us"])
    assert grouped.values("c3", "city") == []
    assert grouped.ints("c3", "at_us").tolist() == []


def test_ids_become_the_same_strings_as_str_each_converted_once() -> None:
    """#302: the frames' ids are converted per distinct id, in one numpy pass. The column is the
    one the per-value ``map`` gave: the same values, missing ones and inferred dtype."""
    rng = np.random.default_rng(302)
    ids = [UUID(int=0), UUID(int=2**128 - 1), *(UUID(bytes=rng.bytes(16)) for _ in range(200))]
    ids += [uuid4() for _ in range(50)]

    def per_value(column: pd.Series[object]) -> pd.Series[object]:
        return column.map(lambda v: str(v) if isinstance(v, UUID) else None)

    for values in (
        [*ids, *ids[:40], None, float("nan"), "not-an-id", *ids[::-7]],
        [*ids, *ids[::3]],  # no missing value
        [None, None],
        [],
    ):
        column = pd.Series(values, index=range(10, 10 + len(values)), name="payer", dtype=object)
        pd.testing.assert_series_equal(_id_strings(column), per_value(column))
