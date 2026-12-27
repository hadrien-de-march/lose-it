"""One room post per job that turns red on the default branch, from the hourly ``--archive-tick`` (row n3b).

The rolling main-red issue names every red job, but an issue nobody opens tells nobody. After each archive this tick
reads the same record as the board's rows (``main_red_rows.tracked``) and posts to the first
``check_platform.room_listeners`` entry's room, addressed to that entry's member.

* The first tick ever posts ONE digest of the jobs already red, said as such.
* After it, one post per job that turned red, or ONE digest when more than :data:`DIGEST_OVER` did in the same tick.
* A job is told once per red. ``main-red.json`` in the board's state directory remembers the jobs told (``told``), each
  with its issue, the red's number in it (``episode``) and the last green the record listed for it. A job that left
  the record, that turned red again after a green, or that a newer issue holds, is a new red with its own post.

Nothing is swallowed: a failed post is not recorded (the next tick retries it) and the tick exits 1 naming the job; an
unreadable issue exits 2 and changes nothing; an unreadable state file stops the tick before any post (emptying it
would post every red again). Without a ``room_listeners`` entry or the workflow the watch is off, said on stderr. A
tick another tick holds the lock of defers with exit 75.

Guard tests: tests/test_check_platform/test_check_platform_main_red.py
"""

from __future__ import annotations

import fcntl
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from check_platform.context import parse_instant
from check_platform.main_red_rows import (
    ISSUES_JQ,
    Tracked,
    When,
    failures_text,
    first_shown,
    issues_path,
    last_green,
    later_merges,
    merges,
    not_installed,
    tracked,
)
from check_platform.programme_ping import EXIT_DEFERRED, GhRunner, PingError, room_poster, write_state
from check_platform.room_listener_config import RoomListener
from check_platform.rows import MeasureError

if TYPE_CHECKING:
    from main_red_state import Entry

STATE_NAME = "main-red.json"
LOCK_NAME = "main-red.lock"
SCHEMA = 1
DIGEST_OVER = 3
DIGEST_JOBS = 10
LINE_CHARS = 190  #: the room's readability lint refuses a line over 200 characters
Told = dict[str, dict[str, object]]
Post = Callable[[str], None]


@dataclass(frozen=True)
class Memory:
    """The state file: ``first`` until a tick has told what was already red."""

    first: bool
    told: Told


def _line(text: str) -> str:
    """One line of the post, cut to what the room takes; a job or test name cannot break it in two."""
    flat = " ".join(text.split())
    return flat if len(flat) <= LINE_CHARS else f"{flat[:LINE_CHARS - 1]}…"


def job_message(entry: Entry, issue: Tracked, when: When) -> str:
    """The post of one new red: a headline, then one short paragraph per point."""
    first = first_shown(entry)
    return "\n\n".join((_line(f"🔴 main is red: {entry.job}"), _line(f"Failing: {failures_text(entry)}"),
                        _line(f"Came with: {merges(first)}{later_merges(entry)}"),
                        f"⏱ {when(parse_instant(first.at))}", issue.url))


def digest(entries: Sequence[Entry], issue: Tracked, now: datetime, when: When, *, first: bool) -> str:
    """One post for several reds; ``first`` says they were red before the watch started."""
    what = "already red when this watch started" if first else "turned red"
    more = len(entries) - DIGEST_JOBS
    return "\n\n".join((f"🔴 main is red: {len(entries)} job(s) {what}",
                        *(_line(f"🔴 {entry.job}: {failures_text(entry, 1)}") for entry in entries[:DIGEST_JOBS]),
                        *([f"and {more} more, all in the issue"] if more > 0 else []), f"⏱ {when(now)}", issue.url))


def still_told(told: Mapping[str, Mapping[str, object]], issue: Tracked | None) -> Told:
    """The told jobs whose red has not ended since: the same red (``episode``) of the same issue, with no later green
    of the whole job. The greens say it alone for a job told before reds had a number, which it gets here; the record
    keeps a limited number of greens, so none listed says nothing. The workflow closes an issue only when no job is
    red, so a red in another issue is a new one whatever its record lists."""
    if issue is None:
        return {}
    reds = issue.ledger.entries
    return {job: {**entry, "episode": reds[job].episode} for job, entry in told.items()
            if job in reds and entry.get("issue") == issue.number
            and entry.get("episode", reds[job].episode) == reds[job].episode
            and last_green(issue, job) in ("", entry.get("green"))}


