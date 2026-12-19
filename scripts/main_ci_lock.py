#!/usr/bin/env python3
"""ONE host-wide lock for the ONE Main CI full-run slot, and atomic file writes.

A push-light Main CI keeps every non-push run in a single ``-full`` concurrency
group, and GitHub keeps at most one pending run per group — a new entrant
CANCELS what is there, executing runs included. So "read the slot, then
dispatch" is a read-modify-write on a shared resource, and so is every append
to the batch ledger (porting-program Prompt 14). Unsynchronised, both lose:

  * two deciders that survey concurrently BOTH see a free slot and BOTH
    dispatch, and the second evicts the first mid-flight — the failure the
    one-slot mechanism exists to prevent;
  * a ledger "read, test, append" interleaved with a "read, filter, rewrite"
    ERASES a SHA appended in between, declaring a merge verified by no run.

Both windows close if exactly one process at a time may hold the decision:
every entry point that surveys, dispatches, or read-modify-writes the ledger
takes :func:`slot_lock`.

WHERE THE LOCK LIVES. In the directory ``.hstack.yaml`` names as
``main_ci.slot_lock_dir`` — one directory per repository, shared by every
dispatcher on the host. There is no default: two repositories defaulting to one
path would serialise each other's unrelated slots, and a per-caller default
would not serialise anything. Unset, :func:`lock_path` refuses loudly.
``MAIN_CI_SLOT_LOCK`` names the lock FILE directly (an absolute path) and wins
over the knob, so a test never touches an operator's real lock.

RESIDUAL, stated plainly: this is a lock on ONE HOST. A dispatcher on another
host, or a human running ``gh workflow run`` by hand, is outside it. Nothing
local can prevent that, so ``main_ci_slot.evicted_unseen_runs`` MITIGATES it:
after dispatching, a caller re-reads the slot and reports any job-bearing run
that was absent from its pre-dispatch survey and is now cancelled.

The lock is an ``fcntl.flock``, so the KERNEL releases it when the holder
exits: a crashed process leaves no stale lock to break. It is re-entrant WITHIN
one process — the decider holds it while calling ledger helpers that take it
again — and the bounded wait FAILS LOUD naming the holder's pid, host, age and
command rather than skipping the work it was meant to protect. The re-entrancy
counter is per-process state, so one process must not share a hold across
threads.

The donor called this lock the BATCH lock; its callers' names for it —
:func:`batch_lock` (no config argument: :func:`main_ci_policy.default_config_path`)
and :data:`BatchLockBusy` — are aliases of the same lock, not a second one.

Ported from the porting program's donor ``main_ci_lock.py`` by Prompt 13 of
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.

Guard test: tests/test_main_ci_lock.py
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import math
import os
import socket
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import main_ci_policy  # noqa: E402

#: The lock file inside ``main_ci.slot_lock_dir``.
LOCK_FILE_NAME = "main-ci-slot.lock"
#: The bounded wait. Above a decider's own worst case (a survey plus a
#: post-dispatch read-back), so a normal queue behind another merge waits — but
#: bounded, because a wait with no deadline reads as a hung merge.
DEFAULT_WAIT_SEC = 300.0
#: How often the bounded wait retries ``LOCK_EX | LOCK_NB``.
POLL_SEC = 0.25

LOCK_ENV = "MAIN_CI_SLOT_LOCK"
WAIT_ENV = "MAIN_CI_SLOT_LOCK_WAIT_SEC"


class SlotLockBusy(RuntimeError):
    """The bounded wait expired. NEVER a reason to proceed unsynchronised."""


class SlotLockConfigError(RuntimeError):
    """Where the lock lives, or how long to wait for it, cannot be determined."""


class _Hold:
    """This process's hold: which lock file, how deeply re-entered, by which pid, on which descriptor."""

    path: Path | None = None
    depth: int = 0
    owner: int = 0
    fd: int = -1


_HOLD = _Hold()


def _forget_inherited_hold() -> None:
    """Run in every child ``fork()`` makes: the hold it copied is the PARENT's.

    Without this a child calling :func:`slot_lock` would read the copied depth
    as its own hold and enter at once — two processes inside the lock. The
    child's copy of the descriptor is CLOSED, never unlocked: closing one
    duplicate leaves the parent's lock held, and the child then no longer pins
    the lock open should the parent die first.
    """
    fd = _HOLD.fd
    _HOLD.path, _HOLD.depth, _HOLD.owner, _HOLD.fd = None, 0, 0, -1
    if fd >= 0:
        os.close(fd)


