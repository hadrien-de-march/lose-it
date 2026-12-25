#!/usr/bin/env python3
"""Was a merged PR's worktree ACTIVE within the reap grace? Read by gc-merged-pr-worktrees.sh (gc_worktree_activity.sh).

Downstream incident (2026-12-18): the disk self-heal's merged-PR reap removed a worktree three minutes after its PR
merged, while the agent was still working in it on its next PR. Its claim was already released and no process sat
in the tree (an agent between two tool calls holds none), and its HEAD was still the merged head, so every existing
veto read it as free. This reader adds the missing signal: a tree is KEPT when, within the last N minutes,

  1. a file or directory in the working tree changed (newest mtime; the walk stops at the first recent entry and
     never enters a ``.git/objects`` directory);
  2. its git index, HEAD, HEAD reflog, ORIG_HEAD or FETCH_HEAD changed;
  3. the worktree event log (``worktree_events.py``) records a ``release`` or ``reap`` of that path.

Doubt never deletes: an entry, a git file or the event log that cannot be read answers ``unprovable``, which keeps
the tree. A tree with no recorded release is judged by rules 1 and 2 alone.

    gc_recent_activity.py grace --config <main checkout>/.hstack.yaml   # prints the grace in minutes
    gc_recent_activity.py check --path <worktree> --grace-minutes N  # clear | recent <why> | unprovable <why>
    gc_recent_activity.py read-limit --config <main checkout>/.hstack.yaml   # prints the read limit in seconds

The grace is ``worktrees.reap_grace_minutes`` of the main checkout's ``.hstack.yaml`` (default 30; 0 turns the
guard off). ``worktrees.gc_read_limit_seconds`` (default 120) is the most one read inside a worktree may run
(gc_worktree_read_bound.sh). A malformed value is refused with exit 2, naming the file and the value: never a
silent default.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO, NamedTuple

GRACE_BLOCK = "worktrees"
GRACE_KEY = "reap_grace_minutes"
DEFAULT_GRACE_MINUTES = 30
#: Nine digits at most: the shell compares the grace as an integer, and bash's arithmetic stops at 2**63 - 1.
MAX_GRACE_MINUTES = 999_999_999
READ_LIMIT_KEY = "gc_read_limit_seconds"
DEFAULT_READ_LIMIT_SECONDS = 120
#: Five digits at most (gc_worktree_read_bound.sh GC_READ_LIMIT_PATTERN): over a day is no limit any more.
MAX_READ_LIMIT_SECONDS = 99_999
#: The git files a commit, checkout, reset, fetch or ``git add`` rewrites (rule 2).
GIT_FILES = ("index", "HEAD", "logs/HEAD", "ORIG_HEAD", "FETCH_HEAD")
#: Event log lines are appended in time order by concurrent writers; stop reading this far before the window.
LOG_ORDER_SLACK_SECONDS = 3600
LOG_CHUNK_BYTES = 65536
RELEASE_EVENTS = ("release", "reap")
EVENTS_LOG_ENV = "HSTACK_WORKTREE_EVENTS_LOG"
DEFAULT_EVENTS_LOG = Path.home() / ".hstack" / "worktree-claim" / "events.jsonl"


class Unprovable(Exception):
    """The tree's last activity could not be read, so it must be kept."""


class GraceConfigError(Exception):
    """A ``worktrees`` knob of the sweep is present but not a whole number in its range."""


class Knob(NamedTuple):
    """One whole-number key of the ``worktrees`` block; *wanted* words its unit and its range."""

    key: str
    default: int
    low: int
    high: int
    wanted: str


GRACE = Knob(GRACE_KEY, DEFAULT_GRACE_MINUTES, 0, MAX_GRACE_MINUTES,
             f"minutes from 0 (off) to {MAX_GRACE_MINUTES}")
READ_LIMIT = Knob(READ_LIMIT_KEY, DEFAULT_READ_LIMIT_SECONDS, 1, MAX_READ_LIMIT_SECONDS,
                  f"seconds from 1 to {MAX_READ_LIMIT_SECONDS}")


