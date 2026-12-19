#!/usr/bin/env python3.12
"""Age-bounded garbage collection of the shared CI venv cache (hstack#3992).

The cache under ``~/.cache/hstack-ci-venv`` is keyed by the dependency manifest AND the runner workspace
(hstack#1706), so every manifest change multiplies by every workspace, and nothing ever deleted an old key: one
Mac held 107 venvs and 24 GiB on 2026-11-06, 99 of them unused for 46 to 388 h.

Two modes share ONE lock, an ``fcntl.flock`` on ``<root>/.hstack-venv-cache.lock``:

* ``--acquire VENV`` runs at the START of every venv step, before its hit check. Under the lock it touches the
  venv's ``.hstack-venv-last-use`` stamp when the venv exists (it never creates the venv). From then on no
  collector selects it, because a collector reads the stamps under the same lock. If a collector renamed the
  venv first, there is nothing to stamp, the step's own hit check finds no venv, and it rebuilds (a miss).
* ``--root ROOT --keep VENV`` collects, on a cache MISS before the step builds. Under the lock it reads every
  stamp and renames each venv last used more than ``--max-age-hours`` ago aside (``.gc-<name>-<pid>``); it then
  releases the lock and deletes the aside dirs. A dir left aside by a collector that died is deleted by the next.

**Only the managed root is ever touched.** Every step keeps its venvs under ``~/.cache/hstack-ci-venv-v2``
(``MANAGED_ROOT_NAME``), never the legacy ``hstack-ci-venv``: a run of a revision older than this protocol still
uses legacy venvs without acquiring them, so a stamp in a SHARED root would not prove that every reader takes the
lock. Both modes refuse any other root (exit 2), and the legacy root is never scanned.

**Only a stamped venv is ever collected.** Its stamp says it is used through this protocol, so every use of it
takes the lock first. An unstamped venv (built before this existed, or by a step that does not acquire yet) is
kept and counted: such a step could be between its hit check and its use, and nothing can coordinate with it.

**Never deleted:** the job's own ``--keep`` venv, a symlink, an entry without ``pyvenv.cfg``, an unstamped venv.
**Failures are said:** a venv that cannot be moved or fully deleted prints a ``::warning::`` naming it and is not
counted as deleted. A collector that cannot get the lock within ``LOCK_WAIT_SECONDS`` collects nothing and says
so; an acquire that cannot get it fails (exit 75), since using the venv unlocked could lose it mid-job.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import shutil
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

DEFAULT_MAX_AGE_HOURS = 24.0
ASIDE_PREFIX = ".gc-"
LAST_USE_STAMP = ".hstack-venv-last-use"
LOCK_NAME = ".hstack-venv-cache.lock"
#: The only cache root either mode works in; its readers all run this protocol (see the module docstring).
MANAGED_ROOT_NAME = "hstack-ci-venv-v2"
EXIT_NOT_MANAGED = 2
#: A collector holds the lock only for one scan and a few renames, so a wait this long means a hung holder.
LOCK_WAIT_SECONDS = 120.0
EXIT_LOCK_TIMEOUT = 75


def _warn(message: str) -> None:
    print(f"::warning::ci-venv-cache-gc: {message}", flush=True)


@contextmanager
def cache_lock(root: Path, wait: float = LOCK_WAIT_SECONDS) -> Iterator[bool]:
    """Hold the cache lock; yields False (holding nothing) when it is not free within ``wait`` seconds."""
    with open(root / LOCK_NAME, "a+", encoding="utf-8") as handle:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.2)
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def acquire(venv: Path, wait: float = LOCK_WAIT_SECONDS) -> int:
    """Stamp ``venv`` as in use under the lock, when it exists; 75 when the lock is not free in time."""
    if not venv.parent.is_dir():
        return 0
    with cache_lock(venv.parent, wait) as held:
        if not held:
            print(f"ci-venv-cache-gc: could not lock {venv.parent / LOCK_NAME} within {wait:g} s; refusing to use "
                  f"{venv.name} unlocked, a collector could delete it mid-job", file=sys.stderr, flush=True)
            return EXIT_LOCK_TIMEOUT
        if (venv / "pyvenv.cfg").is_file():
            (venv / LAST_USE_STAMP).touch()
    return 0


def stale_venvs(root: Path, keep: Path, max_age_seconds: float, now: float) -> tuple[list[tuple[Path, float]], int]:
    """Stamped venvs under ``root`` other than ``keep`` last used over ``max_age_seconds`` ago, and how many
    venvs were kept because they carry no stamp. Call it under the lock."""
    stale: list[tuple[Path, float]] = []
    unstamped = 0
    kept = keep.resolve()
    for entry in sorted(root.iterdir()):
        if entry.name.startswith(ASIDE_PREFIX) or entry.is_symlink() or not entry.is_dir():
            continue
        if entry.resolve() == kept or not (entry / "pyvenv.cfg").is_file():
            continue
        stamp = entry / LAST_USE_STAMP
        if not stamp.is_file():
            unstamped += 1
        elif now - stamp.stat().st_mtime > max_age_seconds:
            stale.append((entry, now - stamp.stat().st_mtime))
    return stale, unstamped


def set_aside(venv: Path) -> Path | None:
    """Rename ``venv`` aside so no step can find it; None when it cannot move."""
    aside = venv.with_name(f"{ASIDE_PREFIX}{venv.name}-{os.getpid()}")
    try:
        os.rename(venv, aside)
    except OSError as exc:
        _warn(f"could not set {venv} aside ({exc}); it stays until the next collection")
        return None
    return aside


def delete(aside: Path) -> bool:
    """Delete an aside dir; False, with a warning naming what is left, when any part of it could not go."""
    errors: list[str] = []

    def report(_function: object, path: str, exc: BaseException) -> None:
        if not isinstance(exc, FileNotFoundError):
            errors.append(f"{path}: {exc}")

    shutil.rmtree(aside, onexc=report)
    if errors:
        _warn(f"{aside} was only partly deleted ({len(errors)} error(s), first: {errors[0]}); "
              "the next collection retries it")
    return not errors


def _abandoned(aside: Path) -> bool:
    """An aside dir whose collector (the pid ending its name) is gone; a live one is still deleting it."""
    pid = aside.name.rsplit("-", 1)[-1]
    if not pid.isdigit():
        return True
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def collect(root: Path, keep: Path, max_age_hours: float, now: float) -> tuple[int, int] | None:
    """(venvs deleted, unstamped venvs kept), or None when the lock was not free in time."""
    with cache_lock(root) as held:
        if not held:
            return None
        stale, unstamped = stale_venvs(root, keep, max_age_hours * 3600, now)
        moved = [(aside, venv, age) for venv, age in stale if (aside := set_aside(venv)) is not None]
    deleted = 0
    leftovers = set(root.glob(f"{ASIDE_PREFIX}*")) - {aside for aside, _, _ in moved}
    for leftover in sorted(path for path in leftovers if _abandoned(path)):
        if delete(leftover):
            print(f"ci-venv-cache-gc: removed {leftover.name}, left by a collection that did not finish", flush=True)
    for aside, venv, age in moved:
        if delete(aside):
            deleted += 1
            print(f"ci-venv-cache-gc: deleted {venv.name} (last used {age / 3600:.0f} h ago)", flush=True)
    return deleted, unstamped


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--acquire", metavar="VENV", help="stamp this venv as in use, under the cache lock")
    parser.add_argument("--root", help="the venv cache directory to collect, e.g. ~/.cache/hstack-ci-venv-v2")
    parser.add_argument("--keep", help="with --root: this job's own venv dir, never deleted")
    parser.add_argument("--max-age-hours", type=float, default=DEFAULT_MAX_AGE_HOURS)
    args = parser.parse_args(argv)
    if bool(args.acquire) == bool(args.root) or bool(args.root) != bool(args.keep):
        parser.error("give either --acquire VENV, or --root ROOT with --keep VENV")
    if args.max_age_hours <= 0:
        parser.error(f"--max-age-hours must be positive, got {args.max_age_hours}")
    return args


def _managed(root: Path) -> bool:
    """Whether ``root`` is the managed cache root; says why not when it is not."""
    if root.name == MANAGED_ROOT_NAME and not root.is_symlink():
        return True
    print(f"ci-venv-cache-gc: {root} is not a `{MANAGED_ROOT_NAME}` cache root (real directory required); refusing to touch it, since a run "
          "of an older revision may use its venvs without the acquire", file=sys.stderr, flush=True)
    return False


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    if args.acquire:
        return acquire(Path(args.acquire)) if _managed(Path(args.acquire).parent) else EXIT_NOT_MANAGED
    root = Path(args.root)
    if not _managed(root):
        return EXIT_NOT_MANAGED
    if not root.is_dir():
        print(f"ci-venv-cache-gc: {root} does not exist yet; nothing to collect", flush=True)
        return 0
    result = collect(root, Path(args.keep), args.max_age_hours, time.time())
    if result is None:
        _warn(f"could not lock {root / LOCK_NAME} within {LOCK_WAIT_SECONDS:g} s; nothing collected this time")
        return 0
    print(f"ci-venv-cache-gc: {result[0]} venv(s) unused for over {args.max_age_hours:g} h deleted under {root}; "
          f"{result[1]} unstamped venv(s) kept (no {LAST_USE_STAMP}: not used through this protocol yet)",
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