os.register_at_fork(after_in_child=_forget_inherited_hold)


def slot_lock_dir(config_path: Path) -> Path:
    """The directory ``main_ci.slot_lock_dir`` names, expanded.

    Shared by the lock file and anything else that needs ONE host-wide
    directory agreed with every dispatcher — Prompt 14's batch ledger, most of
    all: a ledger in a different directory from the lock that serialises its
    writes would just be a second per-caller default, which serialises nothing.
    """
    try:
        policy = main_ci_policy.load_policy(config_path)
    except main_ci_policy.PolicyError as exc:
        raise SlotLockConfigError(str(exc)) from exc
    if policy.slot_lock_dir is None:
        raise SlotLockConfigError(
            f"{config_path}: `main_ci.slot_lock_dir` is not set, so no host directory is agreed "
            f"for the ONE full-run slot lock (or the files that share its directory, like the batch "
            f"ledger). Set it (absolute or ~/, one per repository); nothing is surveyed, dispatched "
            f"or ledgered without it."
        )
    return Path(policy.slot_lock_dir).expanduser()


def lock_path(config_path: Path | None = None) -> Path:
    """The lock file: ``MAIN_CI_SLOT_LOCK``, else ``<main_ci.slot_lock_dir>/main-ci-slot.lock``."""
    raw = os.environ.get(LOCK_ENV, "")
    if raw:
        override = Path(raw).expanduser()
        if not override.is_absolute():
            raise SlotLockConfigError(
                f"{LOCK_ENV}={raw!r} is not an absolute path; a relative lock file would resolve "
                f"against each caller's working directory and serialise nothing."
            )
        return override
    if config_path is None:
        raise SlotLockConfigError(
            f"no Main CI slot lock is configured: pass the repository's .hstack.yaml (which sets "
            f"`main_ci.slot_lock_dir`) or set {LOCK_ENV} to an absolute lock file path."
        )
    return slot_lock_dir(config_path) / LOCK_FILE_NAME


def lock_wait_sec() -> float:
    """The bounded wait, from ``MAIN_CI_SLOT_LOCK_WAIT_SEC`` or the default."""
    raw = os.environ.get(WAIT_ENV, "")
    if raw == "":
        return DEFAULT_WAIT_SEC
    try:
        value = float(raw)
    except ValueError as exc:
        raise SlotLockConfigError(f"{WAIT_ENV}={raw!r} is not a number: {exc}") from exc
    if not math.isfinite(value) or value < 0:
        raise SlotLockConfigError(f"{WAIT_ENV}={raw!r} must be a finite number of seconds >= 0.")
    return value


def stamp_holder(fd: int) -> None:
    """Record WHO holds the lock file open on ``fd``, so a waiter can name them.

    Public so a lock held for a process's whole life (the converger's, Prompt
    15) is describable by the same :func:`describe_holder`.
    """
    text = (
        f"pid={os.getpid()}\n"
        f"host={socket.gethostname()}\n"
        f"acquired={dt.datetime.now(dt.UTC).isoformat()}\n"
        f"command={' '.join(sys.argv)}\n"
    )
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, text.encode("utf-8"))
    os.fsync(fd)


def _age_of(stamped: str) -> str:
    if not stamped:
        return "UNKNOWN (no acquired= stamp)"
    try:
        acquired = dt.datetime.fromisoformat(stamped)
    except ValueError:
        return f"UNKNOWN ({stamped!r} is not an ISO timestamp)"
    if acquired.tzinfo is None:
        return f"UNKNOWN ({stamped!r} carries no timezone)"
    return f"{(dt.datetime.now(dt.UTC) - acquired).total_seconds():.0f}s"