def read_grace(config: Path) -> int:
    """The reap grace of *config*, in minutes."""
    return read_knob(config, GRACE)


def read_knob(config: Path, knob: Knob) -> int:
    """The *knob* of *config*, else its default when the file or the knob is absent."""
    try:
        text = config.read_text(encoding="utf-8")
    except FileNotFoundError:
        return knob.default
    except (OSError, UnicodeDecodeError) as exc:
        raise GraceConfigError(f"{config}: could not be read: {exc}") from exc
    if knob.key not in text:
        return knob.default
    import yaml

    try:
        raw: object = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise GraceConfigError(f"{config}: is not valid YAML: {exc}") from exc
    return _knob_value(raw, config, knob)


def _knob_value(raw: object, config: Path, knob: Knob) -> int:
    block: object = raw.get(GRACE_BLOCK) if isinstance(raw, dict) else None
    if block is None:
        return knob.default
    if not isinstance(block, dict):
        raise GraceConfigError(f"{config}: `{GRACE_BLOCK}` must be a mapping, found {type(block).__name__}")
    if knob.key not in block:
        return knob.default
    value: object = block[knob.key]
    # An explicit empty value (YAML null) is malformed, not absent: it never selects the default.
    if isinstance(value, bool) or not isinstance(value, int) or not knob.low <= value <= knob.high:
        raise GraceConfigError(f"{config}: `{GRACE_BLOCK}.{knob.key}` must be a whole number of {knob.wanted}, "
                               f"found {value!r}")
    return value


def _stamp(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch, datetime.UTC).isoformat(timespec="seconds")


def recent_tree_entry(root: Path, since: float) -> str | None:
    """The first entry under *root* (itself included) changed at or after *since*; ``None`` when all are older."""
    try:
        root_mtime = os.lstat(root).st_mtime
    except OSError as exc:
        raise Unprovable(f"cannot read the mtime of {root}: {exc}") from exc
    if root_mtime >= since:
        return f"{root} changed at {_stamp(root_mtime)}"
    stack = [str(root)]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as listing:
                entries = list(listing)
        except FileNotFoundError:
            return f"{directory} vanished while it was read (it is being changed)"
        except OSError as exc:
            raise Unprovable(f"cannot list {directory}: {exc}") from exc
        found = _recent_in(entries, directory, since, stack)
        if found is not None:
            return found
    return None


def _recent_in(entries: list[os.DirEntry[str]], directory: str, since: float, stack: list[str]) -> str | None:
    in_git_dir = os.path.basename(directory) == ".git"
    for entry in entries:
        if in_git_dir and entry.name == "objects":
            continue
        try:
            info = entry.stat(follow_symlinks=False)
            is_dir = entry.is_dir(follow_symlinks=False)
        except FileNotFoundError:
            return f"{entry.path} vanished while it was read (it is being changed)"
        except OSError as exc:
            raise Unprovable(f"cannot read the mtime of {entry.path}: {exc}") from exc
        if info.st_mtime >= since:
            return f"{entry.path} changed at {_stamp(info.st_mtime)}"
        if is_dir:
            stack.append(entry.path)
    return None


