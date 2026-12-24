"""Output validation (docs/15 §5). Every check must pass, or the service falls back to the
template (docs/15 §2). The checks never trust the provider: structured outputs already follow
the schema, and the schema is still re-validated here.

1. **Schema**: the result re-validates against the purpose's Pydantic schema.
2. **Citations**: every cited ``record_id`` is in the payload, and there is at least one.
3. **Numeric fidelity**: every number in the text equals a number in the *cited* records,
   after normalisation: rupees ↔ paise / 100, percent ↔ fraction × 100, compared at the
   precision the text shows. Indian digit grouping (``4,80,000``), ``₹`` and ``%`` are read.
   Every date and clock time equals one in the cited records too (``moments``, #568). A cited
   ``record_id`` written in the text is not a number; anything else in brackets is read.
4. **No decision language**: a case-insensitive blocklist (``DECISION_PATTERNS``).
5. **Length**: the schema's limits (400 chars for a narrative, 1,200 for a summary).
6. **Question variants**: option keys equal the source's exactly; no URLs, no phone numbers.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ValidationError

from delphi.llm.moments import Moments, take_moments
from delphi.llm.port import Purpose
from delphi.llm.schemas import SCHEMAS, QuestionVariants

DECISION_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\b(confirm(ed|s)?|is|are|was|were)\s+(an?\s+)?(fraud(ster)?|mule|scam(mer)?)s?\b",
        r"\bshould\s+(not\s+)?(be\s+)?(block|hold|held|freez|froze|release|declin|approv)",
        r"\b(must|need\s+to|recommend(ed|s)?|advise[ds]?)\s+(to\s+)?(be\s+)?"
        r"(block|hold|freez|release|declin)",
        r"\bguilty\b",
        r"\binnocent\b",
        r"\b(definitely|certainly|clearly)\s+(a\s+)?(fraud|mule|scam)",
        r"\bcriminal\b",
    )
)
# A number as written: optional ₹, Indian or Western grouping, optional decimals, optional %.
_NUMBER = re.compile(r"(₹\s?)?(?<![\w.])(\d{1,3}(?:,\d{2,3})+|\d+)(\.\d+)?(\s?%)?")
# A link (#322): any ``scheme://``, ``www.``, or any ``host.tld`` (``bit.ly/x``, ``a.b.co.in``).
# Host labels may be in any script: ``\w`` plus the Indic blocks (U+0900-U+0DFF), whose vowel
# signs ``\w`` leaves out ("उदाहरण.com"). The top-level domain is two or more ASCII letters, so
# "5.30 pm", "Rs.500", "e.g." and "a.m." are not links.
_HOST_LABEL = r"[\wऀ-෿-]+"
_URL = re.compile(
    rf"\b[a-z][a-z0-9+.-]*://|\bwww\.|\b{_HOST_LABEL}(?:\.{_HOST_LABEL})*\.[a-z]{{2,}}\b",
    re.IGNORECASE,
)
# A phone number (#322): ten or more digits, in any script, in groups split by spaces, dots,
# dashes or brackets (``+91 (98765) 43210``, ``98765.43210``). Commas never split one, so an
# amount written with digit grouping (``4,80,000``) is not a phone number. Dates and clock times
# are removed first (``_without_dates``), so "29.11.2026 (5.30 pm)" is not read as one number.
_PHONE = re.compile(r"\+?\(?\d(?:[\s.()-]{0,3}\d){9,}")
# A clock time with am/pm ("5.30 pm").
_CLOCK_AM_PM = re.compile(r"\b\d{1,2}[.:]\d{2}\s?(?:[ap]\.?m\b\.?)", re.IGNORECASE)


# For the phone check (#322, #307 review), the date and time tokens: an ISO date (with an
# optional time), a clock time, a day/month/year date and a clock time with am/pm, each found
# where a digit group starts and ends, never inside one. The number checks read dates and times
# with ``moments`` instead.
_ISO_DATE_TOKEN = re.compile(
    r"(?<!\d)\d{4}-\d{2}-\d{2}"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?(?!\d)"
)
_CLOCK_TOKEN = re.compile(r"(?<![\d:])\d{1,2}:\d{2}(?::\d{2})?(?![\d:])")
# A day/month/year date with a four-digit year. Like the tokens above it only refuses to start
# or end inside a digit group, so a bracket or other punctuation around it is fine
# ("(29.11.2026 10:30)", #307 review); whether digits sit next to it ("+91-22-11-2026-12") is
# ``_without_dates``'s call.
_CALENDAR_TOKEN = re.compile(
    r"(?<!\d)(?:0?[1-9]|[12]\d|3[01])([./-])(?:0?[1-9]|1[0-2])\1\d{4}(?!\d)"
)
_DATE_TOKENS = (_ISO_DATE_TOKEN, _CLOCK_TOKEN, _CALENDAR_TOKEN, _CLOCK_AM_PM)
_CALENDAR_DATES = (_ISO_DATE_TOKEN, _CALENDAR_TOKEN)
# What groups a phone number's digits (``_PHONE``): up to three spaces, dots, dashes or brackets.
_GROUPING = re.compile(r"[\s.()-]{1,3}")
_DIGIT_BEFORE = re.compile(r"(?:\+|\d[\s.()-]{0,3})\Z")
# On a unit's right only a dash or a dot right before a digit carries its grouping on
# ("2026-11-29-12"). A space or a bracket starts something new: a count ("(12 attempts)",
# "12 people"), or a phone number of its own, which has its own ten digits (#307 review).
_DIGIT_AFTER = re.compile(r"[.-]\d")


def _date_end(pattern: re.Pattern[str], match: re.Match[str]) -> int:
    """Where ``match``'s calendar-date part ends: an ISO date's first ten characters (its clock
    suffix is a time), a day/month/year date's whole span, and -1 for a clock time."""
    if pattern is _ISO_DATE_TOKEN:
        return match.start() + len("2026-01-02")
    return match.end() if pattern is _CALENDAR_TOKEN else -1


