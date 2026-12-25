"""The queue on this host: its lock, its ledger, the prompt files and the last tick's state.

The ledger is written before the prompt files it names, and a tick writes again a waiting batch's prompt that is
missing: an interrupt leaves a named, missing file for the next tick, never a prompt the ledger does not know.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from issue_flow.steps import single_instance

from . import decide
from .decide import Queued
from .model import DrainError

STATE_DIR_ENV: Final = "HSTACK_FOLLOWUP_DRAIN_STATE_DIR"
LEDGER: Final = "queued.json"
#: The sections a partial pickup left, in the ledger's format.
RESERVED: Final = "reserved.json"
STATE: Final = "last_tick.json"
LOCK: Final = ".queue.lock"
PROMPTS: Final = "prompts"
#: UNVALIDATED: a tick reads GitHub under the lock, about a minute; another command waits this long for it.
LOCK_WAIT_S: Final = 180.0


@dataclass(frozen=True)
class Writes:
    """One tick's changes: the entries that leave, the prompts to write, the whole ledger and the reservations."""

    gone: tuple[tuple[Queued, str], ...]
    prompts: tuple[tuple[Queued, str], ...]
    ledger: tuple[Queued, ...]
    reserved: tuple[Queued, ...] = ()


def state_dir(repo: str, home: Path) -> Path:
    override = os.environ.get(STATE_DIR_ENV, "").strip()
    return (Path(override) if override else home / ".hstack" / "followup-drain") / repo.replace("/", "--")


@contextmanager
def locked(root: Path, wait_s: float = LOCK_WAIT_S) -> Iterator[None]:
    """One writer of the queue at a time; the kernel frees the lock when its holder dies."""
    deadline = time.monotonic() + wait_s
    while True:
        with single_instance(root / LOCK) as held:
            if held:
                yield
                return
        if time.monotonic() >= deadline:
            raise DrainError(f"another run still holds {root / LOCK} after {wait_s:g} s; `lsof` on it names that run")
        time.sleep(0.5)


def write_text(path: Path, text: str) -> None:
    """The whole file or no change: written beside it, then moved over it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, value: object) -> None:
    write_text(path, json.dumps(value, indent=1) + "\n")


def prompt_path(root: Path, batch_id: str, now: datetime) -> Path:
    return root / PROMPTS / f"{now:%Y%m%dT%H%M%SZ}-{batch_id}.md"


def _owned(entry: Queued, root: Path) -> Path:
    """The prompt file an entry names, proven to sit in the queue's own folder: nothing else is ever removed."""
    path = Path(entry.prompt)
    if path.resolve().parent != (root / PROMPTS).resolve():
        raise DrainError(f"queue ledger {root / LEDGER}: batch {entry.batch_id} names {path}, outside "
                         f"{root / PROMPTS}: no file is removed there; correct or drop that entry")
    return path


def apply(writes: Writes, root: Path) -> None:
    drop = [_owned(entry, root) for entry, _why in writes.gone]
    write_json(root / RESERVED, decide.document(writes.reserved))
    write_json(root / LEDGER, decide.document(writes.ledger))
    for entry, text in writes.prompts:
        write_text(_owned(entry, root), text)
    for path in drop:
        path.unlink(missing_ok=True)


def _change(root: Path, batch_id: str, change: Callable[[Queued], Queued]) -> Queued:
    with locked(root):
        entries = decide.load(root / LEDGER)
        found = next((entry for entry in entries if entry.batch_id == batch_id), None)
        if found is None:
            raise DrainError(f"batch {batch_id} is not in the queue {root / LEDGER}: it was picked up, closed or never "
                             "queued")
        changed = change(found)
        write_json(root / LEDGER, decide.document([changed if entry is found else entry for entry in entries]))
    return changed


class TakenError(DrainError):
    """Another builder took the batch first."""


def take(root: Path, batch_id: str, who: str, now: datetime, hold: timedelta) -> Queued:
    """Give the batch to *who*. Two builders cannot both have it; taking one's own batch again changes nothing. A take
    *hold* old or older has ended, also when no pass has released it yet."""
    def change(listed: Queued) -> Queued:
        entry = decide.released(listed, now, hold)
        if entry.taken_by and entry.taken_by != who:
            raise TakenError(f"batch {batch_id} was taken by {entry.taken_by} at {entry.taken_at}; stop here")
        return entry if entry.taken_by else replace(entry, taken_by=who, taken_at=now)

    return _change(root, batch_id, change)


def give_back(root: Path, batch_id: str, who: str) -> Queued:
    """The batch waits again; only who took it may give it back."""
    def change(entry: Queued) -> Queued:
        if entry.taken_by != who:
            raise TakenError(f"batch {batch_id} is taken by {entry.taken_by or 'nobody'}, not by {who}")
        return replace(entry, taken_by="", taken_at=None)

    return _change(root, batch_id, change)


def write_state(root: Path, at: datetime, code: int, outcome: str, running: int | None,
                queue: Sequence[Queued] | None) -> None:
    """The last tick as the board reads it; ``None`` is a figure it could not read, never a zero."""
    write_json(root / STATE, {"at": at.isoformat(), "exit": code, "outcome": outcome, "in_flight": running,
                              "queue": None if queue is None else decide.document(queue)})


def write_failure(root: Path, at: datetime, error: str) -> None:
    queue: list[Queued] | None = None
    try:
        queue = decide.load(root / LEDGER)
    except DrainError as exc:
        error = error if str(exc) in error else f"{error}; and {exc}"
    write_state(root, at, 1, error, None, queue)