def describe_holder(path: Path) -> str:
    """``held by pid … on host …, age …, command …`` from the lock file's stamp.

    An unstamped or unreadable file is reported AS SUCH — "holder unknown" is a
    different fact from "pid 123".
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"holder UNKNOWN — {path} is unreadable: {exc}"
    fields = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
    if "pid" not in fields:
        return f"holder UNKNOWN — {path} carries no pid stamp (raw: {raw[:120]!r})"
    return (
        f"held by pid {fields['pid']} on host {fields.get('host', '<unstamped>')}"
        f", age {_age_of(fields.get('acquired', ''))}"
        f", command {fields.get('command', '<unstamped>')!r}"
    )


def _acquire(fd: int, path: Path, wait_sec: float) -> None:
    """Take the exclusive lock within ``wait_sec``, or raise naming the holder.

    ``wait_sec`` is checked HERE, whoever supplied it: a NaN or infinite
    deadline is never reached, which would turn the bounded wait into a hang.
    """
    if not math.isfinite(wait_sec) or wait_sec < 0:
        raise SlotLockConfigError(
            f"the Main CI slot lock {path}: wait_sec={wait_sec!r} must be a finite number of seconds "
            f">= 0; an unbounded wait is a hang, not a lock."
        )
    deadline = time.monotonic() + wait_sec
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            pass
        if time.monotonic() >= deadline:
            raise SlotLockBusy(
                f"the Main CI slot lock {path} is still held after waiting {wait_sec:g}s — "
                f"{describe_holder(path)}. Nothing was surveyed, dispatched or written. "
                f"Raise {WAIT_ENV} or wait for that process to exit."
            )
        time.sleep(POLL_SEC)


@contextlib.contextmanager
def _reentered(path: Path) -> Iterator[Path]:
    if _HOLD.path != path:
        raise SlotLockConfigError(
            f"this process already holds the slot lock {_HOLD.path} and was asked for a DIFFERENT "
            f"one ({path}) inside it; two slot locks in one process is a lock-ordering deadlock "
            f"waiting for a second process, so it is refused."
        )
    entered_by = os.getpid()
    _HOLD.depth += 1
    try:
        yield path
    finally:
        # A fork() child unwinding a block its parent entered must not touch the
        # state the fork hook reset: only the process that entered decrements.
        if os.getpid() == entered_by:
            _HOLD.depth -= 1


def _release(fd: int) -> None:
    """Unlock and close — in the OWNING process only.

    ``flock(LOCK_UN)`` on ANY duplicate of the descriptor releases the lock, so a
    forked child leaving the block must not run it: that would free the
    parent's lock while the parent still acts under it. The fork hook
    (:func:`_forget_inherited_hold`) has already closed the child's copy, which —
    unlike an unlock — leaves the parent's hold intact.
    """
    if _HOLD.owner != os.getpid():
        return
    _HOLD.path, _HOLD.depth, _HOLD.owner, _HOLD.fd = None, 0, 0, -1
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def slot_lock(config_path: Path | None = None, wait_sec: float | None = None) -> Iterator[Path]:
    """Hold the host-wide slot lock for the duration of the block."""
    path = lock_path(config_path)
    if _HOLD.depth:
        with _reentered(path):
            yield path
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        _acquire(fd, path, lock_wait_sec() if wait_sec is None else wait_sec)
    except BaseException:
        os.close(fd)
        raise
    _HOLD.path, _HOLD.depth, _HOLD.owner, _HOLD.fd = path, 1, os.getpid(), fd
    try:
        stamp_holder(fd)
        yield path
    finally:
        _release(fd)


#: The donor callers' name for :class:`SlotLockBusy` (its batch decider catches it).
BatchLockBusy = SlotLockBusy


@contextlib.contextmanager
def batch_lock(wait_sec: float | None = None) -> Iterator[Path]:
    """:func:`slot_lock` on the checkout's own ``.hstack.yaml`` — the donor callers'
    argument-free form (its batch decider and ledger). ``MAIN_CI_SLOT_LOCK`` still wins."""
    with slot_lock(main_ci_policy.default_config_path(), wait_sec) as path:
        yield path


def write_lines_atomically(path: Path, lines: Sequence[str]) -> None:
    """Replace ``path`` with ``lines``, one per line, via a same-directory rename.

    A concurrent READER sees the whole old content or the whole new content,
    never a truncated file, and a crash mid-write leaves the previous content
    intact. The lock orders the writers; this makes each write indivisible.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("".join(f"{line}\n" for line in lines))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
