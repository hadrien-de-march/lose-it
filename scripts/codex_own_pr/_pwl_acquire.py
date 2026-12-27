"""Split out of pr_writer_lease to keep both under the size cap (#1489); pr_writer_lease re-exports
these names.
"""

from __future__ import annotations

import importlib
import os
import sys
import time
import uuid
from collections.abc import Callable
from types import ModuleType
from typing import Any, TextIO

from codex_own_pr._pwl_config import (
    _INIT_PID,
    DEFAULT_TTL_SECONDS,
    HEARTBEAT_LOOP_DEFAULT_INTERVAL_SECONDS,
    HEARTBEAT_LOOP_EXIT_DEADLINE,
    HEARTBEAT_LOOP_EXIT_OWNER_DEAD,
    LEASE_TOKEN_ENV,
    LeaseConflict,
    LeaseNotOwned,
    PRWriterLease,
    _detect_repo_root,
    _metadata_path,
    _read_lease_json,
    _repo_identity,
    format_holder,
    repo_digest,
)
from codex_own_pr._pwl_share import shared_beat, shared_taking
from codex_own_pr._pwl_store import (
    _acquire_mutexes,
    _atomic_write_json,
    _default_owner,
    _effective_owner_pid,
    _holder_command,
    _lease_is_live,
    _lease_owner_definitely_dead,
    _move_dead_leases_aside,
    _release_mutexes,
    lease_paths,
)