def _without_dates(text: str) -> str:
    """``text`` with its dates and times blanked out, for the phone check. A date and a time
    joined only by a phone number's grouping are one unit ("29.11.2026 10:30", "29.11.2026
    (5.30 pm)"), but two dates never are: "1-2-2026-3-4-2026" is one run of twelve digits
    (#307 review). A unit is removed only when it stands alone: no digit within that grouping
    on its left, and none joined by a dash or a dot on its right (``_DIGIT_AFTER``). One that
    is part of a longer run of digit groups ("2026-11-29-12", "98765 2026-11-29") stays, so
    its digits count toward a phone number (#307 review); one whose only neighbour is on the
    right, past a colon, keeps just its digits after that colon. Two calendar dates that overlap
    share a digit group, so they are one longer run joined by a dash or a dot
    ("2026-01-02-2027" reads as an ISO date and a day/month/year one): it stays (#372). Only the
    date parts count: a day/month/year date that starts in an ISO date's clock suffix
    ("2026-01-02 10:30-12-2027") is a date after a time, as above (#438 review)."""
    spans = sorted(
        (*m.span(), _date_end(pattern, m))
        for pattern in _DATE_TOKENS
        for m in pattern.finditer(text)
    )
    units: list[list[int]] = []
    date_ends: list[int] = []  # where each unit's last calendar-date part ends; -1: none
    joined: list[bool] = []  # whether two of its calendar dates overlap: a longer run (#372)
    for start, end, date_end in spans:
        is_date = date_end != -1
        overlaps = bool(units) and start < units[-1][1]
        if units and (
            overlaps
            or start == units[-1][1]
            or (
                not (date_ends[-1] != -1 and is_date)
                and _GROUPING.fullmatch(text, units[-1][1], start)
            )
        ):
            units[-1][1] = max(units[-1][1], end)
            joined[-1] = joined[-1] or (is_date and start < date_ends[-1])
            date_ends[-1] = max(date_ends[-1], date_end)
        else:
            units.append([start, end])
            date_ends.append(date_end)
            joined.append(False)
    parts: list[str] = []
    last = 0
    for (start, end), run in zip(units, joined, strict=True):
        if run or _DIGIT_BEFORE.search(text, max(0, start - 4), start):
            continue  # part of a longer digit run: all its digits stay
        cut = end
        if _DIGIT_AFTER.match(text, end):
            # Digits on its right join only the unit's last group. A colon breaks a phone
            # number's grouping, so after "10:30" that group is "30", and the date and hour
            # before the colon stand apart ("29.11.2026 10:30-12", #307 review). Without a
            # colon the run goes through the whole unit, which stays.
            colon = text.rfind(":", start, end)
            if colon == -1:
                continue
            cut = colon + 1
        parts += [text[last:start], " "]
        last = cut
    parts.append(text[last:])
    return "".join(parts)


