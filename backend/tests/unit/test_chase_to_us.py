"""``delphi.chase.ledger.to_us`` counts from the UTC epoch, whatever the zone (#470)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from delphi.chase.ledger import to_us

IST = timezone(timedelta(hours=5, minutes=30))


def test_the_same_instant_in_ist_and_utc_gives_the_same_microseconds() -> None:
    utc = datetime(2026, 11, 8, 6, 0, tzinfo=UTC)
    assert to_us(utc.astimezone(IST)) == to_us(utc)


def test_it_counts_from_the_unix_epoch() -> None:
    assert to_us(datetime(1970, 1, 1, tzinfo=UTC)) == 0
    assert to_us(datetime(1970, 1, 1, 5, 30, tzinfo=IST)) == 0
    assert to_us(datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)) == 1_000_000


def test_a_naive_datetime_is_read_as_utc() -> None:
    assert to_us(datetime(2026, 11, 8, 6, 0)) == to_us(datetime(2026, 11, 8, 6, 0, tzinfo=UTC))
