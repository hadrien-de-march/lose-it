"""Split out of pr_writer_lease to keep both under the size cap (#1489); pr_writer_lease re-exports
these names.
"""

from __future__ import annotations

import contextlib
import errno
import importlib
import os
import shutil
import signal
import sys
import threading
from dataclasses import dataclass
from types import ModuleType
from typing import Any, TextIO

from codex_own_pr._pwl_acquire import (
    acquire_lease,
)
from codex_own_pr._pwl_config import (
    ACQUIRE_FAILED_ENV,
    DEFAULT_TTL_SECONDS,
    HEARTBEAT_LOOP_DEFAULT_INTERVAL_SECONDS,
    LEASE_PATH_ENV,
    LEASE_PR_ENV,
    LEASE_REPO_ENV,
    LEASE_TOKEN_ENV,
    LeaseNotOwned,
    PRWriterLease,
    _base_dir,
    _detect_repo_root,
    _metadata_path,
    _read_lease_json,
    format_holder,
)
from codex_own_pr._pwl_share import shared_giving_back
from codex_own_pr._pwl_store import (
    _acquire_mutexes,
    _lease_heartbeat_at,
    _lease_is_live,
    _lease_owner_definitely_dead,
    _lease_ttl,
    _release_mutexes,
    lease_paths,
)