def git_dir(path: Path) -> Path:
    """The worktree's own git directory (``<main>/.git/worktrees/<name>`` for a linked worktree)."""
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        done = subprocess.run(["git", "-C", str(path), "rev-parse", "--absolute-git-dir"], capture_output=True,
                              text=True, env=env, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unprovable(f"git rev-parse --absolute-git-dir in {path} could not run: {exc}") from exc
    if done.returncode != 0 or not done.stdout.strip():
        raise Unprovable(f"git rev-parse --absolute-git-dir in {path} failed (rc={done.returncode}): "
                         f"{done.stderr.strip()[:300]}")
    return Path(done.stdout.strip())


def recent_git_file(gitdir: Path, since: float) -> str | None:
    """The first of GIT_FILES under *gitdir* changed at or after *since*; an absent one says nothing."""
    for name in GIT_FILES:
        candidate = gitdir / name
        try:
            mtime = os.stat(candidate).st_mtime
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise Unprovable(f"cannot read the mtime of {candidate}: {exc}") from exc
        if mtime >= since:
            return f"git {name} changed at {_stamp(mtime)}"
    return None


def events_log() -> Path:
    """The worktree event log ``worktree_events.py`` appends to (same variable, same default)."""
    return Path(os.environ.get(EVENTS_LOG_ENV) or DEFAULT_EVENTS_LOG)


def _lines_backwards(handle: BinaryIO, size: int) -> Iterator[bytes]:
    """The lines of the open binary *handle*, newest first, read in chunks from the end (the reader stops early)."""
    tail = b""
    position = size
    while position > 0:
        step = min(LOG_CHUNK_BYTES, position)
        position -= step
        handle.seek(position)
        parts = (handle.read(step) + tail).split(b"\n")
        tail = parts[0]
        yield from reversed(parts[1:])
    yield tail


def _event_time(event: dict[str, object]) -> float | None:
    raw = event.get("ts")
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return stamp.timestamp()


def recent_release(log: Path, names: set[str], since: float) -> str | None:
    """A ``release`` or ``reap`` of one of *names* logged at or after *since*; ``None`` when none is recorded."""
    try:
        with log.open("rb") as handle:
            for line in _lines_backwards(handle, os.fstat(handle.fileno()).st_size):
                verdict = _judge_line(line, names, since)
                if verdict is not None:
                    return None if verdict == "older" else verdict
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Unprovable(f"cannot read the worktree event log {log}: {exc}") from exc
    return None


def _judge_line(line: bytes, names: set[str], since: float) -> str | None:
    """A recent release of *names* (its description), ``"older"`` once the log is past the window, else ``None``."""
    if not line.strip():
        return None
    names_it = any(name.encode() in line for name in names)
    try:
        event = json.loads(line)
    except ValueError as exc:
        if names_it:
            raise Unprovable(f"an unreadable event log line names this worktree: {line[:200]!r}") from exc
        return None
    if not isinstance(event, dict):
        return None
    when = _event_time(event)
    ours = event.get("path") in names
    if when is None:
        if ours:
            raise Unprovable(f"an event of this worktree has no readable time: {line[:200]!r}")
        return None
    if ours and event.get("event") in RELEASE_EVENTS and when >= since:
        return f"its claim was released ({event.get('event')}) at {_stamp(when)}"
    return "older" if when < since - LOG_ORDER_SLACK_SECONDS else None


def check(path: Path, grace_minutes: int, now: float) -> str:
    """``clear``, ``recent <why>`` or ``unprovable <why>`` for one worktree."""
    since = now - grace_minutes * 60
    names = {str(path), os.path.realpath(path)}
    try:
        found = (recent_tree_entry(path, since) or recent_git_file(git_dir(path), since)
                 or recent_release(events_log(), names, since))
    except Unprovable as exc:
        return f"unprovable {exc}"
    return f"recent {found}" if found else "clear"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    grace = sub.add_parser("grace", help="print the reap grace in minutes")
    grace.add_argument("--config", required=True, type=Path, help="the main checkout's .hstack.yaml")
    limit = sub.add_parser("read-limit", help="print the limit of one read inside a worktree, in seconds")
    limit.add_argument("--config", required=True, type=Path, help="the main checkout's .hstack.yaml")
    probe = sub.add_parser("check", help="print clear, recent <why> or unprovable <why>")
    probe.add_argument("--path", required=True, type=Path, help="the worktree")
    probe.add_argument("--grace-minutes", required=True, type=int, help="the window, in minutes (> 0)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command in ("grace", "read-limit"):
        try:
            print(read_knob(args.config, GRACE if args.command == "grace" else READ_LIMIT))
        except GraceConfigError as exc:
            print(f"gc_recent_activity: {exc}", file=sys.stderr)
            return 2
        return 0
    if args.grace_minutes <= 0:
        print(f"gc_recent_activity: --grace-minutes must be above 0, got {args.grace_minutes}", file=sys.stderr)
        return 2
    print(check(args.path, args.grace_minutes, time.time()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
