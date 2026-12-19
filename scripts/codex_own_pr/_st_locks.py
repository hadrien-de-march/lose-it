"""Split out of state to keep both under the size cap (#1489); state re-exports these names."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict
from typing import Any, cast

from codex_own_pr._st_config import (
    PRState,
)
from codex_own_pr._st_env import (
    logger,
)
from codex_own_pr._st_scope import (
    _atomic_write_json,
    _read_json,
    _read_legacy_env_file,
    _write_legacy_env_file,
)


def read_repo_lock_metadata(lock_path: str) -> dict[str, Any] | None:
    """Read the repo lock metadata JSON, if present.

    A truncated / partially-written ``lock.json`` (a daemon crashed mid-write,
    a torn Dropbox sync) — or a legacy ``lock.env`` with a non-integer pid — is
    treated as NO usable lock rather than allowed to raise. A single corrupt
    sibling lock must NOT crash ``daemon status`` / ``stop`` while they scan the
    repo-lock dir for agent-scoped siblings (hstack#1052 review MEDIUM,
    surfaced on the KLLM 0.11.33 sync). The bad lock is logged once so it stays
    diagnosable.
    """
    try:
        result = _read_json(os.path.join(lock_path, "lock.json"))
    except (ValueError, OSError) as exc:
        # JSONDecodeError (a ValueError) on a corrupt/truncated lock.json, or an
        # OSError reading it — neither is a usable lock.
        logger.warning(
            "repo-lock %s has an unreadable/corrupt lock.json (%s: %s); "
            "treating as no lock — remove the stale lock dir if this persists.",
            lock_path, type(exc).__name__, exc,
        )
        result = None
    if isinstance(result, dict):
        return result
    return _legacy_repo_lock_metadata(lock_path)


def _legacy_repo_lock_metadata(lock_path: str) -> dict[str, Any] | None:
    """The legacy ``lock.env`` as lock metadata; ``None`` when absent, pid-less or non-integer."""
    legacy_path = os.path.join(lock_path, "lock.env")
    legacy_result = _read_legacy_env_file(legacy_path)
    if not legacy_result:
        return None

    pid = legacy_result.get("repo_daemon_pid", "")
    state_dir = legacy_result.get("repo_state_dir", "")
    repo_root = legacy_result.get("repo_root", "")
    if not pid:
        return None
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        logger.warning(
            "repo-lock %s has a non-integer legacy pid %r; treating as no lock.",
            lock_path, pid,
        )
        return None
    return {
        "pid": pid_int,
        "state_dir": state_dir,
        "repo_root": repo_root,
        "acquired_at": 0.0,
    }


def release_repo_lock(lock_path: str) -> None:
    """Release a previously acquired repo lock."""
    for lock_file in (
        os.path.join(lock_path, "lock.json"),
        os.path.join(lock_path, "lock.env"),
    ):
        try:
            os.remove(lock_file)
        except FileNotFoundError:
            pass
    try:
        os.rmdir(lock_path)
    except (FileNotFoundError, OSError):
        pass


def release_repo_lock_if_owned(lock_path: str, pid: int) -> None:
    """Release the lock unless it is provably owned by a *different* process.

    Called solely from the owning daemon's ``run_loop`` ``finally`` block with
    ``pid == os.getpid()`` (see ``daemon.py``): the daemon reached the loop only
    after ``acquire_repo_lock`` succeeded and has held this exclusive mkdir lock
    continuously since, so the dir is its own to clean up.

    A corrupt / unreadable ``lock.json`` makes ``read_repo_lock_metadata``
    return ``None``. Previously that short-circuited the removal, so a daemon
    shutting down on a torn lock left its OWN lock dir behind — wedging the next
    ``daemon start`` on ``acquire_repo_lock(exist_ok=False)`` until an operator
    deleted the stale dir by hand (HIGH on the KLLM 0.11.34 sync review of
    hstack#1052, surfaced as Datasight-Platform/lose-it#578). Treat unreadable
    metadata as "clean up my own lock": a corrupt lock dir strands no live
    owner — a different live daemon would have written readable metadata naming
    its own pid, and the exclusive lock makes a concurrent half-acquire here
    impossible. Only readable metadata naming a DIFFERENT pid is left untouched.
    """
    metadata = read_repo_lock_metadata(lock_path)
    if metadata is not None and int(metadata.get("pid", -1)) != pid:
        return
    release_repo_lock(lock_path)


def _pr_state_path(state_dir: str, pr_number: int) -> str:
    return os.path.join(state_dir, f"pr_{pr_number}.json")


def _legacy_pr_state_path(state_dir: str, pr_number: int) -> str:
    return os.path.join(state_dir, f"pr-{pr_number}.state")


def _normalize_legacy_fingerprint(value: str) -> str:
    """Canonicalize legacy JSON fingerprints while preserving their content."""
    trimmed = value.strip()
    if not trimmed.startswith("{"):
        return value
    try:
        parsed = json.loads(trimmed)
    except json.JSONDecodeError:
        return value
    return json.dumps(parsed, sort_keys=True, separators=(",", ":"))


def read_pr_state(state_dir: str, pr_number: int) -> PRState:
    """Read PR state from disk. Returns defaults if file is missing."""
    path = _pr_state_path(state_dir, pr_number)
    data = _read_json(path)
    if data is None:
        legacy_data = _read_legacy_env_file(
            _legacy_pr_state_path(state_dir, pr_number)
        )
        if not legacy_data:
            return PRState(pr_number=pr_number)
        data = _pr_state_from_legacy_env(pr_number, legacy_data)
    # Backward-compat: state files written by older daemon versions
    # used the legacy key ``blocked_comment_anchor_is_recovery`` for
    # what is now ``blocked_comment_anchor_is_synthetic``. When the
    # canonical key is absent but the legacy alias is present, treat
    # the alias as authoritative so the synthetic-anchor recovery path
    # is not silently downgraded to a real escalation timestamp on
    # the first read after upgrading. Writes always emit the canonical
    # key only; the alias is read-only. See hstack#440.
    if (
        "blocked_comment_anchor_is_synthetic" not in data
        and "blocked_comment_anchor_is_recovery" in data
    ):
        data["blocked_comment_anchor_is_synthetic"] = data[
            "blocked_comment_anchor_is_recovery"
        ]
    state = PRState()
    for key in asdict(state):
        if key in data:
            setattr(state, key, data[key])
    return state


def _pr_state_from_legacy_env(pr_number: int, legacy_data: dict[str, str]) -> dict[str, Any]:
    """The PRState fields a legacy ``pr_<n>.env`` carries (missing/empty values take the old defaults)."""
    data: dict[str, Any] = {"pr_number": pr_number}
    for name, kind in _LEGACY_PR_STATE_FIELDS:
        if kind == "int":
            default = "-1" if name == "last_exit" else "0"
            data[name] = int(legacy_data.get(name, default) or default)
        elif kind == "epoch":
            data[name] = float(legacy_data.get(name, "0") or "0")
        elif kind == "fingerprint":
            data[name] = _normalize_legacy_fingerprint(legacy_data.get(name, ""))
        elif kind == "bool":
            data[name] = _legacy_env_flag(legacy_data, name)
        else:
            data[name] = legacy_data.get(name, "")
    return data


def _legacy_env_flag(legacy_data: dict[str, str], name: str) -> bool:
    if name == "blocked_comment_anchor_is_synthetic":
        # Older env files used the ``_is_recovery`` spelling for this flag.
        return legacy_data.get(name, legacy_data.get("blocked_comment_anchor_is_recovery", "0")) == "1"
    return legacy_data.get(name, "0") == "1"


_LEGACY_PR_STATE_FIELDS: tuple[tuple[str, str], ...] = (
    ("last_success_fingerprint", "fingerprint"),
    ("run_count", "int"),
    ("last_exit", "int"),
    ("last_attempt_fingerprint", "fingerprint"),
    ("failure_count", "int"),
    ("launch_failure_count", "int"),
    ("claim_exhaustion_count", "int"),
    ("claim_exhaustion_comment_posted", "bool"),
    ("preflight_refusal_count", "int"),
    ("next_retry_epoch", "epoch"),
    ("blocked_on_user_decision", "bool"),
    ("blocked_comment_published_at", "str"),
    ("blocked_comment_floor_published_at", "str"),
    ("blocked_comment_anchor_is_synthetic", "bool"),
    ("blocked_head_oid", "str"),
    ("blocked_comment_summary", "str"),
    ("superseded_by_head_change_count", "int"),
    ("last_superseded_old_head_oid", "str"),
    ("last_superseded_new_head_oid", "str"),
    ("last_superseded_at", "str"),
    ("last_superseded_exit", "int"),
)


def _legacy_env_value(value: Any, kind: str) -> str:
    if kind == "bool":
        return "1" if value else "0"
    if kind == "epoch":
        return str(int(value))
    return str(value) if kind == "int" else cast("str", value)


def write_pr_state(
    state_dir: str, pr_number: int, state: PRState
) -> None:
    """Write PR state atomically."""
    path = _pr_state_path(state_dir, pr_number)
    _atomic_write_json(path, asdict(state))
    _write_legacy_env_file(
        _legacy_pr_state_path(state_dir, pr_number),
        {name: _legacy_env_value(getattr(state, name), kind) for name, kind in _LEGACY_PR_STATE_FIELDS},
    )


def delete_pr_state(state_dir: str, pr_number: int) -> None:
    """Delete both JSON and legacy shell PR state files for *pr_number*."""
    for path in (
        _pr_state_path(state_dir, pr_number),
        _legacy_pr_state_path(state_dir, pr_number),
    ):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def _watch_refs_path(state_dir: str) -> str:
    return os.path.join(state_dir, "watch_refs.json")


def _excluded_watch_refs_path(state_dir: str) -> str:
    return os.path.join(state_dir, "excluded_watch_refs.json")


def _watch_override_refs_path(state_dir: str) -> str:
    return os.path.join(state_dir, "watch_override_refs.json")


def _watch_override_provenance_path(state_dir: str) -> str:
    return os.path.join(state_dir, "watch_override_provenance.json")


def _legacy_watch_refs_path(state_dir: str) -> str:
    return os.path.join(state_dir, "static-refs.txt")


def _legacy_excluded_watch_refs_path(state_dir: str) -> str:
    return os.path.join(state_dir, "excluded-refs.txt")


def _read_legacy_line_list(path: str) -> list[int]:
    try:
        with open(path) as f:
            lines = [line.strip() for line in f.readlines()]
    except FileNotFoundError:
        return []
    return [int(line) for line in lines if line]


def _write_legacy_line_list(path: str, refs: list[int]) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(dir=parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            for ref in sorted(set(refs)):
                f.write(f"{ref}\n")
        os.rename(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except FileNotFoundError:
            pass
        raise


_WATCH_STATE_LOCK_DIRNAME = ".watch-state.lock"


# A mutation takes <100ms; a holder older than this crashed mid-mutation and
# its lock is reclaimable. 60s is 3+ orders of magnitude above the hold time.
_WATCH_STATE_LOCK_STALE_SECONDS = 60.0


# Max time a caller blocks on a LIVE holder before giving up.
_WATCH_STATE_LOCK_TIMEOUT_SECONDS = 30.0


_WATCH_STATE_LOCK_POLL_SECONDS = 0.05


# A live pid whose start time is later than acquired_at (+ tolerance) is a
# different, reused process (the original holder died). The tolerance absorbs
# clock granularity between recording acquired_at and the ps probe.
_WATCH_STATE_LOCK_PID_REUSE_TOLERANCE_SECONDS = 1.0


class WatchStateLockTimeout(RuntimeError):
    """A live holder kept the watch-state lock past the acquire deadline."""


class WatchStateLockBrokenHolder(RuntimeError):
    """The watch-state lock's holder.json is present but unreadable/malformed."""


class WatchStateLockRemovalError(RuntimeError):
    """A stale watch-state lock could not be removed."""


class WatchStatePidProbeError(RuntimeError):
    """The watch-state lock's PID-reuse probe failed."""


def _watch_state_lock_path(state_dir: str) -> str:
    return os.path.join(state_dir, _WATCH_STATE_LOCK_DIRNAME)


def _watch_state_lock_reclaim_path(lock_path: str) -> str:
    return f"{lock_path}.reclaim"


def _pid_alive(pid: int) -> bool:
    """Best-effort liveness: signal-0 to the pid succeeds (or is denied)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
