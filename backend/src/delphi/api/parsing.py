"""Request values every router parses the same way (docs/16 §1, #321): `If-Match`,
`Last-Event-ID`, and keyset cursors.

Bad input is a client's mistake, so each parser answers 422 `VALIDATION_FAILED`, never a 500:
- **digits are ASCII digits only.** Headers decode as latin-1, and `str.isdigit()` accepts `²`,
  which `int()` then rejects. A length cap keeps a value inside a bigint and away from Python's
  4,300-digit `int()` limit;
- **a cursor is opaque base64 of a JSON object** (docs/16 "Pagination"). Whatever a client puts
  in one, decoding it raises only the errors ``CURSOR_ERRORS`` lists, and every router catches
  exactly those.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
from datetime import datetime
from typing import Any
from uuid import UUID

from delphi.platform.errors import DelphiError, ProblemCode

# A version or event id: a bigint has at most 19 digits, and 18 always fit.
DIGITS = re.compile(r"[0-9]{1,18}")
# A cursor the server makes is under 200 characters; anything far longer is not one of them.
MAX_CURSOR_CHARS = 1024
CURSOR_ALPHABET = re.compile(r"[A-Za-z0-9_-]+={0,2}")
# Everything decoding a hand-made cursor can raise (#321).
CURSOR_ERRORS: tuple[type[Exception], ...] = (
    binascii.Error,
    ValueError,  # includes UnicodeDecodeError and json.JSONDecodeError
    KeyError,
    TypeError,
    AttributeError,  # e.g. UUID(1)
    OverflowError,  # e.g. float(10**400)
    RecursionError,  # a deeply nested JSON document
)


def invalid_cursor() -> DelphiError:
    return DelphiError("The cursor is not valid.", code=ProblemCode.VALIDATION_FAILED)


def _digits(value: str) -> int | None:
    return int(value) if DIGITS.fullmatch(value) else None


def if_match_version(raw: str | None, *, missing: str) -> int:
    """The version an `If-Match: "<version>"` names (docs/16 §1). ``missing`` says what the
    request needs when the header is absent; both a missing and a malformed one are 422."""
    if raw is None:
        raise DelphiError(missing, code=ProblemCode.VALIDATION_FAILED)
    version = _digits(raw.strip().removeprefix("W/").strip('"'))
    if version is None:
        raise DelphiError(
            "If-Match must be the ETag the server returned.", code=ProblemCode.VALIDATION_FAILED
        )
    return version


def last_event_id(raw: str | None) -> int | None:
    """The SSE `Last-Event-ID` to resume after (docs/16 §3), or None for a fresh stream."""
    if raw is None or raw == "":
        return None
    event_id = _digits(raw)
    if event_id is None:
        raise DelphiError("Last-Event-ID must be an event id.", code=ProblemCode.VALIDATION_FAILED)
    return event_id


def decode_cursor(cursor: str) -> bytes:
    """Decode a bounded URL-safe Base64 cursor, accepting the server's unpadded format."""
    if len(cursor) > MAX_CURSOR_CHARS:
        raise ValueError("the cursor is too long")
    if not CURSOR_ALPHABET.fullmatch(cursor):
        raise ValueError("the cursor is not URL-safe Base64")
    return base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)


def decode_keyset(cursor: str) -> dict[str, Any]:
    """A keyset cursor's JSON object. Raises one of ``CURSOR_ERRORS`` for anything else."""
    raw = json.loads(decode_cursor(cursor))
    if not isinstance(raw, dict):
        raise ValueError("the cursor is not an object")
    return raw


def keyset_id(raw: dict[str, Any]) -> UUID:
    """The cursor's row id: a UUID string."""
    value = raw["id"]
    if not isinstance(value, str):
        raise ValueError("the cursor's id is not a string")
    return UUID(value)


def keyset_number(value: object) -> float:
    """A numeric sort key: a finite JSON number (not a boolean)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("the cursor's sort key is not a number")
    number = float(value)  # OverflowError for a huge integer
    if not math.isfinite(number):
        raise ValueError("the cursor's sort key is not finite")
    return number


def keyset_time(value: object) -> datetime:
    """A time sort key: an ISO 8601 string with a zone."""
    if not isinstance(value, str):
        raise ValueError("the cursor's time is not a string")
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError("the cursor's time has no zone")
    return at
