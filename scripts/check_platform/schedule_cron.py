"""The longest gap between two fires of a GitHub ``schedule`` cron (programme loseit-reference-2026-12, row a34).

``schedule_cadence`` grades each scheduled workflow against its OWN cron, so it needs the cron's interval. A cron
that fires unevenly (``0 9 * * 1-5``: five fires, then a 66 h weekend) is judged by its WORST gap, because a run
is never owed sooner than the next fire. Standard library only; a malformed cron raises :class:`CronError` naming
the expression, never a default interval.

The gap is measured over one fixed leap year (2024), so a monthly, yearly or 29 February cron is covered; a cron
with fewer than two fires in that year reads as one year. Day-of-month and day-of-week follow POSIX: both
restricted means either may match.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Final

MINUTES_PER_DAY: Final = 1440
#: A leap year, so ``0 0 29 2 *`` has a fire in the measured window.
WINDOW_START: Final = date(2024, 1, 1)
WINDOW_DAYS: Final = 366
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


def _matching_days(cron: str, dom: tuple[set[int], bool], month: set[int], dow: tuple[set[int], bool]) -> list[int]:
    days: list[int] = []
    for offset in range(WINDOW_DAYS):
        day = WINDOW_START + timedelta(days=offset)
        if day.month not in month:
            continue
        by_dom, by_dow = day.day in dom[0], (day.isoweekday() % 7) in dow[0]
        if (by_dom or by_dow) if dom[1] and dow[1] else (by_dom and by_dow):
            days.append(offset)
    return days


def max_gap(cron: str) -> timedelta:
    """The longest time between two consecutive fires of ``cron`` (five fields, UTC)."""
    fields = cron.split()
    if len(fields) != 5:
        raise CronError(f"cron {cron!r}: expected 5 fields (minute hour day-of-month month day-of-week)")
    minute, hour = _field(fields[0], "minute", cron)[0], _field(fields[1], "hour", cron)[0]
    dom, month = _field(fields[2], "dom", cron), _field(fields[3], "month", cron)[0]
    dow = _field(fields[4], "dow", cron)
    slots = sorted(h * 60 + m for h in hour for m in minute)
    days = _matching_days(cron, dom, month, dow)
    if not days or (len(days) * len(slots)) < 2:
        return timedelta(days=WINDOW_DAYS)
    gaps = [b - a for a, b in zip(slots, slots[1:], strict=False)] if len(slots) > 1 else []
    gaps += [(later - earlier) * MINUTES_PER_DAY + slots[0] - slots[-1] for earlier, later in zip(days, days[1:])]
    return timedelta(minutes=max(gaps)) if gaps else timedelta(days=WINDOW_DAYS)
