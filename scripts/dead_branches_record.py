"""The record files of ``dead_branches.py``, which a deleted branch comes back from, and the lock of one run."""

from __future__ import annotations

import fcntl
import json
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from check_platform.rows import MeasureError

#: What ``updateRefs`` reads as "no such ref": the tip after a delete, and the tip before a branch is made again.
NO_REF: Final = "0" * 40
COMMIT: Final = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class Branch:
    """One branch that may go: its tip, and the closed pull requests whose head that tip is (none: it is merged)."""

    branch: str
    tip: str
    pulls: tuple[int, ...]


class Record:
    """The file a deleted branch comes back from: one JSON line per branch, on disk before the branch goes."""

    def __init__(self, path: Path, header: Mapping[str, object]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._file = path.open("x", encoding="utf-8")
        self.add([header])

    def add(self, lines: Sequence[Mapping[str, object]]) -> None:
        self._file.write("".join(json.dumps(line) + "\n" for line in lines))
        self._file.flush()
        os.fsync(self._file.fileno())


def _entries(path: Path) -> list[tuple[int, dict[str, object]]]:
    """Every whole line with its number. A last line cut short by a crash is skipped: its branch was not deleted."""
    found = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(keepends=True), start=1):
        if not line.endswith("\n"):
            print(f"{path}:{number} is cut short and skipped: nothing is deleted before its line is whole")
            continue
        try:
            entry = json.loads(line)
        except ValueError as exc:
            raise MeasureError(f"read {path}", f"line {number} is not a record line ({exc!r})") from exc
        if not isinstance(entry, dict):
            raise MeasureError(f"read {path}", f"line {number} is not a record line (a JSON {type(entry).__name__})")
        found.append((number, entry))
    return found


def _branch(entry: Mapping[str, object]) -> Branch:
    tip, pulls = entry["tip"], entry["pulls"]
    if not isinstance(tip, str) or not COMMIT.fullmatch(tip) or tip == NO_REF:
        raise ValueError(f"{tip!r} is not a commit id")
    if not isinstance(pulls, list):
        raise ValueError(f"{pulls!r} is not a list of pull requests")
    return Branch(str(entry["branch"]), tip, tuple(int(number) for number in pulls))


def read_record(path: Path, made_under: tuple[str, str] | None = None) -> list[Branch]:
    """The branches a record names, each with a tip that is a commit id and nothing else.

    With ``made_under``, a repository and a decision, a record of another one is refused. The file is read once, so the
    branches given back stand under the header that was judged.
    """
    entries = _entries(path)
    if made_under is not None:
        _require_made_under(path, entries, *made_under)
    found = []
    for number, entry in entries:
        if "branch" not in entry:
            continue
        try:
            found.append(_branch(entry))
        except (ValueError, KeyError, TypeError) as exc:
            raise MeasureError(f"read {path}", f"line {number} is not a record line ({exc!r})") from exc
    return found


def _require_made_under(path: Path, entries: Sequence[tuple[int, Mapping[str, object]]], repo: str,
                        decision: str) -> None:
    """Refuse to make a record's branches again under another yes than the one they were deleted under."""
    header = entries[0][1] if entries else {}
    if (header.get("repo"), header.get("decided")) != (repo, decision):
        raise MeasureError(f"read {path}", f"it was made in {header.get('repo')} under {header.get('decided')}, not in "
                           f"{repo} under {decision}: --decided must be the address of its own decision")


@contextmanager
def only_run(folder: Path, name: str) -> Iterator[None]:
    """Hold ``folder`` for one whole ``--apply`` run; a second one is refused at once and told the first one's ``name``.

    The system frees the lock when the process ends, however it ends, so a killed run never blocks the next.
    """
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "run.lock").open("a+", encoding="utf-8") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            held.seek(0)
            raise MeasureError(f"lock {folder / 'run.lock'}", "another run holds it: "
                               f"{held.read().strip() or 'just started'}. This one changed nothing; start it again "
                               "when that one has ended") from exc
        held.truncate(0)
        held.write(f"{name}\n")
        held.flush()
        yield
