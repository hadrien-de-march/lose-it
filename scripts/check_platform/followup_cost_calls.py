"""What the calls made for each work folder used, read in the Claude transcripts of this machine.

A transcript line holds one content block of an API message, with the message's usage so far. So a message stands there
several times: it is one call, at its largest usage. A last line without its end is still being written: the next
reading takes it.

A call is made for the folder that its tool uses name BY PATH (a claim asks for a name and may be given another
folder). The paths looked for are the recorded ones themselves, compared as whole paths: ``slot-1`` is not ``slot-10``.
Not every call names its folder, hence the three :data:`READINGS`. A folder nobody pushed from is not in the list, so it
does not end the work of the one before it: that widens ``at most``, and ``measured`` when the first one is named again.
A folder whose path holds a space, a quote or another shell sign is not found, and its changes are named as unread.
"""

from __future__ import annotations

import json
import posixpath
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Final

#: At least: the calls that name the folder. Measured: also those between two calls that name the same one. At most:
#: every call until another folder is named. In the order they grow.
READINGS: Final = ("at least", "measured", "at most")
#: An absolute path inside a command or a file argument, up to a sign that ends a word.
_PATH: Final = re.compile(r"(?<![\w.~}-])/[^\s\"'`\\;|&<>(),=$*?\[\]{}:]+")
_HOME: Final = re.compile(r"(?<![\w/])(?:~|\$HOME|\$\{HOME\})(?=/)")
#: macOS shows these folders under two names.
_TWO_NAMES: Final = ("/private/tmp/", "/private/var/")
#: How many unread records of one file its line on the log names before it counts the rest, and how much of each cause.
NAMED: Final = 12
CAUSE_CHARS: Final = 200
#: The share of the weekly limit, in %, of one API message.
Price = Callable[[dict[str, object]], float]


def log_unread(where: Path, causes: Sequence[str]) -> None:
    """Say on the board's log (its error output) which records of a file could not be read, and why. The row only counts
    them: the path of a transcript or a request names a session or a work folder."""
    if causes:
        more = f"; and {len(causes) - NAMED} more" if len(causes) > NAMED else ""
        told = "; ".join(cause[:CAUSE_CHARS] for cause in causes[:NAMED])
        print(f"check-platform: the follow-up cost leaves out {len(causes)} record(s) of {where}: {told}{more}",
              file=sys.stderr)


def folder_key(path: str) -> str:
    """One name for one folder: ``/tmp/x`` and ``/private/tmp/x``, and any case of the letters, are the same."""
    key = "/" + posixpath.normpath(path).casefold().lstrip("/")  # normpath keeps two leading slashes
    return key.removeprefix("/private") if key.startswith(_TWO_NAMES) else key


class Folders:
    """The recorded work folders, looked up by the paths a tool use names."""

    def __init__(self, keys: Iterable[str], home: Path) -> None:
        self._keys, self._home = frozenset(keys), str(home)
        self._known: dict[str, str | None] = {}

    def _of(self, path: str) -> str | None:
        """The recorded folder that *path* is, or lies in; the innermost one when they nest."""
        key = folder_key(path)
        while len(key) > 1 and key not in self._keys:
            key = posixpath.dirname(key)
        return key if key in self._keys else None

    def named(self, value: object) -> Iterator[str]:
        """Each recorded folder that the texts of a tool's input name, in their order."""
        if isinstance(value, str):
            for path in _PATH.findall(_HOME.sub(lambda _found: self._home, value)):
                if path not in self._known:
                    self._known[path] = self._of(path.rstrip("."))
                if (key := self._known[path]) is not None:
                    yield key
        elif isinstance(value, dict | list):
            for part in value.values() if isinstance(value, dict) else value:
                yield from self.named(part)


@dataclass
class Call:
    """One API message: its instant, the folders its tool uses name and its share of the weekly limit."""

    at: str
    folders: list[str] = field(default_factory=list)
    percent: float = 0.0


def _inputs(content: object) -> list[object]:
    parts = content if isinstance(content, list) else []
    return [part.get("input") for part in parts if isinstance(part, dict) and part.get("type") == "tool_use"]


def read_calls(path: Path, since: str, folders: Folders, price: Price) -> tuple[list[Call], int]:
    """The calls of a transcript since *since* in time order, and how many of its lines could not be read."""
    calls: dict[str, Call] = {}
    unread: list[str] = []
    with path.open("rb") as lines:
        for number, line in enumerate(lines, start=1):
            if b'"usage"' not in line or b'"assistant"' not in line or not line.endswith(b"\n"):
                continue
            try:
                row = json.loads(line)
                if row["type"] != "assistant" or row["timestamp"] < since:
                    continue
                message = row["message"]
                call = calls.setdefault(str(message["id"]), Call(str(row["timestamp"])))
                call.percent = max(call.percent, price(message))
                call.folders += folders.named(_inputs(message.get("content")))
            except (AttributeError, KeyError, TypeError, ValueError) as exc:  # why: the log names it
                unread.append(f"line {number}: {type(exc).__name__}: {exc}")
    log_unread(path, unread)
    return sorted(calls.values(), key=lambda call: call.at), len(unread)


def spent(calls: Sequence[Call]) -> Iterator[tuple[int, str, str, float]]:
    """``(how many readings count it, folder, instant, percent)`` of each call, from the first that names a folder on:
    3 for one that names it, 2 for one between two calls that name the same one, 1 for the others."""
    following, ahead = [""] * len(calls), ""
    for index in range(len(calls) - 1, -1, -1):
        ahead = calls[index].folders[0] if calls[index].folders else ahead
        following[index] = ahead
    last = ""
    for call, after in zip(calls, following, strict=True):
        last = call.folders[-1] if call.folders else last
        if last:
            yield 3 if call.folders else 2 if after == last else 1, last, call.at, call.percent


def transcripts(home: Path, since: datetime) -> list[Path]:
    """The transcripts of main sessions and helpers written to since *since*, whatever their project: a session of
    another repository may repair this one."""
    found = []
    for path in sorted((home / ".claude" / "projects").glob("**/*.jsonl")):
        try:
            if path.stat().st_mtime >= since.timestamp():
                found.append(path)
        except FileNotFoundError:  # why: deleted between the listing and this line: there is nothing left to read
            continue
    return found
