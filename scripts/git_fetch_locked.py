#!/usr/bin/env python3
"""Run one ``git fetch`` that cannot lose the shared-ref race of linked worktrees (hstack#5742).

Every linked worktree of a clone shares ONE ref store. Two fetches from two worktrees both update
``refs/remotes/origin/<b>`` (an explicit destination, or git's opportunistic update through the
default refmap), and the loser fails with ``cannot lock ref 'refs/remotes/origin/main': is at X but
expected Y``: another fetch moved the ref between this one's read and its lock. That is an old-value
check, so ``core.filesRefLockTimeout`` does not help. Measured on a consumer's shared host on
2026-12-03: four callers broke in one hour, and a retry passed on the 2nd try every time.

So this helper, a drop-in for ``git`` whose subcommand must be ``fetch``:

* takes an EXCLUSIVE lock on ``<git-common-dir>/hstack-fetch.lock`` (``fcntl.flock``: macOS has no
  ``flock(1)``), so the fetches of one clone's worktrees run one at a time; the wait is bounded by
  ``HSTACK_FETCH_LOCK_WAIT_SECONDS`` (default 300) and a timeout exits 75 naming the lock and holder;
* retries at most ``MAX_RETRIES`` times, after 0.5-2 s of jitter, ONLY when git's stderr says
  ``cannot lock ref`` with a reason another process can cause (a fetch that does not take this lock can still
  race): the ref moved, appeared or vanished, or its lock file is held. Git prints the same words for failures
  no retry can clear (``refs/remotes/origin/a`` exists, so ``refs/remotes/origin/a/b`` cannot be created; a
  broken ref; no write permission), so any other reason is not retried;
* passes every other failure through at once, with git's own exit code and stderr: a deleted branch
  or a network error is never retried into silence.

A read-only gate does not need this lock: it fetches into this worktree's OWN ref with
:func:`fetch_private_base` (``git fetch --no-write-fetch-head --refmap= origin
+refs/heads/<b>:refs/worktree/<tool>/<b>``) and reads the ref it returns. ``refs/worktree/*`` is private to
each worktree (git-worktree(1)) and ``--refmap=`` stops the opportunistic update of the shared
``refs/remotes/origin/<b>``, so such a fetch writes no shared ref. ``--no-write-fetch-head`` keeps it out of
the worktree's ``FETCH_HEAD``, which another command in the same worktree may be about to read.

Usage: ``git_fetch_locked.py [git global options] fetch [fetch arguments]``
(shell entry point: ``git-fetch-locked.sh``).
"""

from __future__ import annotations

import fcntl
import math
import os
import random
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

LOCK_NAME = "hstack-fetch.lock"
MAX_RETRIES = 3
JITTER_SECONDS = (0.5, 2.0)
# The reasons git gives after "cannot lock ref" that another process causes. A reason not listed is not retried.
_LOST_RACE = re.compile(r"cannot lock ref '.*': (?:is at \S+ but expected |reference is missing but expected |"
                        r"reference already exists|Unable to create '.*\.lock': File exists)")
LOCK_WAIT_ENV = "HSTACK_FETCH_LOCK_WAIT_SECONDS"
DEFAULT_LOCK_WAIT_SECONDS = 300.0
LOCK_POLL_SECONDS = 0.1
EXIT_USAGE = 2
EXIT_LOCK_TIMEOUT = 75
# git global options that take their value as the NEXT argument (``git -C <dir> fetch``).
_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"})


class FetchUsageError(ValueError):
    """The argv is not a fetch this helper can run as asked."""


_SUBCOMMAND_NAME = re.compile(r"[a-z][a-z-]{0,31}")


def _shown_word(token: str) -> str:
    """*token* for a usage error, only when it is spelled like a git subcommand. Anything else (a URL, a header
    whose ``-c`` was forgotten) may carry a credential, and the message reaches the caller's log."""
    return repr(token) if _SUBCOMMAND_NAME.fullmatch(token) else "a word that is not a subcommand name (not shown)"


class RepoLookupError(RuntimeError):
    """``git rev-parse --git-common-dir`` failed: git's own exit code and stderr, passed through unchanged."""

    def __init__(self, returncode: int, stderr: str) -> None:
        super().__init__(f"git_fetch_locked: git rev-parse --git-common-dir exited {returncode}: {stderr.strip()}")
        self.returncode = returncode
        self.stderr = stderr


def split_git_argv(git_argv: Sequence[str]) -> tuple[list[str], list[str]]:
    """Split ``[global options..., "fetch", fetch args...]`` into (global options, fetch args)."""
    index = 0
    while index < len(git_argv):
        token = git_argv[index]
        if token == "fetch":
            return list(git_argv[:index]), list(git_argv[index + 1:])
        if not token.startswith("-"):
            raise FetchUsageError(f"git_fetch_locked: the git subcommand must be 'fetch', got {_shown_word(token)} "
                                  f"as argument {index + 1}")
        index += 2 if token in _VALUE_OPTIONS else 1
    raise FetchUsageError(f"git_fetch_locked: no 'fetch' subcommand among the {len(git_argv)} argument(s)")