def _seam() -> ModuleType:
    """``codex_own_pr.pr_writer_lease``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.pr_writer_lease")


@shared_taking
def acquire_lease(
    *, repo_root: str, pr_number: int, owner: str = "", engine: str = "", holder_kind: str = "",
    ttl_seconds: int = DEFAULT_TTL_SECONDS, command: str = "", owner_pid: int | None = None,
) -> PRWriterLease:
    # ``owner_pid`` records the LONG-LIVED caller's PID rather than the
    # ``python3 pr-writer-lease.py acquire`` subprocess PID, which exits
    # the moment this function returns. Bash daemons that shell out to
    # the CLI must pass ``--owner-pid "$$"`` (forwarded here); otherwise
    # the recorded PID belongs to a dead process and the next poll's
    # ``_lease_owner_definitely_dead`` correctly observes it as dead,
    # silently authorising a takeover that races the still-running
    # caller. Origin: multi-session lease-thrash on 2026-05-22 that
    # blocked every hstack PR for ~3 hours.
    # Resolve the pid that will ACTUALLY be recorded BEFORE validating it, so
    # the guards below judge the recorded value however it was obtained. When
    # they only inspected the explicit argument, a caller that IS init could
    # reach the immortal-lease state simply by omitting ``owner_pid``: the
    # fallback wrote pid 1, and the liveness probes then report that owner as
    # dead, so a competing acquirer or the sweeper removes an ACTIVE lease and
    # exclusive-writer protection is gone.
    effective_owner_pid = _effective_owner_pid(owner_pid)
    repo_root = _detect_repo_root(repo_root)
    paths = lease_paths(repo_root, pr_number)
    path = paths[0]
    acquired_mutexes = _acquire_mutexes(paths)
    try:
        existing_by_path = [(candidate, _read_lease_json(_metadata_path(candidate))) for candidate in paths]
        for _candidate_path, existing in existing_by_path:
            if existing is not None and _lease_is_live(existing):
                raise LeaseConflict(existing)
        _move_dead_leases_aside(existing_by_path)
        os.makedirs(path, exist_ok=False)
        metadata = _new_lease_metadata(
            repo_root, pr_number, owner=owner, engine=engine, holder_kind=holder_kind,
            ttl_seconds=ttl_seconds, command=command, pid=effective_owner_pid,
        )
        _atomic_write_json(_metadata_path(path), metadata)
        return PRWriterLease(pr_number=pr_number, repo_root=repo_root, path=path, token=metadata["token"],
                             metadata=metadata)
    finally:
        _release_mutexes(acquired_mutexes)


def _new_lease_metadata(
    repo_root: str, pr_number: int, *, owner: str, engine: str, holder_kind: str,
    ttl_seconds: int, command: str, pid: int,
) -> dict[str, Any]:
    token = uuid.uuid4().hex
    now = _seam()._now()
    real_root, origin_url, git_common_dir = _repo_identity(repo_root)
    return {
        "token": token,
        "repo_root": real_root,
        "origin_url": origin_url,
        "git_common_dir": git_common_dir,
        "repo_digest": repo_digest(repo_root),
        "pr_number": pr_number,
        "owner": owner or _default_owner(),
        "engine": engine or os.environ.get("OWN_PR_DAEMON_ENGINE", "") or "manual",
        "holder_kind": holder_kind or "manual",
        "pid": pid,
        "host": _seam()._hostname(),
        "acquired_at": now,
        "acquired_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "heartbeat_at": now,
        "ttl_seconds": int(ttl_seconds),
        "command": command or _holder_command(),
    }


def _require_owned(path: str, token: str) -> dict[str, Any]:
    metadata = _read_lease_json(_metadata_path(path))
    if metadata is None:
        raise LeaseNotOwned(f"no active PR writer lease at {path}")
    if metadata.get("token") != token:
        raise LeaseNotOwned(
            f"lease token mismatch at {path}; active holder: {format_holder(metadata)}"
        )
    return metadata


def _require_owned_lease_path(paths: list[str], token: str) -> tuple[str, dict[str, Any]]:
    first_metadata: tuple[str, dict[str, Any]] | None = None
    for path in paths:
        metadata = _read_lease_json(_metadata_path(path))
        if metadata is None:
            continue
        if first_metadata is None:
            first_metadata = (path, metadata)
        if metadata.get("token") == token:
            return path, metadata
    if first_metadata is None:
        raise LeaseNotOwned(f"no active PR writer lease at {paths[0]}")
    path, metadata = first_metadata
    raise LeaseNotOwned(
        f"lease token mismatch at {path}; active holder: {format_holder(metadata)}"
    )


@shared_beat
def heartbeat_lease(*, repo_root: str, pr_number: int, token: str) -> dict[str, Any]:
    repo_root = _detect_repo_root(repo_root)
    paths = lease_paths(repo_root, pr_number)
    acquired_mutexes = _acquire_mutexes(paths)
    try:
        path, metadata = _require_owned_lease_path(paths, token)
        metadata["heartbeat_at"] = _seam()._now()
        metadata["heartbeat_at_iso"] = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(metadata["heartbeat_at"])
        )
        _atomic_write_json(_metadata_path(path), metadata)
        return metadata
    finally:
        _release_mutexes(acquired_mutexes)


def run_heartbeat_loop(
    *, repo_root: str, pr_number: int, token: str,
    interval_seconds: float = HEARTBEAT_LOOP_DEFAULT_INTERVAL_SECONDS, max_seconds: float | None = None,
    out: TextIO | None = None, sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Refresh a held lease on an interval until a TERMINAL state, then exit.

    This is the ONLY sanctioned way to keep a long-held lease warm. Hand-rolled
    shell loops (``while true; do … heartbeat …; sleep 300; done &``) observe no
    terminal state at all: backgrounded by an agent session and orphaned to PID
    1, they outlive the session, the lease, and the PR. Origin: a loop exactly
    that shape heartbeated QTP PR #2477 for 15 days after the PR merged and the
    lease was released (discovered 2026-06-10) — every beat failing rc=1 into
    ``| head -1`` while the loop ignored the exit code.

    Terminal states, checked every cycle BEFORE beating:

    * lease gone (released or swept) → exit 0, ownership ended cleanly;
    * token mismatch (lease re-acquired by another holder) → exit 0;
    * recorded owner PID provably dead on this host → exit
      ``HEARTBEAT_LOOP_EXIT_OWNER_DEAD`` (3) WITHOUT beating — a beat would
      keep a dead-owner lease looking warm and mask the crash from
      ``sweep-broken-pid-leases``;
    * runtime deadline reached → exit ``HEARTBEAT_LOOP_EXIT_DEADLINE`` (4).
      ``max_seconds`` defaults to the lease's own ``ttl_seconds``: a heartbeat
      loop outliving the ownership TTL means the owner forgot it, not that
      ownership genuinely continues. Extend explicitly if it does.

    The owner-PID terminal state is what ties the loop's lifetime to the
    session that spawned it: acquire with ``--owner-pid "$$"``, background
    ``heartbeat-loop`` from that same shell, and the loop self-terminates
    within one interval of the shell dying. Worst-case zombie lifetime drops
    from unbounded to one TTL.
    """
    stream = out if out is not None else sys.stdout
    prefix = f"hstack/pr-writer-lease: heartbeat-loop: PR #{pr_number}:"
    argument_error = _heartbeat_loop_argument_error(prefix, token, interval_seconds, max_seconds)
    if argument_error:
        print(argument_error, file=stream)
        return 1
    repo_root = _detect_repo_root(repo_root)
    deadline: float | None = None
    while True:
        owned, other = _lease_for_token(repo_root, pr_number, token)
        terminal = _heartbeat_terminal_state(prefix, owned, other)
        if terminal is not None:
            print(terminal[1], file=stream)
            return terminal[0]
        assert owned is not None  # _heartbeat_terminal_state returned None, so a lease is owned
        deadline = _heartbeat_loop_deadline(deadline, max_seconds, owned)
        # The deadline is a TERMINAL state and must gate the beat, not follow
        # it: beating first would re-freshen an exhausted-budget lease for
        # another TTL (deferred MEDIUM, hstack#1169).
        if _seam()._now() >= deadline:
            print(_heartbeat_deadline_message(prefix, max_seconds), file=stream)
            return HEARTBEAT_LOOP_EXIT_DEADLINE
        vanished = _beat_then_wait(repo_root, pr_number, token, prefix, deadline, interval_seconds, sleep)
        if vanished:
            print(vanished, file=stream)
            return 0