@dataclass(frozen=True, slots=True)
class Validation:
    passed: bool
    failures: tuple[str, ...] = field(default=())

    def as_json(self) -> dict[str, Any]:
        return {"passed": self.passed, "failures": list(self.failures)}


# ------------------------------------------------------------------------------ the payload


def _records(payload: Any) -> Iterator[Mapping[str, Any]]:
    """Every object in the payload that has a ``record_id``."""
    if isinstance(payload, Mapping):
        if "record_id" in payload:
            yield payload
        for value in payload.values():
            yield from _records(value)
    elif isinstance(payload, list | tuple):
        for item in payload:
            yield from _records(item)


def _numbers_in(value: Any) -> Iterator[Decimal]:
    if isinstance(value, bool):
        return
    if isinstance(value, int | float):
        yield Decimal(str(value))
    elif isinstance(value, str):
        for m in _NUMBER.finditer(take_moments(value)[1]):
            yield Decimal(m.group(2).replace(",", "") + (m.group(3) or ""))
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if key == "record_id":
                continue
            for number in _numbers_in(item):
                yield number
                if isinstance(key, str) and key.endswith("_paise"):
                    yield number / 100  # paise → rupees
                if isinstance(item, float) and 0 <= item <= 1:
                    yield number * 100  # fraction → percent
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _numbers_in(item)