def _seam() -> ModuleType:
    """``codex_own_pr.pr_writer_lease``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.pr_writer_lease")


def lease_exists(*, repo_root: str, pr_number: int) -> bool:
    """Return True if ANY lease metadata file currently exists for ``pr_number``
    (regardless of liveness or ownership).

    hstack#1150: lets a failed re-home distinguish "the lease is gone" (the
    writer benignly self-released it on exit — nothing to protect) from "a lease
    is still present but could not be re-homed off the dead owner" (genuinely
    stealable under a live writer — fail loud). ``reassign_lease_owner_pid``
    raises ``LeaseNotOwned`` for BOTH cases, so presence must be probed directly.
    """
    repo_root = _detect_repo_root(repo_root)
    for path in lease_paths(repo_root, pr_number):
        if _read_lease_json(_metadata_path(path)) is not None:
            return True
    return False


def _release_target(paths: list[str], token: str) -> str:
    """The lease dir ``token`` owns; ``""`` when no lease exists; LeaseNotOwned when another holds it."""
    existing_by_path = [
        (candidate_path, _read_lease_json(_metadata_path(candidate_path)))
        for candidate_path in paths
    ]
    live_metadata = [
        (candidate_path, metadata)
        for candidate_path, metadata in existing_by_path
        if metadata is not None
    ]
    if not live_metadata:
        return ""
    for candidate_path, metadata in live_metadata:
        if metadata.get("token") == token:
            return candidate_path
    candidate_path, metadata = live_metadata[0]
    raise LeaseNotOwned(
        f"lease token mismatch at {candidate_path}; active holder: "
        f"{format_holder(metadata)}"
    )


@shared_giving_back
def release_lease(
    *,
    repo_root: str,
    pr_number: int,
    token: str,
) -> bool:
    repo_root = _detect_repo_root(repo_root)
    paths = lease_paths(repo_root, pr_number)
    acquired_mutexes = _acquire_mutexes(paths)
    removed_lock_path = ""
    try:
        path = _release_target(paths, token)
        if not path:
            return False
        try:
            shutil.rmtree(path)
        except OSError as exc:
            raise OSError(
                f"failed to remove PR #{pr_number} writer lease at {path}: {exc}"
            ) from exc
        removed_lock_path = path
        return True
    finally:
        _release_mutexes(acquired_mutexes)
        if removed_lock_path:
            # hstack#1168: removing the lock may have left its digest dir
            # empty. Prune AFTER the mutex release — this path's own mutex
            # dir lives in the same digest dir and would otherwise keep it
            # non-empty forever.
            _prune_parent_digest_dir(removed_lock_path)


def validate_lease(*, repo_root: str, pr_number: int, token: str) -> dict[str, Any]:
    repo_root = _detect_repo_root(repo_root)
    existing_by_path = [
        (path, _read_lease_json(_metadata_path(path)))
        for path in lease_paths(repo_root, pr_number)
    ]
    live_metadata = [
        metadata for _path, metadata in existing_by_path if metadata is not None
    ]
    if not live_metadata:
        raise LeaseNotOwned(f"no active PR writer lease for PR #{pr_number}")
    for metadata in live_metadata:
        if metadata.get("token") == token:
            if not _lease_is_live(metadata):
                raise LeaseNotOwned(f"PR #{pr_number} writer lease is stale: {stale_lease_reason(metadata)}")
            return metadata
    raise LeaseNotOwned(
        f"lease token mismatch for PR #{pr_number}; active holder: "
        f"{format_holder(live_metadata[0])}"
    )


def stale_lease_reason(metadata: dict[str, Any]) -> str:
    """Say WHY a lease the caller owns is not live (hstack#1820).

    A bare "stale" reads as "someone else holds it" or "it expired", which sent
    agents hunting a phantom peer when the real cause was their own lease
    recording an owner pid that had already exited.
    """
    if _lease_owner_definitely_dead(metadata):
        return (
            f"its recorded owner pid {metadata.get('pid')} on {metadata.get('host')} is no "
            "longer running, and a lease lives only as long as its owner. Re-acquire from "
            'the shell that performs the write (or pass --owner-pid "$$"), or use '
            "'pr-writer-lease.py run <pr> -- <command>'"
        )
    return (
        f"its last heartbeat was {int(_seam()._now() - _lease_heartbeat_at(metadata))}s ago, past its "
        f"{int(_lease_ttl(metadata))}s TTL. A lease lives only while its owner heartbeats it; "
        f"a still-running recorded pid ({metadata.get('pid')} on {metadata.get('host')}) does "
        "not extend it (hstack#1681). Re-acquire, and keep a long-held lease warm with "
        "'pr-writer-lease.py heartbeat-loop <pr> --token <token> &', or use "
        "'pr-writer-lease.py run <pr> -- <command>'"
    )


@contextlib.contextmanager
def held_lease(
    *,
    repo_root: str,
    pr_number: int,
    owner: str = "",
    engine: str = "",
    holder_kind: str = "",
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    command: str = "",
    owner_pid: int | None = None,
):
    lease = acquire_lease(
        repo_root=repo_root, pr_number=pr_number, owner=owner, engine=engine, holder_kind=holder_kind,
        ttl_seconds=ttl_seconds, command=command, owner_pid=owner_pid,
    )
    try:
        yield lease
    finally:
        with contextlib.suppress(LeaseNotOwned):
            _seam().release_lease(
                repo_root=repo_root,
                pr_number=pr_number,
                token=lease.token,
            )


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _lease_env_values(lease: PRWriterLease) -> dict[str, str]:
    return {
        LEASE_TOKEN_ENV: lease.token,
        LEASE_PR_ENV: str(lease.pr_number),
        LEASE_REPO_ENV: lease.repo_root,
        LEASE_PATH_ENV: lease.path,
    }


def _print_shell_exports(lease: PRWriterLease, out: TextIO = sys.stdout) -> None:
    for key, value in _lease_env_values(lease).items():
        print(f"export {key}={_shell_quote(value)}", file=out)


def shell_acquire_failure_line(rc: object) -> str:
    """Shell text a FAILED ``acquire --format shell`` prints on stdout (hstack#1857).

    ``eval "$(... acquire ...)" && git push`` used to fail OPEN: a failed
    acquire printed nothing on stdout, ``eval ""`` returns 0, and the push ran
    with no lease held and no warning. Eval-ing this line instead ends in
    ``false``, so the eval itself is non-zero and the ``&&`` chain stops. It
    starts with ``export `` so consumer recipes that filter the output through
    ``grep '^export '`` still keep it. It deliberately does NOT clear
    ``HSTACK_PR_WRITER_LEASE_TOKEN``: a shell that already holds a lease and
    re-acquires would otherwise lose the only copy of its own token.
    """
    message = (
        f"hstack/pr-writer-lease: acquire FAILED (exit {rc}) - this shell was granted "
        "NO PR writer lease; the command chained after this eval must not run."
    )
    return f"export {ACQUIRE_FAILED_ENV}=1; printf '%s\\n' {_shell_quote(message)} >&2; false"


def _run_heartbeat_interval(ttl_seconds: float) -> float:
    # Three beats per TTL, so one slow or failed beat never lets the lease
    # expire; capped at the heartbeat-loop cadence for long TTLs.
    return max(0.1, min(ttl_seconds / 3.0, HEARTBEAT_LOOP_DEFAULT_INTERVAL_SECONDS))


class _LeaseHeartbeat:
    """Keep ``lease`` warm for as long as the ``with`` body runs.

    ``run`` waits for its command's whole process group with no deadline, so
    without beats a command outliving ``ttl_seconds`` would leave the lease
    TTL-expired - stealable by any acquirer that cannot probe this pid (another
    host) - while the group can still write. Every failed beat is reported on
    stderr as it happens AND kept in :attr:`failures`, which turns ``run``'s
    exit code non-zero (see :func:`_run_outcome`).
    """

    def __init__(self, lease: PRWriterLease, pr_number: int, ttl_seconds: float) -> None:
        self.failures: list[str] = []
        self._lease = lease
        self._pr_number = pr_number
        self._interval = _run_heartbeat_interval(ttl_seconds)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, name=f"pr-writer-lease-run-heartbeat-{pr_number}",
                                        daemon=True)

    def __enter__(self) -> _LeaseHeartbeat:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join()

    def _beat(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                _seam().heartbeat_lease(
                    repo_root=self._lease.repo_root, pr_number=self._pr_number, token=self._lease.token
                )
            except (LeaseNotOwned, OSError) as exc:
                failure = f"lease heartbeat FAILED ({type(exc).__name__}: {exc})"
                self.failures.append(failure)
                _seam()._diagnose(f"hstack/pr-writer-lease: run: PR #{self._pr_number} {failure}; the command may "
                          "no longer hold an exclusive lease.")


@dataclass(frozen=True)
class _Supervised:
    returncode: int
    failures: list[str]


def _signal_group(pgid: int, signum: int) -> None:
    # ESRCH: the group is empty. EPERM: no member is signalable by this uid, so
    # none of the command's own writers is left (Darwin killpg semantics).
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signum)


def _diagnose(message: str) -> None:
    """Write a supervision diagnostic to stderr without letting it abort the wait.

    The wait it reports on is what keeps the lease held under a live writer; an
    unwritable stderr (a closed pipe) must cost the MESSAGE, never that wait.
    """
    try:
        print(message, file=sys.stderr, flush=True)
    except (OSError, RuntimeError):
        # RuntimeError: a reentrant write, when this runs inside a signal handler
        # (a failed relay) that interrupted the main code mid-write to stderr.
        # The failure is still recorded and repeated in run's final summary.
        return


@dataclass
class _TerminalHandoff:
    """Make the command's group the terminal's foreground group while it runs.

    Without it an interactive ``argv`` in its own group is a BACKGROUND job and
    a ``git push`` credential prompt reading ``/dev/tty`` is stopped by SIGTTIN.
    Only done when this process is itself the terminal's foreground group.
    """

    fd: int

    @classmethod
    def open(cls) -> _TerminalHandoff | None:
        """The handoff for this process's controlling terminal, or None without one.

        Only ENXIO - "no controlling terminal", measured on Darwin for both a
        non-interactive shell and a ``setsid`` child, and the Linux value too -
        means there is nothing to hand over. Any other failure to open
        ``/dev/tty`` (permission, I/O) is a real fault: it propagates, before
        the command is spawned, instead of silently disabling the handoff.
        """
        try:
            fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
        except OSError as exc:
            if exc.errno == errno.ENXIO:
                return None
            raise OSError(
                exc.errno,
                f"hstack/pr-writer-lease: run: cannot open /dev/tty to hand the terminal to the command "
                f"({exc.strerror}); refusing to run it without terminal supervision",
            ) from exc
        try:
            foreground = os.tcgetpgrp(fd) == os.getpgrp()
        except BaseException:
            os.close(fd)
            raise
        if foreground:
            return cls(fd)
        os.close(fd)
        return None

    def give_to(self, pgid: int) -> None:
        self._set_foreground(pgid)
        # A tty read attempted before the handoff stopped the child; wake it.
        _signal_group(pgid, signal.SIGCONT)

    def take_back(self) -> None:
        try:
            self._set_foreground(os.getpgrp())
        finally:
            self.close()

    def close(self) -> None:
        os.close(self.fd)

    def _set_foreground(self, pgid: int) -> None:
        # tcsetpgrp from a background group raises SIGTTOU, which would stop us.
        previous = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
        try:
            os.tcsetpgrp(self.fd, pgid)
        finally:
            signal.signal(signal.SIGTTOU, previous)


def _prune_parent_digest_dir(lock_path: str) -> None:
    """Best-effort removal of the digest dir a lock removal left empty.

    Race-safe by construction: ``os.rmdir`` refuses non-empty dirs, so a
    digest dir still holding any other lock, mutex, or moved-aside lease
    survives. Only fires on dirs STRICTLY one level below the lease base
    dir — never the base dir itself (hstack#1168).
    """
    base = os.path.realpath(_base_dir())
    parent = os.path.realpath(os.path.dirname(lock_path))
    if parent == base or os.path.dirname(parent) != base:
        return
    with contextlib.suppress(OSError):
        os.rmdir(parent)