def tick(issue: Tracked | None, memory: Memory, now: datetime, post: Post,
         when: When) -> tuple[Memory, list[str], list[str]]:
    """(the new memory, the jobs told, the failed posts)."""
    kept = still_told(memory.told, issue)
    new = [entry for job, entry in sorted(issue.ledger.entries.items()) if job not in kept] if issue else []
    if issue is None or not new:
        return Memory(False, kept), [], []
    if memory.first or len(new) > DIGEST_OVER:
        batches = [(new, digest(new, issue, now, when, first=memory.first))]
    else:
        batches = [([entry], job_message(entry, issue, when)) for entry in new]
    sent: list[str] = []
    failures: list[str] = []
    for entries, text in batches:
        jobs = [entry.job for entry in entries]
        try:
            post(text)
        except PingError as exc:
            failures.append(f"{', '.join(jobs)}: {exc}")
            continue
        kept.update({entry.job: {"told_at": now.isoformat(), "issue": issue.number, "episode": entry.episode,
                                 "green": last_green(issue, entry.job)} for entry in entries})
        sent += jobs
    return Memory(memory.first and bool(failures), kept), sent, failures


def load_memory(path: Path) -> Memory:
    """The state file; none yet is the first tick, an unreadable one is a :class:`PingError`."""
    if not path.exists():
        return Memory(True, {})
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise PingError(f"{path}: unreadable main-red state ({exc}); repair it by hand, never empty it (every red job "
                        "would be posted again)") from exc
    told = raw.get("told") if isinstance(raw, dict) else None
    first = raw.get("first") if isinstance(raw, dict) else None
    if not isinstance(first, bool) or not isinstance(told, dict) or not all(isinstance(e, dict) for e in told.values()):
        raise PingError(f"{path}: expected `first` as a boolean and `told` as a map of jobs to objects, got "
                        f"{raw!r:.200}")
    return Memory(first, {str(job): dict(entry) for job, entry in told.items()})


def read_issue(runner: GhRunner, repo: str) -> Tracked | None:
    """The open rolling issue through the board's pinned account; a failure is a :class:`PingError`."""
    path = issues_path(repo)
    try:
        result = runner(["api", path, "--jq", ISSUES_JQ])
        if result.returncode:
            raise PingError(f"gh api {path} exited {result.returncode}: {result.stderr.strip()}")
        return tracked(json.loads(result.stdout), repo)
    except (MeasureError, ValueError, KeyError) as exc:
        raise PingError(f"gh api {path}: {type(exc).__name__}: {exc}") from exc


def _locked(path: Path, read: Callable[[], Tracked | None], now: datetime, post: Post, when: When) -> int:
    try:
        memory, issue = load_memory(path), read()
    except PingError as exc:
        print(f"main red watch FAILED: {exc}", file=sys.stderr)
        return 2
    kept, sent, failures = tick(issue, memory, now, post, when)
    write_state(path, {"schema": SCHEMA, "measured_at": now.isoformat(), "first": kept.first, "told": kept.told})
    lines = [*(f"main red posted: {job}" for job in sent), *(f"main red watch FAILED: {item}" for item in failures)]
    for line in lines:
        print(line, file=sys.stderr)
    return 1 if failures else 0


def run(state_dir: Path, read: Callable[[], Tracked | None], now: datetime, post: Post, when: When) -> int:
    """One tick under its own lock: 0 every red told, 1 a post failed, 2 an unreadable input, 75 busy."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / LOCK_NAME).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("main red watch deferred: another tick holds its lock", file=sys.stderr)
            return EXIT_DEFERRED
        return _locked(state_dir / STATE_NAME, read, now, post, when)


def board_tick(state_dir: Path, now: datetime, repo_root: Path, repo: str, listeners: Sequence[RoomListener],
               runner: GhRunner, when: When) -> int:
    """The archive tick's watch: off (0, said on stderr) without a room or the workflow, else :func:`run`."""
    off = not_installed(repo_root) or ("" if listeners else "no check_platform.room_listeners entry names a room")
    if off:
        print(f"main red watch off: {off}", file=sys.stderr)
        return 0
    poster, member = room_poster(listeners[0]), listeners[0].member
    return run(state_dir, lambda: read_issue(runner, repo), now, lambda text: poster(member, text), when)
