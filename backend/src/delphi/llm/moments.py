"""The dates and clock times written in a text, for the numeric-fidelity check (docs/15 §5 rule 3,
#568): a narrative's dates and times must be the cited records' own, like its numbers.

Read as dates: ISO (``2026-11-20``), day-month-year in digits (``20.11.2026``, ``20/11/2026``)
and in English words (``20 November 2026``, ``Nov 20th, 2026``). Read as clock times: ``18:10``,
``18:10:05`` and ``6:10 pm``. An ISO time's UTC offset is read too, so a time moved to another
zone does not pass as the record's. Anything else (``20 November``, ``5.30 pm``) is left in the
text, where its digits are checked as numbers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH = (
    r"(?P<month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?"
)
_DAY = r"(?P<day>\d{1,2})(?:st|nd|rd|th)?"
_YEAR = r"(?P<year>\d{4})(?!\d)"
_TIME = r"(?P<time>\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?"
_NOON = 12

_ISO = re.compile(
    rf"(?<!\d)(?P<year>\d{{4}})-(?P<month>\d{{2}})-(?P<day>\d{{2}})(?!\d)"
    rf"(?:[T ]{_TIME}(?P<offset>Z|[+-]\d{{2}}:?\d{{2}})?(?!\d))?"
)
_DATES = (
    _ISO,
    re.compile(rf"(?<!\d)(?P<day>\d{{1,2}})([./-])(?P<month>\d{{1,2}})\2{_YEAR}"),
    re.compile(rf"(?<![\d.,]){_DAY}\s+(?:of\s+)?{_MONTH},?\s+{_YEAR}", re.IGNORECASE),
    re.compile(rf"\b{_MONTH}\s+{_DAY},?\s+{_YEAR}", re.IGNORECASE),
)
_CLOCK = re.compile(
    r"(?<![\d:])(?P<hour>\d{1,2}):(?P<rest>\d{2}(?::\d{2})?)(?![\d:])"
    r"(?:\s?(?P<half>[ap])\.?m\b\.?)?",
    re.IGNORECASE,
)


@dataclass(slots=True)
class Moments:
    """What a text says about when: each date and time as written, with its value (``None`` for
    one that does not exist, like ``2026-02-30``)."""

    dates: list[tuple[str, date | None]] = field(default_factory=list)
    times: list[tuple[str, str]] = field(default_factory=list)  # "18:10", "18:10:05", "+00:00"


def _date(match: re.Match[str]) -> date | None:
    month = match["month"]
    number = int(month) if month.isdigit() else _MONTHS.index(month[:3].lower()) + 1
    try:
        return date(int(match["year"]), number, int(match["day"]))
    except ValueError:
        return None


def _clock(match: re.Match[str]) -> str:
    hour = int(match["hour"])
    if match["half"] and 1 <= hour <= _NOON:
        hour = hour % _NOON + (_NOON if match["half"].lower() == "p" else 0)
    return f"{hour:02d}:{match['rest']}"


def take_moments(text: str) -> tuple[Moments, str]:
    """The dates and times in ``text``, and ``text`` without them."""
    found = Moments()

    def take_date(match: re.Match[str]) -> str:
        groups = match.groupdict()
        found.dates.append((match[0], _date(match)))
        if groups.get("time"):
            found.times.append((match[0], groups["time"]))
        if offset := groups.get("offset"):
            zone = "+00:00" if offset in ("Z", "z") else f"{offset[:3]}:{offset[-2:]}"
            found.times.append((match[0], zone))
        return " "

    def take_time(match: re.Match[str]) -> str:
        found.times.append((match[0], _clock(match)))
        return " "

    for pattern in _DATES:
        text = pattern.sub(take_date, text)
    return found, _CLOCK.sub(take_time, text)
