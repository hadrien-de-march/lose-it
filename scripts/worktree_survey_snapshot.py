"""One open-file snapshot per host, shared by every unlocked worktree survey (hstack#5680).

usage: worktree_survey_snapshot.py holders [--nice N] -- SLOT_PATH

Exit 0: a process holds SLOT_PATH (its cwd, its executable or ANY open file at or under it; the pids are printed).
Exit 1: the snapshot is complete and no process holds it; nothing is written, on either stream. Exit 3: the snapshot cannot answer for this slot, and
exit 2: it could not be taken or read; on both the reason is on stderr and the caller probes the slot itself.

Why: the unlocked surveys of ``clean`` (a claim's budget reap included), ``prune``, ``reclaim-unused`` and
``sweep-orphans`` probed EACH slot with a recursive ``lsof +D``, a walk of the whole tree, and every concurrent
claim ran its own. Measured on a consumer's Mac on 2026-12-02 at load 233 on 16 cores: 20 such walks at once,
each 1 to 1.5 minutes old, and a claim that took 20+ minutes. One ``lsof -n -F pn`` of every process took 3 s.

What keeps it safe: the snapshot only CHOOSES candidates. The locked step that removes a slot never reads it
(``worktree-claim-classify-trees.sh``, ``_survey_reads_snapshot``): it re-probes that one slot with a fresh
``lsof +D`` under the mutex, so a slot that turned live after the snapshot is kept.

Sharing: the snapshot lives in a private directory beside the worktree mutation mutex, and is reused while it is
younger than the TTL; a refresh is single-flight under a flock, so concurrent claims wait for one listing instead
of each taking its own. Its age counts from before the listing started.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOLDER, NO_HOLDER, FAILED, UNANSWERED = 0, 1, 2, 3
SCHEMA = 1
# UNVALIDATED: 120 s, the TTL Hstack Platform set for a shared survey (hstack#5680, condition 2).
DEFAULT_TTL_SECONDS = 120
# UNVALIDATED: the full listing took 3 s at load 233 on 2026-12-02; 180 s bounds a hung lsof, and every survey
# waiting on the refresh flock waits at most this long before probing its slots itself.
LSOF_TIMEOUT_SECONDS = 180
# UNVALIDATED: the longest a caller waits for another's refresh before it walks its slots itself: one listing's bound.
LOCK_WAIT_SECONDS = LSOF_TIMEOUT_SECONDS
_MOUNT_WARNING = re.compile(r"^lsof: WARNING: can't stat\(\) \S+ file system (/\S*)$")
_INCOMPLETE_TAIL = re.compile(r"^\s*Output information may be incomplete\.?$")


class SnapshotError(Exception):
    """The snapshot could not be taken, stored or read; the message names the cause."""


def snapshot_dir() -> Path:
    """Beside the mutex (``/tmp/loseit-worktree-mutation-<uid>.mutex``), private to this user; a test moves it."""
    override = os.environ.get("HSTACK_WORKTREE_SURVEY_SNAPSHOT_DIR", "")
    return Path(override) if override else Path(f"/tmp/loseit-worktree-survey-{os.getuid()}")


def ttl_seconds() -> int:
    raw = os.environ.get("HSTACK_WORKTREE_SURVEY_SNAPSHOT_TTL_SECONDS", str(DEFAULT_TTL_SECONDS))
    if not re.fullmatch(r"[1-9][0-9]*", raw):
        raise SnapshotError(f"HSTACK_WORKTREE_SURVEY_SNAPSHOT_TTL_SECONDS must be a positive whole number, got {raw!r}")
    return int(raw)


def _private_dir(path: Path) -> Path:
    """Create or accept the directory only as a real directory of this user that nobody else can write."""
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    meta = path.lstat()
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
        raise SnapshotError(f"{path}: must be a directory owned by uid {os.getuid()} with mode 0700 "
                            f"(found mode {oct(meta.st_mode)}, uid {meta.st_uid}); not used")
    return path


def parse_listing(stdout: str) -> list[tuple[int, str]]:
    """(pid, path) for every absolute name of ``lsof -F pn`` output; sockets and pipes have no path."""
    pairs: set[tuple[int, str]] = set()
    pid = -1
    for line in stdout.splitlines():
        field, value = line[:1], line[1:]
        if field == "p":
            pid = int(value)
        elif field == "n" and value.startswith("/") and pid >= 0:
            pairs.add((pid, value))
        elif field not in ("f", "n", ""):
            raise SnapshotError(f"unexpected lsof -F pn record {line[:80]!r}")
    return sorted(pairs)


def warned_mounts(stderr: str) -> list[str]:
    """Mounts lsof could not stat. Any other diagnostic line means the listing may be incomplete: refused."""
    mounts: list[str] = []
    after_mount = False
    for line in stderr.splitlines():
        match = _MOUNT_WARNING.match(line)
        if match:
            mounts.append(match.group(1).rstrip("/") or "/")
        elif line.strip() and not (after_mount and _INCOMPLETE_TAIL.match(line)):
            # The "may be incomplete" tail is accounted for only by the mount warning right before it.
            raise SnapshotError(f"lsof -n -F pn reported {line.strip()[:200]!r}; the listing may be incomplete")
        after_mount = bool(match)
    return mounts


def take(nice: str | None) -> dict[str, object]:
    """List every open file of every process this user can see."""
    argv = ["lsof", "-n", "-F", "pn"]
    if nice is not None:
        argv = ["nice", "-n", nice, *argv]
    started = time.time()
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=LSOF_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SnapshotError(f"{' '.join(argv)} did not finish: {exc}") from exc
    if done.returncode not in (0, 1):
        raise SnapshotError(f"{' '.join(argv)} exited {done.returncode}: {done.stderr.strip()[:200]}")
    entries = parse_listing(done.stdout)
    # A real host always lists some file (lsof's own cwd): an empty listing proves nothing.
    if not entries:
        raise SnapshotError(f"{' '.join(argv)} (exit {done.returncode}) named no file at all; not a usable listing")
    return {"schema": SCHEMA, "taken_at": started, "lsof_pid_count": len({pid for pid, _ in entries}),
            "warned_mounts": warned_mounts(done.stderr), "entries": entries}


def _read(path: Path) -> dict[str, object] | None:
    """The stored snapshot, or None when there is none yet. A file that is not ours or not readable fails."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SnapshotError(f"{path}: cannot open: {exc}") from exc
    with os.fdopen(fd, encoding="utf-8") as handle:
        meta = os.fstat(handle.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid():
            raise SnapshotError(f"{path}: not a regular file owned by uid {os.getuid()}; not used")
        loaded: object = json.load(handle)
    if not isinstance(loaded, dict) or loaded.get("schema") != SCHEMA:
        raise SnapshotError(f"{path}: not a schema-{SCHEMA} survey snapshot")
    return {str(key): value for key, value in loaded.items()}


def _fresh(snapshot: dict[str, object] | None, ttl: int) -> bool:
    if snapshot is None:
        return False
    taken = snapshot.get("taken_at")
    return isinstance(taken, float) and 0 <= time.time() - taken < ttl


def _write(path: Path, snapshot: dict[str, object]) -> None:
    """Atomically, so a reader without the flock sees the old snapshot or the new one, never half of one."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".snapshot.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(snapshot, handle)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _lock_refresh(fd: int, path: Path, deadline: float) -> None:
    """Wait for the refresh flock until DEADLINE (monotonic): a refresh that keeps failing cannot queue a caller
    behind one listing timeout after another. The deadline is read before EVERY attempt: a lock that a failed
    refresh released during the last sleep is not taken by a caller whose wait has already expired (#5800)."""
    while time.monotonic() < deadline:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.1, remaining))
    raise SnapshotError(f"{path}: no refresh lock after {LOCK_WAIT_SECONDS}s of waiting")


