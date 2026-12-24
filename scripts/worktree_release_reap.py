#!/usr/bin/env python3
"""Delete the checkouts a worktree removal moved aside, outside the worktree mutation mutex.

    worktree_release_reap.py start TOMBSTONE   # spawn the deletion detached (own session, no inherited descriptors)
    worktree_release_reap.py run TOMBSTONE     # delete it now, then sweep tombstones older than SWEEP_AFTER_SECONDS

A tombstone is a direct child of a ``.claim-release-reaping`` directory, named ``<name>.<pid>.<epoch>`` by
worktree-claim-detach.sh. Anything else is refused, so this never deletes a path the caller merely names. The
detached process holds no descriptor of the mutex (``close_fds``), so it can never keep the mutex after the
supervisor lets go, and its own session keeps the supervisor's drain of the command's group from killing it.
Outcomes are appended to ``release-reaper.log`` beside the worktree event log.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

REAPING_DIR = ".claim-release-reaping"
SWEEP_AFTER_SECONDS = 6 * 3600
PENDING_DIR = ".claim-release-pending"
_STAGED_NAME = re.compile(r"^.+\.[0-9]+\.[0-9]+$")  # <name>.<pid>.<epoch>, as the staging step writes it
PENDING_SWEEP_AFTER_SECONDS = 24 * 3600


def _log(message: str) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import worktree_events
        log = worktree_events.log_path().with_name("release-reaper.log")
        log.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(f"{stamp} pid={os.getpid()} {message}\n")
    except (OSError, ImportError) as exc:
        print(f"worktree_release_reap: {message} (and the reaper log failed: {exc})", file=sys.stderr)
    finally:
        sys.path.pop(0)


def is_tombstone(path: Path) -> bool:
    return path.parent.name == REAPING_DIR and not path.is_symlink() and path.is_dir()


def _make_writable(function: Callable[[str], object], path: str, excinfo: tuple[object, BaseException, object]) -> None:
    """Retry a permission-denied unlink or rmdir once its directory is writable; never chmod the entry itself."""
    error = excinfo[1]
    if not isinstance(error, PermissionError) or function not in (os.unlink, os.rmdir):
        raise error
    os.chmod(os.path.dirname(path), 0o700)
    function(path)


def reap(tombstone: Path) -> bool:
    started = time.monotonic()
    try:
        shutil.rmtree(tombstone, onerror=_make_writable)
    except OSError as exc:
        _log(f"FAILED to delete {tombstone}: {exc}; it stays for the next sweep")
        return False
    _log(f"deleted {tombstone} in {time.monotonic() - started:.1f}s")
    return True


def _age_seconds(path: Path) -> float | None:
    epoch = path.name.rsplit(".", 1)[-1]
    return time.time() - int(epoch) if epoch.isdigit() else None


def sweep(directory: Path) -> bool:
    """Delete the old tombstones a crashed or killed reaper left; False when one of them could not be deleted."""
    ok = True
    for entry in sorted(directory.iterdir()):
        age = _age_seconds(entry)
        if is_tombstone(entry) and age is not None and age > SWEEP_AFTER_SECONDS:
            ok = reap(entry) and ok
    return ok


def _slot_of(checkout: Path) -> Path:
    return checkout.parent.parent / checkout.name.rsplit(".", 2)[0]


def _still_registered(checkout: Path) -> bool:
    """True when the checkout's ``.git`` file points at a git admin directory that still lists THIS slot (its
    ``gitdir`` file names the slot's ``.git``, so an admin directory a later worktree of the same name reused does not
    count). An unreadable pointer raises: the sweep keeps the checkout and reports the failure. A relative gitdir
    resolves lexically from the slot directory the tombstone name came from."""
    try:
        line = (checkout / ".git").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise RuntimeError(f"cannot verify the git registration of {checkout}: {exc}") from exc
    if not line.startswith("gitdir:"):
        return False
    slot = _slot_of(checkout)
    if slot.exists():  # one checkout per registration: a slot that exists again owns it, this entry is stale
        return False
    admin = Path(os.path.normpath(slot / line[len("gitdir:"):].strip()))
    try:
        listed = (admin / "gitdir").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise RuntimeError(f"cannot verify the git registration of {checkout}: {exc}") from exc
    if not os.path.isabs(listed):  # git's relative-paths mode writes the backlink relative to the admin directory
        listed = os.path.normpath(os.path.join(admin, listed))
    return os.path.realpath(listed) == os.path.join(os.path.realpath(slot.parent), slot.name, ".git")


def sweep_pending(directory: Path) -> bool:
    """Delete an interrupted release's checkout left in ``.claim-release-pending`` past the bound, once git no longer
    lists it. A retry of that release puts it back before then; one git still lists is never deleted. An eligible
    entry is first renamed into the reaping directory: a retry's own rename then either wins or finds it gone, and
    never races a deletion already under way."""
    ok = True
    if not directory.is_dir():
        return ok
    for entry in sorted(directory.iterdir()):
        age = _age_seconds(entry)
        if not (entry.is_dir() and not entry.is_symlink() and _STAGED_NAME.search(entry.name) and age is not None
                and age > PENDING_SWEEP_AFTER_SECONDS):
            continue
        try:
            if _still_registered(entry):
                continue
        except RuntimeError as exc:
            _log(f"{exc}; it is kept")
            print(f"worktree_release_reap: {exc}; it is kept", file=sys.stderr)
            ok = False
            continue
        reaping = directory.parent / REAPING_DIR
        ready = reaping / f"{entry.name.rsplit('.', 1)[0]}.{os.getpid()}.{int(time.time())}"
        try:
            reaping.mkdir(exist_ok=True)
            entry.rename(ready)
        except FileNotFoundError:
            _log(f"pending checkout {entry} moved before the sweep could claim it")
            continue
        ok = reap(ready) and ok
    return ok


def start(tombstone: Path) -> int:
    """Spawn the deletion; its stderr goes to the reaper log, and a log that cannot be opened stops the start."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import worktree_events
        log = worktree_events.log_path().with_name("release-reaper.log")
        log.parent.mkdir(parents=True, exist_ok=True)
        sink = open(log, "a", encoding="utf-8")
    except (OSError, ImportError) as exc:
        print(f"worktree_release_reap: cannot open the reaper log: {exc}; {tombstone} was not started and stays for "
              "the next sweep.", file=sys.stderr)
        return 1
    finally:
        sys.path.pop(0)
    with sink:
        subprocess.Popen([sys.executable, __file__, "run", str(tombstone)], start_new_session=True, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=sink, stderr=sink)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in ("start", "run"):
        print("usage: worktree_release_reap.py start|run TOMBSTONE", file=sys.stderr)
        return 2
    tombstone = Path(argv[1])
    if not is_tombstone(tombstone):
        print(f"worktree_release_reap: {tombstone} is not a directory directly under a {REAPING_DIR} directory; "
              "refusing to delete it.", file=sys.stderr)
        return 1
    if argv[0] == "start":
        return start(tombstone)
    ok = reap(tombstone)
    swept = sweep(tombstone.parent)
    pending_swept = sweep_pending(tombstone.parent.parent / PENDING_DIR)
    return 0 if ok and swept and pending_swept else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
