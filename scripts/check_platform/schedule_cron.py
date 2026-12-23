"""The longest gap between two fires of a GitHub ``schedule`` cron (programme loseit-reference-2026-12, row a34).

``schedule_cadence`` grades each scheduled workflow against its OWN cron, so it needs the cron's interval. A cron
that fires unevenly (``0 9 * * 1-5``: five fires, then a 66 h weekend) is judged by its WORST gap, because a run
is never owed sooner than the next fire. Standard library only; a malformed cron raises :class:`CronError` naming
the expression, never a default interval.

The gap is measured over one whole Gregorian cycle (400 years, after which dates and weekdays repeat), its closing
boundary included, so a seasonal cron counts the months it skips and a 29 February one the 8 years around a century
that is no leap year. A cron no calendar day matches (30 February) is refused. Day-of-month and day-of-week follow
POSIX: both restricted means either may match.
"""

from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta
from functools import cache
from typing import Final

MINUTES_PER_DAY: Final = 1440
#: Any 400 consecutive years hold the whole calendar: 146,097 days, a whole number of weeks.
CYCLE_YEARS: Final = range(2000, 2400)
CYCLE_DAYS: Final = 146_097
_NAMES: Final = {
    "month": {name: index + 1 for index, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))},
    "dow": {name: index for index, name in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))},
}
_RANGES: Final = {"minute": (0, 59), "hour": (0, 23), "dom": (1, 31), "month": (1, 12), "dow": (0, 7)}


class CronError(ValueError):
    """A cron expression this module cannot read."""


def _number(text: str, field: str, cron: str) -> int:
    names = _NAMES.get(field, {})
    if text.lower() in names:
        return names[text.lower()]
    if not text.isdigit():
        raise CronError(f"cron {cron!r}: {field} value {text!r} is not a number or a name")
    return int(text)


def _part(part: str, field: str, cron: str) -> set[int]:
    low, high = _RANGES[field]
    span, _, step_text = part.partition("/")
    step = int(step_text) if step_text.isdigit() and int(step_text) > 0 else 1
    if step_text and not (step_text.isdigit() and int(step_text) > 0):
        raise CronError(f"cron {cron!r}: {field} step {step_text!r} is not a positive number")
    if span == "*":
        start, end = low, high
    elif "-" in span:
        first, _, last = span.partition("-")
        start, end = _number(first, field, cron), _number(last, field, cron)
    else:
        start = _number(span, field, cron)
        end = high if step_text else start
    if not low <= start <= end <= high:
        raise CronError(f"cron {cron!r}: {field} {part!r} is outside {low}-{high}")
    return set(range(start, end + 1, step))


def _field(text: str, field: str, cron: str) -> tuple[set[int], bool]:
    """The values a field allows, and whether it restricts anything (``*`` or ``*/n`` over the full range: no)."""
    values: set[int] = set()
    for part in text.split(","):
        values |= _part(part, field, cron)
    if field == "dow":
        values = {value % 7 for value in values}
    low, high = _RANGES[field]
    full = set(range(low, high + 1)) if field != "dow" else set(range(7))
    return values, text.split("/", 1)[0] != "*" and values != full


@cache
def _widest_day_gap(dom: frozenset[int], months: frozenset[int], dow: frozenset[int], either: bool) -> int:
    """The most days between two consecutive matching days of the cycle; 0 when no day matches. ``either``: a day
    matches on its day of month OR its weekday (both fields restricted). Cached: most crons share one day pattern."""
    days: list[int] = []
    for year in CYCLE_YEARS:
        for month in sorted(months):
            before = date(year, month, 1).toordinal() - 1
            for day in range(1, monthrange(year, month)[1] + 1):
                by_dom, by_dow = day in dom, (before + day) % 7 in dow  # ordinal 1 was a Monday
                if (by_dom or by_dow) if either else (by_dom and by_dow):
                    days.append(before + day)
    following = [*days[1:], *(day + CYCLE_DAYS for day in days[:1])]
    return max((later - earlier for earlier, later in zip(days, following, strict=True)), default=0)


def max_gap(cron: str) -> timedelta:
    """The longest time between two consecutive fires of ``cron`` (five fields, UTC)."""
    fields = cron.split()
    if len(fields) != 5:
        raise CronError(f"cron {cron!r}: expected 5 fields (minute hour day-of-month month day-of-week)")
    minute, hour = _field(fields[0], "minute", cron)[0], _field(fields[1], "hour", cron)[0]
    dom, month = _field(fields[2], "dom", cron), _field(fields[3], "month", cron)[0]
    dow = _field(fields[4], "dow", cron)
    slots = sorted(h * 60 + m for h in hour for m in minute)
    days = _widest_day_gap(frozenset(dom[0]), frozenset(month), frozenset(dow[0]), dom[1] and dow[1])
    if not days:
        raise CronError(f"cron {cron!r}: no calendar day matches, so it never fires")
    within_a_day = [later - earlier for earlier, later in zip(slots, slots[1:], strict=False)]
    return timedelta(minutes=max([days * MINUTES_PER_DAY + slots[0] - slots[-1], *within_a_day]))
