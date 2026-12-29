"""This machine's copy of the review records, so that a look reads only what is new (docs/session-review.md).

A status on GitHub is never changed or deleted and the newest comes first, so each new one moves every page.
``kept_pages`` reads from the first page to one that holds a status it knows, and takes what is older from the copy. The
copy only saves calls: one that is damaged, of another version, not this user's alone, or that the pages just read
contradict is dropped, the whole list is read, and a new copy is written. The review job does not load this module: it
reads GitHub alone.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict

from session_review_github import PER_PAGE, Api, one_page
from session_review_lent import DAYS_READ
from session_review_run import root, write_atomic

FOLDER, VERSION = "records", 1
#: Two statuses written at once may show in either order, so a look goes back to one that is this much older than the
#: newest kept one: what came in late above it is read again.
SETTLED_SECONDS = 120
#: A copy that got nothing new for this many days is removed: a usual look goes back ``DAYS_READ`` days.
KEEP_DAYS = DAYS_READ + 1
_LIST = re.compile(r"repos/([^/]+)/([^/]+)/commits/([0-9a-f]{40})/statuses")
#: The name of a copy, and of the piece of one that ``write_atomic`` left behind when it was stopped.
_COPY = re.compile(r"[0-9a-f]{40}\.json|\.[0-9a-f]{40}\.json\..+")
#: Statuses by their id, each with only what a record is made of.
Rows = Dict[int, Dict[str, object]]


def _at(row: dict[str, object]) -> float:
    return datetime.strptime(str(row["created_at"]), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def _rows(items: list[dict[str, object]]) -> Rows:
    rows: Rows = {}
    for item in items:
        creator, number = item.get("creator"), int(str(item["id"]))
        rows[number] = {"id": number, "context": item.get("context"), "description": item.get("description"),
                        "created_at": item.get("created_at"),
                        "creator": {"login": creator.get("login") if isinstance(creator, dict) else None}}
    return rows


def _file(path: str) -> Path:
    named = _LIST.fullmatch(path)
    if not named:
        raise ValueError(f"{path} is not the list of one commit's statuses")
    return root() / FOLDER / f"{named[1]}+{named[2]}" / f"{named[3]}.json"


def _drop(file: Path, why: object) -> None:
    print(f"session-review: WARNING the copy {file} is not used, GitHub's whole list is: {why}", file=sys.stderr)


def _known_id(kept: Rows) -> int:
    """The newest status that is settled, 0 for none: a look that reaches it has seen everything newer."""
    edge = _at(kept[max(kept)]) - SETTLED_SECONDS if kept else 0.0
    return max((number for number, row in kept.items() if _at(row) <= edge), default=0)


def _load(file: Path, path: str) -> tuple[Rows, int]:
    """The copy and the status a look has to reach; nothing and 0 when there is none that can be used."""
    try:
        with open(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as held:
            facts = os.fstat(held.fileno())
            if not stat.S_ISREG(facts.st_mode) or facts.st_uid != os.getuid() or facts.st_mode & 0o077:
                raise ValueError("it is not a file of this user alone")
            checksum, _, text = held.read().partition(b"\n")
        if hashlib.sha256(text).hexdigest().encode() != checksum:
            raise ValueError("its checksum does not fit")
        document = json.loads(text)
        if (document["version"], document["path"]) != (VERSION, path):
            raise ValueError("it is of another version or another list")
        kept = _rows(document["rows"])
        return kept, _known_id(kept)
    except FileNotFoundError:
        return {}, 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        _drop(file, error)
        return {}, 0


def _expire(folder: Path) -> None:
    """Remove the copies in one repository's folder that got nothing new for long: through no link, and nothing else."""
    if not stat.S_ISDIR(folder.lstat().st_mode):
        return
    for old in folder.iterdir():
        with suppress(FileNotFoundError):  # why: another command removed it a moment ago
            facts = old.lstat()
            ours = _COPY.fullmatch(old.name) and stat.S_ISREG(facts.st_mode)
            if ours and time.time() - facts.st_mtime > KEEP_DAYS * 86400:
                old.unlink()


def drop_copies(repo: str) -> None:
    """Remove this machine's copies of one repository's lists: the next look reads GitHub alone."""
    folder = root() / FOLDER / repo.replace("/", "+")
    if folder.is_dir() and not folder.is_symlink():
        for file in folder.iterdir():
            if _COPY.fullmatch(file.name):
                file.unlink(missing_ok=True)


def _save(file: Path, path: str, rows: Rows) -> None:
    """The whole copy or none; of two commands at once the last one stands, and each wrote a complete list."""
    text = json.dumps({"version": VERSION, "path": path, "rows": list(rows.values())}, separators=(",", ":")).encode()
    base = root() / FOLDER
    try:
        for folder in (root(), base, file.parent):
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_atomic(file, hashlib.sha256(text).hexdigest().encode() + b"\n" + text)
        for folder in base.iterdir():
            _expire(folder)
    except OSError as error:
        print(f"session-review: WARNING no copy of the records is kept in {base}: {error}", file=sys.stderr)


def _look(api: Api, path: str, file: Path) -> tuple[Rows, Rows]:
    """The whole list, and the copy it began with."""
    kept, goal = _load(file, path)
    found: Rows = {}
    page, dropped = 1, False
    while True:
        items = one_page(api, path, page)
        rows = _rows(items)
        fresh = [number for number in rows if number not in found]  # a new status moves old ones to the next page
        if goal and (list(rows) != sorted(rows, reverse=True) or (found and fresh and fresh[0] > min(found))):
            _drop(file, "GitHub's list is not in the order of its ids")
            goal, dropped = 0, True
        found.update(rows)
        if len(items) < PER_PAGE:
            wrong = sum(found.get(number) != row for number, row in kept.items())
            if wrong and not dropped:
                _drop(file, f"{wrong} of its {len(kept)} statuses are missing or different there")
            return found, kept
        if goal in found:
            low = min(found)
            if all(found.get(number) == row for number, row in kept.items() if number >= low):
                return {**found, **{number: row for number, row in kept.items() if number < low}}, kept
            _drop(file, "GitHub's list holds something else")
            goal, dropped = 0, True
        page += 1


def kept_pages(api: Api, path: str) -> list[dict[str, object]]:
    """``pages`` for the statuses of one commit, with the older ones from this machine's copy."""
    file = _file(path)
    found, kept = _look(api, path, file)
    if found != kept:
        _save(file, path, found)
    return list(found.values())