def _strings_in(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if key != "record_id":
                yield from _strings_in(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _strings_in(item)


@dataclass(slots=True)
class _Facts:
    """What the cited records say: their numbers, dates and clock times."""

    numbers: set[Decimal] = field(default_factory=set)
    dates: set[date] = field(default_factory=set)
    times: set[str] = field(default_factory=set)


def _facts(payload: Mapping[str, Any], cited: set[str]) -> _Facts:
    facts = _Facts()
    for record in _records(payload):
        if str(record["record_id"]) not in cited:
            continue
        facts.numbers.update(_numbers_in(record))
        for text in _strings_in(record):
            moments, _ = take_moments(text)
            facts.dates.update(value for _, value in moments.dates if value is not None)
            for _, value in moments.times:
                # "18:10:05" may be written as "18:10"; an offset ("+00:00") only as itself.
                facts.times.update({value, value if value[0] in "+-" else value[:5]})
    return facts


def _read(text: str, cited: set[str]) -> tuple[Moments, list[tuple[str, Decimal]]]:
    """The dates and times ``text`` states, and its numbers. The cited ``record_id``s are left
    out: they are citations wherever they stand, and any other id still counts (#568)."""
    for record_id in cited:
        text = re.sub(rf"(?<![\w-]){re.escape(record_id)}(?![\w-])", " ", text)
    moments, rest = take_moments(text)
    numbers = [
        (m.group(0).strip(), Decimal(m.group(2).replace(",", "") + (m.group(3) or "")))
        for m in _NUMBER.finditer(rest)
    ]
    return moments, numbers


def _matches(written: Decimal, allowed: set[Decimal]) -> bool:
    """Equal at the precision the text shows: "4.2" matches 4.21, "4" matches 4.0."""
    exponent = written.as_tuple().exponent
    places = -exponent if isinstance(exponent, int) and exponent < 0 else 0
    quantum = Decimal(1).scaleb(-places)
    return any(a.quantize(quantum) == written for a in allowed)


# ------------------------------------------------------------------------------- the checks


def _text_of(parsed: BaseModel) -> list[str]:
    fields = ("finding", "summary", "description", "name")
    return [str(getattr(parsed, f)) for f in fields if hasattr(parsed, f)]


def _check_text(
    texts: Sequence[str], payload: Mapping[str, Any], cited: set[str], failures: list[str]
) -> None:
    facts = _facts(payload, cited)
    for text in texts:
        moments, numbers = _read(text, cited)
        for raw, number in numbers:
            if not _matches(number, facts.numbers):
                failures.append(f"number {raw!r} is not in the cited records")
        for raw, day in moments.dates:
            if day not in facts.dates:
                failures.append(f"date {raw!r} is not in the cited records")
        for raw, clock in moments.times:
            if clock not in facts.times:
                failures.append(f"time {raw!r} is not in the cited records")
        for pattern in DECISION_PATTERNS:
            if (m := pattern.search(text)) is not None:
                failures.append(f"decision language: {m.group(0)!r}")


def variant_text_issues(text: str) -> list[str]:
    """docs/15 §5 rule 6 for one question or option text: no link and no phone number. Also
    used for a reviewer's edit (#110)."""
    issues: list[str] = []
    if _URL.search(text):
        issues.append("contains a link")
    if _PHONE.search(_without_dates(text)):  # dates are not phone numbers (#322)
        issues.append("contains a phone number")
    return issues


def _check_variants(
    variants: QuestionVariants, payload: Mapping[str, Any], failures: list[str]
) -> None:
    source_keys = sorted(str(o["key"]) for o in payload.get("options", []))
    for v in variants.variants:
        if not v.text.strip():  # the schema refuses "", and this blank text too (#307 review)
            failures.append(f"{v.language}: the question is empty")
        if any(not o.text.strip() for o in v.options):  # an option's label too (#307 review)
            failures.append(f"{v.language}: an option's text is empty")
        if sorted(o.key for o in v.options) != source_keys:
            failures.append(f"{v.language}: option keys differ from the source's")
        for text in [v.text, *(o.text for o in v.options)]:
            failures.extend(f"{v.language}: {issue}" for issue in variant_text_issues(text))


def validate(purpose: Purpose, parsed: BaseModel | None, payload: Mapping[str, Any]) -> Validation:
    """Run every docs/15 §5 check for ``purpose`` against the request's payload."""
    if parsed is None:
        return Validation(False, ("no output",))
    schema = SCHEMAS[purpose]
    try:
        parsed = schema.model_validate(parsed.model_dump())
    except ValidationError as exc:
        return Validation(False, tuple(f"schema: {e['msg']}" for e in exc.errors()))
    failures: list[str] = []
    if isinstance(parsed, QuestionVariants):
        _check_variants(parsed, payload, failures)
        return Validation(not failures, tuple(failures))
    known = {str(r["record_id"]) for r in _records(payload)}
    cited = {str(c) for c in getattr(parsed, "citations", [])} or (
        {str(payload["record_id"])} if "record_id" in payload else set()
    )
    if purpose in (Purpose.EVIDENCE_NARRATIVE, Purpose.CASE_SUMMARY):
        if not getattr(parsed, "citations", None):
            failures.append("no citation")
        unknown = sorted(cited - known)
        if unknown:
            failures.append(f"cites records not in the payload: {unknown}")
    _check_text(_text_of(parsed), payload, cited & known, failures)
    return Validation(not failures, tuple(failures))
