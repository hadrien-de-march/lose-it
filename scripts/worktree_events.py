#!/usr/bin/env python3
"""The per-host worktree event log: every claim, release and reap, and the NET disk rate it implies.

Programme actor-budgets-2026-12, row 1 (docs/plans/actor-budgets-2026-12.md). Before it the only record was
``urgent-claims.jsonl``, so a planner read 20 claims in 3 h as about 9 GiB/h GROSS with no credit for the trees
released or reaped meanwhile.

    worktree_events.py measure PATH                 # prints the private bytes, or null:<reason>; exits 0
    worktree_events.py record --event E --path P [--slot S] [--repo R | --repo-root D] [--runtime X]
                              [--private VALUE] [--reused 0|1]
    worktree_events.py net --window 3h [--json]     # per repo x runtime (worktree_events_net.py)

One JSON line per event, appended to ``HSTACK_WORKTREE_EVENTS_LOG`` (default
``~/.hstack/worktree-claim/events.jsonl``) with ONE ``O_APPEND`` write under an exclusive ``flock``, so concurrent
writers never interleave a line. A failed write never fails the caller's claim, release or reap: ``record`` warns on
stderr naming the log and exits 1, and the shell callers go on. A repo whose ``.hstack.yaml`` exists and cannot be
read is recorded as ``unknown`` with the cause in ``repo_note`` and on stderr, never under a guessed name.

``private_bytes`` comes from ``worktree_private_size.py`` (hstack#4316: APFS private size, so a clone is not counted
twice as ``du`` counts it), run under ``HSTACK_WORKTREE_EVENTS_MEASURE_TIMEOUT`` seconds (default 20). A timeout, a
degraded measurement (exit 3) or an error records null with the reason in ``private_note``; never a guessed figure.
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

LOG_ENV = "HSTACK_WORKTREE_EVENTS_LOG"
TIMEOUT_ENV = "HSTACK_WORKTREE_EVENTS_MEASURE_TIMEOUT"
RUNTIME_ENV = "HSTACK_WORKTREE_RUNTIME"
DEFAULT_LOG = Path.home() / ".hstack" / "worktree-claim" / "events.jsonl"
DEFAULT_TIMEOUT_SECONDS = 20.0
EVENTS = ("claim", "release", "reap")
RUNTIMES = ("claude", "codex", "grok")
#: A worktree root names its runtime (the pools of docs/plans/actor-budgets-2026-12.md, "Worktree claim paths").
ROOT_RUNTIMES = (("CodexWorktrees", "codex"), ("GrokWorktrees", "grok"), ("ClaudeWorktrees", "claude"))
SIZE_READER = Path(__file__).resolve().with_name("worktree_private_size.py")
_SLUG_PATTERN = re.compile(r"""^\s+slug:\s*["']?([^"'\s#]+)""")


def log_path() -> Path:
    """The event log: the env override, else the per-host default."""
    return Path(os.environ.get(LOG_ENV) or DEFAULT_LOG)


def measure_timeout() -> float:
    """The time bound of one measurement, in seconds; a malformed override is refused naming the variable."""
    raw = os.environ.get(TIMEOUT_ENV, "")
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise SystemExit(f"worktree_events: {TIMEOUT_ENV}={raw!r} is not a number of seconds") from exc
    if value <= 0:
        raise SystemExit(f"worktree_events: {TIMEOUT_ENV}={raw!r} must be above 0")
    return value


def measure(path: str, timeout: float, reader: Path = SIZE_READER) -> str:
    """The private bytes of a tree as text, or ``null:<reason>`` (``absent`` when there is no tree)."""
    if not os.path.isdir(path):
        return "absent"
    try:
        done = subprocess.run([sys.executable, str(reader), path], capture_output=True, text=True, timeout=timeout,
                              check=False)
    except subprocess.TimeoutExpired:
        return f"null:timeout after {timeout:g}s ({reader.name})"
    except OSError as exc:
        return f"null:{reader.name} could not start: {exc}"
    first = done.stdout.split()
    if done.returncode == 3:
        return f"null:degraded measurement (exit 3): {done.stderr.strip()[:200]}"
    if done.returncode != 0 or not first or not first[0].isdigit():
        return f"null:{reader.name} failed (rc={done.returncode}): {done.stderr.strip()[:200]}"
    return str(int(first[0]) * 1024)


def parse_private(value: str) -> tuple[int | None, str | None]:
    """(bytes, note) from ``<bytes>``, ``kib:<N>``, ``null:<reason>`` or empty (nothing measured)."""
    if not value:
        return None, None
    if value.isdigit():
        return int(value), None
    if value.startswith("kib:") and value[4:].isdigit():
        return int(value[4:]) * 1024, None
    if value.startswith("null:"):
        return None, value[5:] or "unmeasured"
    return None, f"unreadable private value {value[:80]!r}"


def runtime_for(path: str, explicit: str = "") -> str:
    """The runtime: an explicit one wins, else the pool root the path sits under, else ``unknown``."""
    if explicit:
        return explicit
    parts = Path(path).parts
    for root, runtime in ROOT_RUNTIMES:
        if root in parts:
            return runtime
    if ".claude" in parts and "worktrees" in parts:
        return "claude"
    return "unknown"


def repo_for(repo: str, repo_root: str) -> str:
    """The repo: given, else ``repo.slug`` of the root's ``.hstack.yaml``, else the root's directory name when that
    file is missing or names no slug. One that is there and cannot be read raises ``OSError`` naming it: the
    directory name would file a reap under another repo than its claim."""
    if repo or not repo_root:
        return repo or "unknown"
    config = Path(repo_root) / ".hstack.yaml"
    try:
        lines = config.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        if config.is_symlink():  # a link whose target is gone is a broken config, not an absent one
            raise
        return Path(repo_root).name
    except UnicodeDecodeError as exc:
        raise OSError(f"{config}: not UTF-8 text at byte {exc.start}") from exc
    in_repo = False
    for line in lines:
        if line.rstrip() == "repo:":
            in_repo = True
        elif in_repo and line[:1] not in ("", " ", "\t", "#"):
            break
        elif in_repo and (match := _SLUG_PATTERN.match(line)):
            return match.group(1)
    return Path(repo_root).name


def _repo_or_cause(args: argparse.Namespace) -> tuple[str, str]:
    """(repo, ""), or ("unknown", why) when its config cannot be read: the event is still logged, so the tree it
    released or reaped is not counted as held for ever."""
    try:
        return repo_for(args.repo, args.repo_root), ""
    except OSError as exc:
        return "unknown", f"the repo config could not be read: {exc}"


def build_event(args: argparse.Namespace) -> dict[str, object]:
    """One event line from the parsed ``record`` arguments."""
    private, note = parse_private(args.private)
    if args.event in ("release", "reap") and private is None and note is None:
        note = "not measured by the caller"
    repo, repo_note = _repo_or_cause(args)
    event: dict[str, object] = {
        "ts": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "event": args.event, "slot": args.slot or Path(args.path).name, "path": args.path,
        "repo": repo,
        "runtime": runtime_for(args.path, args.runtime or os.environ.get(RUNTIME_ENV, "")),
        "pid": args.pid if args.pid is not None else os.getppid(), "host": socket.gethostname().split(".")[0],
        "private_bytes": private if args.event != "claim" else None,
    }
    if note is not None and args.event != "claim":
        event["private_note"] = note
    if args.event == "claim":
        event["reused"] = args.reused == "1"
    if repo_note:
        event["repo_note"] = repo_note
        print(f"WARNING: worktree_events: the {args.event} event of {args.path} is recorded under repo 'unknown': "
              f"{repo_note}", file=sys.stderr)
    return event


def append_line(log: Path, event: dict[str, object]) -> None:
    """Append one line atomically: one ``O_APPEND`` write of the whole line under an exclusive ``flock``."""
    data = (json.dumps(event, sort_keys=True) + "\n").encode("utf-8")
    log.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        written = os.write(fd, data)
        if written != len(data):
            raise OSError(f"short write: {written} of {len(data)} bytes")
    finally:
        os.close(fd)


def cmd_record(args: argparse.Namespace) -> int:
    log = log_path()
    try:
        append_line(log, build_event(args))
    except OSError as exc:
        print(f"WARNING: worktree_events: could not append the {args.event} event of {args.path} to {log}: {exc}; "
              "the claim, release or reap itself goes on.", file=sys.stderr)
        return 1
    return 0


def cmd_measure(args: argparse.Namespace) -> int:
    print(measure(args.path, measure_timeout()))
    return 0


def cmd_net(args: argparse.Namespace) -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import worktree_events_net

    return worktree_events_net.run(log_path(), args.window, args.json)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="append one claim, release or reap event")
    rec.add_argument("--event", required=True, choices=EVENTS)
    rec.add_argument("--path", required=True)
    rec.add_argument("--slot", default="")
    rec.add_argument("--repo", default="")
    rec.add_argument("--repo-root", default="")
    rec.add_argument("--runtime", default="", choices=("",) + RUNTIMES)
    rec.add_argument("--pid", type=int, default=None)
    rec.add_argument("--private", default="", help="<bytes>, kib:<N> or null:<reason> (release and reap)")
    rec.add_argument("--reused", default="0", choices=("0", "1"), help="1: a claim that re-entered its own slot")
    rec.set_defaults(func=cmd_record)
    mea = sub.add_parser("measure", help="print a tree's private bytes, bounded in time")
    mea.add_argument("path")
    mea.set_defaults(func=cmd_measure)
    net = sub.add_parser("net", help="claims, releases, reaps, held and net GiB/h per repo x runtime")
    net.add_argument("--window", default="3h", help="e.g. 90m, 3h, 2d")
    net.add_argument("--json", action="store_true")
    net.set_defaults(func=cmd_net)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    sys.exit(main())