def common_dir(global_opts: Sequence[str]) -> Path:
    """The clone's common git dir (shared by its linked worktrees), resolved with the caller's own options."""
    proc = subprocess.run(["git", *global_opts, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                          capture_output=True, text=True, check=False)
    if proc.returncode != 0:  # not a repository: keep git's own code (128) and diagnostic, never usage 2
        raise RepoLookupError(proc.returncode, proc.stderr)
    if not proc.stdout.strip():  # option values are not echoed: a -c value can carry a credential
        raise FetchUsageError("git_fetch_locked: git rev-parse --git-common-dir succeeded but printed no path")
    return Path(proc.stdout.strip())


_REMOTE_NAME = re.compile(r"[A-Za-z0-9._-]+")
# fetch flags that take NO value: only after these is the next bare argument surely the remote.
_VALUELESS_FETCH_FLAGS = frozenset({
    "-q", "--quiet", "-v", "--verbose", "-n", "--no-tags", "-t", "--tags", "-p", "--prune", "-P", "--prune-tags",
    "-f", "--force", "--atomic", "--progress", "--no-progress", "--dry-run", "-k", "--keep", "--unshallow",
    "--update-shallow", "--no-write-fetch-head", "--write-fetch-head", "--no-auto-gc", "--auto-gc",
    "--no-auto-maintenance", "--auto-maintenance", "--no-recurse-submodules", "--show-forced-updates",
    "--no-show-forced-updates", "-4", "--ipv4", "-6", "--ipv6", "--set-upstream", "--append", "-a",
})
_UNRECORDED = "git fetch <remote not recorded>"


_REMOTE_SECTION = re.compile(r'^\s*\[\s*remote\s+"([A-Za-z0-9._-]+)"\s*\]', re.IGNORECASE)


def configured_remotes(git_common_dir: Path) -> frozenset[str]:
    """The ``[remote "<name>"]`` sections of the clone's own config file, read WITHOUT spawning git: the label
    is a diagnostic, so it must not add a git call to every fetch (callers' git fakes allow only the fetch).
    A remote git knows only through an include, ``-c`` or a worktree config is not listed, so it is not
    recorded: the safe side for a label that must never carry anything but a configured name."""
    config = git_common_dir / "config"
    if not config.is_file():  # a clone always has one; its absence only means no name can be proved
        return frozenset()
    names: set[str] = set()
    continued = False
    # Git ends a config line at "\n" only, and a value whose line ends in a backslash runs on into the next
    # line: a section-like text there belongs to that value, never names a remote. A possible continuation
    # (an odd count is not checked) only withholds a diagnostic label, the safe side.
    for raw in config.read_bytes().split(b"\n"):
        line = raw.removesuffix(b"\r").decode("utf-8", errors="replace")
        if not continued and (match := _REMOTE_SECTION.match(line)):
            names.add(match.group(1))
        continued = line.endswith("\\")
    return frozenset(names)


def holder_label(fetch_args: Sequence[str], git_common_dir: Path) -> str:
    """The lock-holder label: the subcommand and the remote NAME only. A URL, a refspec, a ``-c`` value or
    an option's value can carry a credential, and the label outlives the fetch in the lock file and in a
    waiter's log. Any option whose value could sit in the next argument (``--depth 1``, ``-o x``) makes
    the remote's position ambiguous, so nothing is recorded; so does a plain word that is not a configured
    remote (``git fetch backup.git`` reads a relative directory)."""
    for arg in fetch_args:
        if arg in _VALUELESS_FETCH_FLAGS or (arg.startswith("--") and "=" in arg):
            continue  # a ``--name=value`` keeps its value attached: skipped, never recorded
        if arg.startswith("-"):
            return _UNRECORDED
        named = _REMOTE_NAME.fullmatch(arg) is not None and arg in configured_remotes(git_common_dir)
        return f"git fetch {arg}" if named else _UNRECORDED
    return _UNRECORDED


def lock_wait_seconds() -> float:
    """The bounded lock wait, from ``HSTACK_FETCH_LOCK_WAIT_SECONDS``; a malformed value fails loud."""
    raw = os.environ.get(LOCK_WAIT_ENV, "")
    if not raw:
        return DEFAULT_LOCK_WAIT_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise FetchUsageError(f"git_fetch_locked: {LOCK_WAIT_ENV}={raw!r} is not a number of seconds") from exc
    if not math.isfinite(value):  # nan never reaches a deadline and inf never ends: neither is a bounded wait
        raise FetchUsageError(f"git_fetch_locked: {LOCK_WAIT_ENV}={raw!r} must be a finite number of seconds")
    if value < 0:
        raise FetchUsageError(f"git_fetch_locked: {LOCK_WAIT_ENV}={raw!r} is negative")
    return value


class LockTimeout(TimeoutError):
    """Another fetch of this clone held the host lock past the bounded wait."""


def acquire(lock_path: Path, wait_seconds: float, label: str) -> TextIO:
    """Open and exclusively lock ``lock_path`` within ``wait_seconds``; record this holder in it."""
    handle = open(lock_path, "a+", encoding="utf-8")  # held open: closing it releases the lock
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                handle.seek(0)
                holder = handle.read().strip() or "no holder recorded"
                handle.close()
                raise LockTimeout(f"git_fetch_locked: {lock_path} still held after {wait_seconds:g} s "
                                  f"({LOCK_WAIT_ENV}); holder: {holder}; this fetch did not run: {label}") from None
            time.sleep(LOCK_POLL_SECONDS)
    handle.seek(0)
    handle.truncate()
    handle.write(f"pid {os.getpid()} {label}\n")
    handle.flush()
    return handle


def lost_race_line(stderr: str) -> str | None:
    """git's line saying this fetch lost a ref-lock race, or ``None`` when no line gives such a reason."""
    return next((line.strip() for line in stderr.splitlines() if _LOST_RACE.search(line)), None)


def run_with_retry(git_argv: Sequence[str], sleep: Callable[[float], None] = time.sleep,
                   err: TextIO = sys.stderr) -> subprocess.CompletedProcess[str]:
    """Run ``git <git_argv>``; retry only a lost ref-lock race, at most ``MAX_RETRIES`` times."""
    attempt = 0
    while True:
        proc = subprocess.run(["git", *git_argv], capture_output=True, text=True, check=False)
        race_line = lost_race_line(proc.stderr)
        if proc.returncode == 0 or race_line is None or attempt >= MAX_RETRIES:
            return proc
        attempt += 1
        pause = random.uniform(*JITTER_SECONDS)
        print(f"git_fetch_locked: retry {attempt}/{MAX_RETRIES} in {pause:.2f} s after a lost ref-lock race "
              f"(git exited {proc.returncode}: {race_line})", file=err)
        sleep(pause)


def fetch(git_argv: Sequence[str], sleep: Callable[[float], None] = time.sleep,
          err: TextIO = sys.stderr) -> subprocess.CompletedProcess[str]:
    """Run one fetch under the clone's host lock with the bounded race retry."""
    global_opts, fetch_args = split_git_argv(git_argv)
    git_common_dir = common_dir(global_opts)
    lock_path = git_common_dir / LOCK_NAME
    handle = acquire(lock_path, lock_wait_seconds(), holder_label(fetch_args, git_common_dir))
    try:
        return run_with_retry(git_argv, sleep, err)
    finally:
        handle.close()


#: The per-worktree ref namespace of a read-only base fetch (git-worktree(1): ``refs/worktree/*`` is private
#: to each worktree). Its shell twin is ``fetch_private_base`` in ``guarded-gh-pr-merge.sh``: both build the
#: SAME command, so a change to one is made to the other.
PRIVATE_REF_ROOT = "refs/worktree"


def private_base_ref(branch: str, tool: str) -> str:
    """``refs/worktree/<tool>/<branch>``: the ref a read-only gate named *tool* reads origin's *branch* from."""
    return f"{PRIVATE_REF_ROOT}/{tool}/{branch}"


def private_base_fetch_args(branch: str, tool: str) -> list[str]:
    """The git arguments (after ``git [-C <repo>]``) that fetch origin's *branch* into :func:`private_base_ref`.

    ``--refmap=`` is REQUIRED: without it git still updates the shared ``refs/remotes/origin/<branch>`` as a
    side effect, and that is the ref whose lock a sibling worktree's fetch races on (hstack#5742). With it the
    fetch writes nothing another worktree writes, so it needs neither the host lock nor the race retry.
    ``--no-write-fetch-head``: the caller reads the returned ref, and a reader of ``FETCH_HEAD`` in the same
    worktree (``main_ci_slot_git.fetched_tip``) must not find this base there instead of the branch it fetched."""
    return ["fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--refmap=", "origin",
            f"+refs/heads/{branch}:{private_base_ref(branch, tool)}"]


def fetch_private_base(repo: str | Path, branch: str, tool: str, *, timeout: float = 60) -> str:
    """Fetch origin's *branch* into this worktree's own ref in *repo* and return that ref (hstack#5742).

    Raises ``subprocess.CalledProcessError`` (git's stderr captured on it), ``subprocess.TimeoutExpired`` or
    ``OSError``: the caller decides what a failed fetch means for its gate, never this helper."""
    subprocess.run(["git", "-C", str(repo), *private_base_fetch_args(branch, tool)],
                   capture_output=True, text=True, check=True, timeout=timeout)
    return private_base_ref(branch, tool)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI: exit with git's own code; git's stdout and stderr pass through unchanged."""
    try:
        proc = fetch(list(sys.argv[1:] if argv is None else argv))
    except FetchUsageError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    except RepoLookupError as exc:
        sys.stderr.write(exc.stderr)
        return exc.returncode
    except LockTimeout as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_LOCK_TIMEOUT
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
