"""The scheduled launchd jobs of this repository, found in ``~/Library/LaunchAgents`` (``scheduled_job/`` rows).

A job is this repository's when it starts in its checkout, or its program or an argument names the checkout
(``cd <checkout> && ...``) or a path under it. Its period is the longest wait between two starts its plist allows. A job
without a schedule (a loop launchd keeps alive) and a one-shot dated by a ``Month`` have no period and are left out of
the ``scheduled_job/`` rows.
"""

from __future__ import annotations

import plistlib
import re
import shlex
from collections.abc import Collection, Iterator, Mapping, Sequence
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


#: ``-c``, ``-lc``: the next argument is the text of a shell command.
COMMAND_OPTION: Final = re.compile(r"-[a-z]*c")
QUOTING: Final = re.compile(r"[\\'\"]")
SHELLS: Final = frozenset({"sh", "bash", "zsh", "dash", "ksh"})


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


def _names(word: str, root: str) -> bool:
    """Whether ``word`` is the checkout's path, ends in ``=`` and it, or holds a path under it."""
    return word == root or word.endswith(f"={root}") or f"{root}/" in word


def _shell_texts(program: str, argv: Sequence[str]) -> list[str]:
    """The text of each command given to a shell: the argument after its ``-c``. Any word before it may be the shell,
    since ``env``, ``nice`` or ``caffeinate`` can come first."""
    return [text for at, text in enumerate(argv) if at and COMMAND_OPTION.fullmatch(argv[at - 1])
            and any(Path(word).name in SHELLS for word in (program, *argv[:at]))]


def _shell_words(text: str) -> Iterator[str]:
    """The words of ``text`` as a shell reads them. A quote that does not close raises ValueError where it is met."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split, lexer.commenters = True, ""
    return iter(lexer)


def _ours(plist: Mapping[str, object], roots: Collection[Path]) -> bool:
    """Whether the job is this repository's. An argument is compared as it is, since a path may hold a space. Only a
    shell command that holds the checkout's path in another form is read word by word; one that cannot be read to the
    word that settles it raises, and the caller names its file."""
    raw = plist.get("ProgramArguments")
    argv = [str(word) for word in (raw if isinstance(raw, list) else [])]
    program, names = str(plist.get("Program") or ""), [str(root) for root in roots]
    words = [program, str(plist.get("WorkingDirectory") or ""), *argv]
    if any(_names(word, name) for word in words for name in names):
        return True
    texts = [text for text in _shell_texts(program, argv)
             if any(name in text or QUOTING.sub("", name) in QUOTING.sub("", text) for name in names)]
    return any(_names(word, name) for text in texts for word in _shell_words(text) for name in names)


def own_labels(folder: Path, roots: Collection[Path]) -> tuple[set[str], list[str]]:
    """(the label of each job of this repository, scheduled or not, one line per plist that cannot be read)."""
    labels: set[str] = set()
    unread: list[str] = []
    for path in listed(folder, "*.plist"):
        try:
            plist = plistlib.loads(path.read_bytes())
            if _ours(plist, roots):
                labels.add(str(plist.get("Label") or path.name.removesuffix(".plist")))
        except PLIST_ERRORS as exc:
            unread.append(f"{path}: {type(exc).__name__}: {exc}")
    return labels, unread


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