def _heartbeat_loop_deadline(deadline: float | None, max_seconds: float | None, owned: dict[str, Any]) -> float:
    """The loop's fixed deadline, set on the first owned cycle from --max-seconds or the lease TTL."""
    if deadline is not None:
        return deadline
    return _seam()._now() + (
        max_seconds if max_seconds is not None else float(owned.get("ttl_seconds") or DEFAULT_TTL_SECONDS)
    )


def _beat_then_wait(
    repo_root: str, pr_number: int, token: str, prefix: str, deadline: float, interval_seconds: float,
    sleep: Callable[[float], None],
) -> str:
    """Beat once, then sleep toward the next cycle; the exit message when the lease vanished mid-beat."""
    try:
        _seam().heartbeat_lease(repo_root=repo_root, pr_number=pr_number, token=token)
    except LeaseNotOwned as exc:
        return f"{prefix} lease vanished mid-beat ({exc}) — ownership ended; exiting cleanly."
    remaining = deadline - _seam()._now()
    # The beat itself may have consumed the rest of the budget; a
    # non-positive remainder must skip the sleep (time.sleep raises on
    # negative values) and let the next cycle exit on the deadline check.
    if remaining > 0:
        sleep(min(interval_seconds, remaining))
    return ""


def _heartbeat_loop_argument_error(
    prefix: str, token: str, interval_seconds: float, max_seconds: float | None
) -> str:
    if not token:
        return (
            f"{prefix} no lease token given — pass --token or export "
            f"{LEASE_TOKEN_ENV}; refusing to guess which lease to keep warm."
        )
    if interval_seconds <= 0:
        return f"{prefix} interval_seconds must be positive; got {interval_seconds!r}."
    if max_seconds is not None and max_seconds <= 0:
        return f"{prefix} max_seconds must be positive; got {max_seconds!r}."
    return ""


