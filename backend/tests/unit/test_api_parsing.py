"""Shared request parsing (docs/16 §1, #321): bad input is a 422, never a 500."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest

from delphi.api.idempotency import job_key
from delphi.api.parsing import (
    CURSOR_ERRORS,
    MAX_CURSOR_CHARS,
    decode_keyset,
    if_match_version,
    keyset_id,
    keyset_number,
    keyset_time,
    last_event_id,
)
from delphi.platform.errors import DelphiError, ProblemCode

MISSING = "This change needs an If-Match header."


def cursor(value: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    ("header", "version"), [('"7"', 7), ("7", 7), ('W/"12"', 12), (' "3" ', 3)]
)
def test_if_match_reads_the_etag(header: str, version: int) -> None:
    assert if_match_version(header, missing=MISSING) == version


@pytest.mark.parametrize(
    "header",
    [
        "²",  # latin-1: isdigit() says yes, int() says no
        '"١٢"',  # Arabic-Indic digits
        '"' + "9" * 19 + '"',  # past a bigint
        '"' + "9" * 5000 + '"',  # past int()'s digit limit
        '"-1"',
        '"1.0"',
        '""',
        "*",
    ],
)
def test_if_match_refuses_anything_but_ascii_digits(header: str) -> None:
    with pytest.raises(DelphiError) as refused:
        if_match_version(header, missing=MISSING)
    assert refused.value.code == ProblemCode.VALIDATION_FAILED


def test_a_missing_if_match_says_what_is_needed() -> None:
    with pytest.raises(DelphiError, match=MISSING) as refused:
        if_match_version(None, missing=MISSING)
    assert refused.value.code == ProblemCode.VALIDATION_FAILED


def test_last_event_id() -> None:
    assert last_event_id(None) is None and last_event_id("") is None
    assert last_event_id("42") == 42
    for bad in ("²", "4.2", "9" * 5000):
        with pytest.raises(DelphiError) as refused:
            last_event_id(bad)
        assert refused.value.code == ProblemCode.VALIDATION_FAILED


def test_a_good_cursor_decodes() -> None:
    row = uuid4()
    raw = decode_keyset(cursor({"at": "2026-11-29T06:00:00+00:00", "r": 1.5, "id": str(row)}))
    assert keyset_id(raw) == row
    assert keyset_number(raw["r"]) == 1.5
    assert keyset_time(raw["at"]) == datetime(2026, 11, 29, 6, tzinfo=UTC)


@pytest.mark.parametrize(
    "decode",
    [
        lambda: decode_keyset("not base64 ~~~"),
        lambda: decode_keyset(base64.urlsafe_b64encode(b"\xff\xfe").decode()),
        lambda: decode_keyset(cursor([1, 2])),
        lambda: decode_keyset("A" * (MAX_CURSOR_CHARS + 1)),
        lambda: decode_keyset(cursor("[" * 100_000)),
        lambda: keyset_id({"id": 1}),
        lambda: keyset_id({"id": None}),
        lambda: keyset_id({"id": "not a uuid"}),
        lambda: keyset_id({}),
        lambda: keyset_number(10**400),
        lambda: keyset_number(True),
        lambda: keyset_number("1"),
        lambda: keyset_time(1),
        lambda: keyset_time("2026-11-29T06:00:00"),  # no zone
        lambda: keyset_time("yesterday"),
    ],
)
def test_a_hand_made_cursor_raises_only_the_cursor_errors(decode: Any) -> None:
    with pytest.raises(CURSOR_ERRORS):
        decode()


def test_job_keys_are_per_user() -> None:
    key = uuid4()
    one, two = UUID(int=1), UUID(int=2)
    assert job_key("DEMO_RESET", one, key) != job_key("DEMO_RESET", two, key)
    assert job_key("DEMO_RESET", one, key) == f"DEMO_RESET:api:{one}:{key}"