def shared(nice: str | None) -> dict[str, object]:
    """A snapshot younger than the TTL: the stored one, else ONE refresh while every other caller waits for it."""
    directory, ttl = _private_dir(snapshot_dir()), ttl_seconds()
    path = directory / "snapshot.json"
    current = _read(path)
    if current is not None and _fresh(current, ttl):
        return current
    lock_fd = os.open(directory / "refresh.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        _lock_refresh(lock_fd, directory / "refresh.lock", time.monotonic() + LOCK_WAIT_SECONDS)
        current = _read(path)
        if current is not None and _fresh(current, ttl):
            return current
        taken = take(nice)
        # A listing that took longer than the TTL is already stale: neither stored nor used.
        if not _fresh(taken, ttl):
            raise SnapshotError(f"{path}: the lsof listing took longer than the {ttl}s TTL; not used")
        _write(path, taken)
        return taken
    finally:
        os.close(lock_fd)


def _forms(slot: str) -> list[str]:
    """The slot as given and symlink-resolved (lsof reports /private/tmp, not /tmp, on macOS)."""
    given = slot.rstrip("/") or "/"
    return sorted({given, os.path.realpath(given)})


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def holders(snapshot: dict[str, object], slot: str) -> list[int]:
    """Pids holding any file at or under the slot. A mount lsof could not stat that may hold the slot unanswers."""
    forms, mounts, entries = _forms(slot), snapshot.get("warned_mounts"), snapshot.get("entries")
    if not isinstance(mounts, list) or not isinstance(entries, list):
        raise SnapshotError("survey snapshot is missing its warned_mounts or entries")
    for mount in mounts:
        if any(_under(form, str(mount)) or _under(str(mount), form) for form in forms):
            raise SnapshotError(f"lsof could not stat the file system {mount}, which may hold {slot}")
    found: set[int] = set()
    for entry in entries:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            raise SnapshotError(f"survey snapshot entry {entry!r} is not a [pid, path] pair")
        if any(_under(str(entry[1]), form) for form in forms):
            found.add(int(entry[0]))
    return sorted(found)


def main(argv: list[str]) -> int:
    usage = "usage: worktree_survey_snapshot.py holders [--nice N] -- SLOT_PATH"
    nice: str | None = None
    if argv[:1] != ["holders"]:
        print(usage, file=sys.stderr)
        return FAILED
    rest = argv[1:]
    if rest[:1] == ["--nice"] and len(rest) >= 2 and re.fullmatch(r"-?[0-9]+", rest[1]):
        nice, rest = rest[1], rest[2:]
    if len(rest) != 2 or rest[0] != "--" or not rest[1]:
        print(usage, file=sys.stderr)
        return FAILED
    try:
        found = holders(shared(nice), rest[1])
    except SnapshotError as exc:
        print(f"worktree survey snapshot: {exc}", file=sys.stderr)
        return UNANSWERED
    except (OSError, ValueError) as exc:
        print(f"worktree survey snapshot: {snapshot_dir()}: {exc}", file=sys.stderr)
        return FAILED
    if not found:
        return NO_HOLDER  # Not one byte: the caller counts the raw streams, and exit 1 is read only from silence.
    print("\n".join(str(pid) for pid in found))
    return HOLDER


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