def _lease_for_token(
    repo_root: str, pr_number: int, token: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """``(the lease this token owns, else None; the first other lease seen, else None)``."""
    other: dict[str, Any] | None = None
    for path in lease_paths(repo_root, pr_number):
        metadata = _read_lease_json(_metadata_path(path))
        if metadata is None:
            continue
        if metadata.get("token") == token:
            return metadata, other
        if other is None:
            other = metadata
    return None, other


def _heartbeat_terminal_state(
    prefix: str, owned: dict[str, Any] | None, other: dict[str, Any] | None
) -> tuple[int, str] | None:
    """``(exit code, message)`` when the loop must stop BEFORE beating: lease gone or moved on, owner dead."""
    if owned is None:
        if other is not None:
            return 0, (
                f"{prefix} lease is now held by {format_holder(other)} "
                "(token mismatch) — ownership moved on; exiting cleanly."
            )
        return 0, (
            f"{prefix} lease is gone (released or swept) — ownership "
            "ended; exiting cleanly."
        )
    if _lease_owner_definitely_dead(owned):
        return HEARTBEAT_LOOP_EXIT_OWNER_DEAD, (
            f"{prefix} lease owner pid={owned.get('pid')} on "
            f"host={owned.get('host')} is dead — refusing to keep a "
            "dead-owner lease warm; exiting WITHOUT beating so "
            "sweep/takeover machinery can reclaim it. If ownership "
            'continues, re-acquire with --owner-pid "$$" from the live '
            "holder."
        )
    return None


def _heartbeat_deadline_message(prefix: str, max_seconds: float | None) -> str:
    return (
        f"{prefix} runtime deadline reached "
        f"({'--max-seconds' if max_seconds is not None else 'lease ttl_seconds'} "
        f"budget exhausted) — exiting WITHOUT beating; if ownership "
        "genuinely continues, re-launch heartbeat-loop deliberately "
        "with --max-seconds."
    )


def _require_rehome_pid(new_owner_pid: int) -> None:
    if new_owner_pid <= 0:
        raise ValueError(
            f"new_owner_pid must be a positive integer; got {new_owner_pid!r}"
        )
    if new_owner_pid == _INIT_PID:
        raise ValueError(
            f"new_owner_pid must not be {_INIT_PID} (init/launchd): re-homing "
            "a lease onto init makes it immortal — see the acquire path for "
            "why no liveness probe can ever retire it."
        )


def reassign_lease_owner_pid(
    *,
    repo_root: str,
    pr_number: int,
    token: str,
    new_owner_pid: int,
) -> dict[str, Any]:
    """Re-home an owned lease to ``new_owner_pid`` on THIS host (hstack#1150).

    The PR-writer lease's owner pid is normally the long-lived daemon/loop, NOT
    the per-PR WRITER child (a separate session). When an orphaned loop is reaped
    but its writer is still pushing, the lease is left owned by the now-DEAD loop
    pid — and ``_lease_owner_definitely_dead`` makes a same-host dead-owner lease
    immediately not-live, so a fresh ``acquire_lease`` would steal it out from
    under the live writer and start a SECOND writer (the double-writer race).

    Re-homing the lease to the live WRITER's pid hands it to the standard
    staleness machinery: it stays live while that pid is alive (``os.kill(pid,
    0)`` succeeds) and becomes reclaimable the instant the writer exits — no
    bespoke retain bookkeeping and no 6h-TTL wait. Refreshes the heartbeat so the
    TTL clock restarts from the hand-off. Raises ``LeaseNotOwned`` if the token
    does not match the live lease.
    """
    _require_rehome_pid(new_owner_pid)
    repo_root = _detect_repo_root(repo_root)
    paths = lease_paths(repo_root, pr_number)
    acquired_mutexes = _acquire_mutexes(paths)
    try:
        path, metadata = _require_owned_lease_path(paths, token)
        metadata["pid"] = new_owner_pid
        metadata["host"] = _seam()._hostname()
        metadata["heartbeat_at"] = _seam()._now()
        metadata["heartbeat_at_iso"] = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(metadata["heartbeat_at"])
        )
        _atomic_write_json(_metadata_path(path), metadata)
        return metadata
    finally:
        _release_mutexes(acquired_mutexes)
