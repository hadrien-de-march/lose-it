"""The scheduled launchd jobs of this repository, found in ``~/Library/LaunchAgents`` (``scheduled_job/`` rows).

A job is this repository's when it starts in its checkout, or its program or an argument names a path under it. Its
period is the longest wait between two starts its plist allows. A job without a schedule (a loop launchd keeps alive)
and a one-shot dated by a ``Month`` have no period and are left out.
"""

from __future__ import annotations

import plistlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Final
from xml.parsers.expat import ExpatError

from check_platform.shared_checkout import listed

#: Two weeks hold every wait of a weekly schedule; a ``Day`` needs 28 years, where every date meets every weekday.
FIRST_DAY: Final = date(2001, 1, 1)
TWO_WEEKS: Final = 14
CALENDAR_DAYS: Final = (date(2029, 1, 1) - FIRST_DAY).days
#: What one unreadable plist can raise; ``ExpatError`` is the one of an XML file that does not parse.
PLIST_ERRORS: Final = (OSError, ValueError, TypeError, KeyError, AttributeError, plistlib.InvalidFileException,
                       ExpatError)


@dataclass(frozen=True)
class Job:
    label: str
    period: timedelta
    logs: tuple[Path, ...]
    plist: Path


def _minutes(entry: Mapping[str, int]) -> set[int]:
    """The minutes of a day one ``StartCalendarInterval`` entry fires at; a missing key means "every"."""
    hours = range(24) if "Hour" not in entry else (entry["Hour"],)
    minutes = range(60) if "Minute" not in entry else (entry["Minute"],)
    return {hour * 60 + minute for hour in hours for minute in minutes}


def _fires_on(entry: Mapping[str, int], day: date) -> bool:
    """Whether the entry fires on ``day``: with a ``Day`` and a ``Weekday``, on either (``man launchd.plist``)."""
    named = [day.day == entry["Day"]] if "Day" in entry else []
    named += [day.isoweekday() % 7 == entry["Weekday"] % 7] if "Weekday" in entry else []
    return any(named) or not named


def _longest_wait(entries: Sequence[Mapping[str, int]]) -> timedelta:
    """The longest wait between two starts, over real dates: a month without the ``Day`` is skipped, not shortened."""
    times = [(entry, _minutes(entry)) for entry in entries]
    longest = 0
    last: int | None = None
    for number in range(CALENDAR_DAYS if any("Day" in entry for entry in entries) else TWO_WEEKS):
        day = FIRST_DAY + timedelta(days=number)
        for minute in sorted(set().union(*(at for entry, at in times if _fires_on(entry, day)))):
            start = number * 1440 + minute
            longest, last = max(longest, start - (start if last is None else last)), start
    if not longest:
        raise ValueError(f"StartCalendarInterval names no date that comes back: {list(entries)}")
    return timedelta(minutes=longest)


def period_of(plist: Mapping[str, object]) -> timedelta | None:
    """The longest wait between two starts; None without a schedule."""
    raw = plist.get("StartCalendarInterval", [])
    entries = [raw] if isinstance(raw, dict) else raw
    if not isinstance(entries, list) or any("Month" in entry for entry in entries):
        return None
    if "StartInterval" in plist:
        return timedelta(seconds=int(str(plist["StartInterval"])))
    return _longest_wait(entries) if entries else None


def _ours(plist: Mapping[str, object], roots: Collection[Path]) -> bool:
    argv = plist.get("ProgramArguments")
    words = [str(plist.get("Program") or ""), *(str(word) for word in (argv if isinstance(argv, list) else []))]
    folder = str(plist.get("WorkingDirectory") or "")
    return any(folder == str(root) or f"{root}/" in f"{folder}/" or any(f"{root}/" in word for word in words)
               for root in roots)


def installed(folder: Path, roots: Collection[Path],
              periods: Mapping[str, timedelta]) -> tuple[list[Job], set[str], list[str]]:
    """(this repository's scheduled jobs, every installed label, one line per plist that cannot be read)."""
    jobs: list[Job] = []
    labels: set[str] = set()
    unread: list[str] = []
    for path in listed(folder, "*.plist"):
        label = path.name.removesuffix(".plist")
        try:
            plist = plistlib.loads(path.read_bytes())
            label = str(plist.get("Label") or label)  # launchd knows the job by it, not by the name of its file
            period = period_of(plist) if _ours(plist, roots) else None
        except PLIST_ERRORS as exc:
            unread.append(f"{path}: {type(exc).__name__}: {exc}")
            period = None
        known = label in labels  # launchd loads one job per label: a second file of it is no second job
        labels.add(label)
        if period and not known:
            logs = {str(plist[key]) for key in ("StandardOutPath", "StandardErrorPath") if plist.get(key)}
            jobs.append(Job(label, periods.get(label, period), tuple(Path(name) for name in sorted(logs)), path))
    return jobs, labels, unread
