"""Split out of child to keep both under the size cap (#1489); child re-exports these names."""

from __future__ import annotations

import collections
import importlib
import os
import re
import signal
import sys
import time
from collections.abc import Sequence
from types import ModuleType

from codex_own_pr import _child_runtime as _runtime_module  # noqa: F401
from codex_own_pr import _child_salvage as _salvage_module  # noqa: F401
from codex_own_pr import _child_timeouts as _timeouts_module  # noqa: F401
from codex_own_pr._child_claim import (
    _claim_agent,  # noqa: F401 - preserved monkeypatch seam
    _configured_agents_for_repo,  # noqa: F401 - preserved monkeypatch seam
    _normalize_agent_slug,  # noqa: F401 - preserved monkeypatch seam
    )
from codex_own_pr._child_launch import (
    _escalate_to_sigkill,
    _runtime_seams,
)
from codex_own_pr._child_runtime import (
    ChildRuntimeIntegrityError,
    _clear_runtime_files,
    _parse_runtime_pid_tokens,  # noqa: F401 - preserved monkeypatch seam
    _read_runtime_pid_pgid,
    _release_claimed_worktree,  # noqa: F401 - preserved monkeypatch seam
    _runtime_dir,
    _runtime_exit_path,  # noqa: F401 - preserved monkeypatch seam
    _runtime_pid_path,  # noqa: F401 - preserved monkeypatch seam
    _runtime_state_path,  # noqa: F401 - preserved monkeypatch seam
    )
from codex_own_pr._child_timeouts import (
    ChildProcess,
    _extract_exit_code,  # noqa: F401 - preserved monkeypatch seam
    _make_outcome,  # noqa: F401 - preserved monkeypatch seam
    _wait_exit_code,  # noqa: F401 - preserved monkeypatch seam
    )


def _seam() -> ModuleType:
    """``codex_own_pr.child``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.child")


def _pid_matches_legacy_runtime_command(
    pid: int, *, pr_number: int | None = None
) -> bool:
    """Verify legacy tokenless ownership through child-module seams."""
    if not _seam()._pid_exists(pid):
        return False
    if os.environ.get("OWN_PR_DAEMON_SKIP_PID_COMMAND_CHECK") == "1":
        return True
    process_command = _seam()._process_command(pid)
    if not process_command:
        raise ChildRuntimeIntegrityError(
            "Unable to inspect legacy own-pr child runtime command for "
            f"pr={pr_number if pr_number is not None else 'unknown'} pid={pid}; "
            "cannot verify whether the tokenless persisted runtime still "
            "belongs to this own-pr child."
        )
    pr_text = str(pr_number) if pr_number is not None else ""
    has_pr_claim_marker = bool(
        pr_text and re.search(rf"[A-Z0-9_]+_CLAIM_TOKEN=[a-z0-9-]+-{re.escape(pr_text)}-", process_command)
    )
    has_own_pr_marker = (
        "codex-own-pr.sh" in process_command or "codex_own_pr run" in process_command
    )
    has_pr_token = bool(
        pr_text and re.search(rf"(^|[^0-9]){re.escape(pr_text)}([^0-9]|$)", process_command)
    )
    return has_pr_claim_marker or (has_own_pr_marker and has_pr_token)


def _first_existing_file(candidates: Sequence[str]) -> str | None:
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def _writer_runtime_is_live(state_dir: str, pr_number: int) -> bool:
    """Re-probe whether the per-PR WRITER child is still our live process — a
    PURE check with NO side effects (does not clear runtime files, unlike
    ``has_active_child_runtime_for_pr``).

    The PR-writer lease's owner pid is the long-lived daemon/holder, NOT this
    per-PR writer child (it runs in its own session via ``start_new_session``),
    so a "holder is dead" signal says nothing about whether the writer is still
    pushing. Force-release paths must gate on THIS, the writer's own liveness,
    to avoid freeing a lease out from under a writer wedged in a
    SIGKILL-surviving salvage-push (D-state) — the double-writer race
    (hstack#1150). Returns True when the writer PID is verifiably alive and
    matches the runtime token, or is uninspectable-but-live (fail safe → retain).
    """
    runtime_dir = _runtime_dir(state_dir, pr_number)
    pid, _pgid = _read_runtime_pid_pgid(runtime_dir)
    if pid is None:
        return False
    with _runtime_seams():
        if not _seam()._read_runtime_token(runtime_dir):
            # Tokenless record: cannot disprove it is our writer, so trust it as
            # live iff the PID exists (fail safe against PID reuse).
            return _seam()._pid_exists(pid)
        try:
            return _seam()._pid_matches_runtime_token(runtime_dir, pid, pr_number=pr_number)
        except ChildRuntimeIntegrityError as exc:
            # Uninspectable (ps/proc probe failed) → fail safe by RETAINING the
            # lease, but surface the cause: a silent retain leaves operators with
            # an unexplained 6h-TTL wait (the same hidden-failure anti-pattern
            # this PR fixes for the ps-probe path). hstack#1150 review MEDIUM.
            print(
                f"{exc} Could not verify writer liveness for pr={pr_number}; "
                "treating the writer as alive and RETAINING its PR-writer lease "
                "(fail safe against the double-writer race).",
                file=sys.stderr,
            )
            return True  # uninspectable-but-live → retain


def stop_child_runtime_for_pr(
    state_dir: str,
    pr_number: int,
    grace_seconds: int = 10,
    *,
    force_release_lease: bool = False,
) -> None:
    """Terminate the persisted child process group for *pr_number*, if present.

    ``force_release_lease`` (hstack#1122 follow-up 3): when the child PID cannot
    be confirmed stopped, the default is to RETAIN the runtime files + PR-writer
    lease so no second writer can start while the original child may still be
    alive. But when the OWNING SUPERVISOR is already dead (the #1122 zombie
    case), nothing will ever revive that child, so retaining the lease just
    blocks manual pushes until the 6h TTL. Pass ``force_release_lease=True`` in
    that case to release the lease + worktree claim despite the unconfirmed
    stop. Callers MUST only set it when the supervisor is provably gone.
    """
    child_dir = os.path.join(state_dir, "children", f"pr-{pr_number}")
    pid, pgid = _read_runtime_pid_pgid(child_dir)
    if pid is None and pgid is None:
        clear_child_runtime_for_pr(state_dir, pr_number)
        return
    runtime_token = _seam()._read_runtime_token(child_dir)
    with _runtime_seams():
        if pid is None or not _runtime_is_ours_to_stop(state_dir, pr_number, child_dir, pid, runtime_token):
            if pid is None:
                _clear_pgid_only_runtime(state_dir, pr_number, child_dir, runtime_token)
            return
        target_pgid = pgid if pgid is not None else pid
        child_stopped, force_release = _terminate_process_group(pid, target_pgid, grace_seconds)
        if not child_stopped:
            _handle_unconfirmed_stop(state_dir, pr_number, child_dir, pid, force_release_lease)
            return
        _clear_runtime_files(
            _runtime_dir(state_dir, pr_number),
            release_claim=True,
            force_release=force_release,
        )


def _clear_pgid_only_runtime(state_dir: str, pr_number: int, child_dir: str, runtime_token: str) -> None:
    """Best-effort clear of a legacy record with a pgid but no parseable pid (never raises)."""
    if not runtime_token:
        # Legacy persisted runtime with only pgid and no token. The
        # previous implementation raised ChildRuntimeIntegrityError
        # here, which aborted ``daemon stop`` / ``watch remove`` and
        # left the daemon running. After the Python migration there
        # is no safe way to verify ownership of a tokenless pgid-only
        # record, so clear the state file and move on — best-effort
        # shutdown beats an aborted one.
        print(
            "Persisted own-pr child runtime for "
            f"pr={pr_number} runtime_dir={child_dir} predates "
            "runtime_token tracking and is missing a parseable pid. "
            "Clearing state in best-effort mode; the underlying "
            "process (if still alive) must be terminated manually.",
            file=sys.stderr,
        )
        clear_child_runtime_for_pr(state_dir, pr_number)
        return
    # pgid-only record from a legacy format. Same best-effort stance as
    # above: clear state and return rather than raising, so
    # ``daemon stop`` / ``watch remove`` don't get stuck on historical
    # persisted data.
    print(
        "Persisted own-pr child runtime for "
        f"pr={pr_number} runtime_dir={child_dir} is missing a parseable "
        "pid. Clearing pgid-only legacy state in best-effort mode.",
        file=sys.stderr,
    )
    clear_child_runtime_for_pr(state_dir, pr_number)


def _runtime_is_ours_to_stop(state_dir: str, pr_number: int, child_dir: str, pid: int, runtime_token: str) -> bool:
    """Whether the live persisted process is verifiably this PR's child; clears the record when it is not."""
    if not runtime_token:
        if not _seam()._pid_exists(pid):
            clear_child_runtime_for_pr(state_dir, pr_number)
            return False
        # Live tokenless record: only proceed when command-line inspection
        # positively verifies the process is a legacy own-pr child. Any
        # other outcome (inspection failure, command mismatch) means we
        # could be signalling an unrelated PID-reused process, so fail
        # closed per the safety contract.
        _require_legacy_child_command(pr_number, child_dir, pid)
        return True
    try:
        runtime_matches = _seam()._pid_matches_runtime_token(
            child_dir, pid, pr_number=pr_number
        )
    except ChildRuntimeIntegrityError as exc:
        raise ChildRuntimeIntegrityError(
            f"{exc} Refusing to clear persisted runtime files until ownership "
            "can be verified or the child is terminated explicitly."
        ) from exc
    if not runtime_matches:
        clear_child_runtime_for_pr(state_dir, pr_number)
    return runtime_matches


def _require_legacy_child_command(pr_number: int, child_dir: str, pid: int) -> None:
    try:
        legacy_matches = _seam()._pid_matches_legacy_runtime_command(
            pid, pr_number=pr_number
        )
    except ChildRuntimeIntegrityError as exc:
        raise ChildRuntimeIntegrityError(
            f"{exc} Refusing to signal live pid={pid} for a tokenless "
            f"own-pr child runtime (pr={pr_number} "
            f"runtime_dir={child_dir}); ownership could not be "
            "verified. Terminate the process manually if it is in "
            "fact the expected own-pr worker."
        ) from exc
    if not legacy_matches:
        raise ChildRuntimeIntegrityError(
            f"Live pid={pid} for pr={pr_number} "
            f"runtime_dir={child_dir} does not match any known own-pr "
            "child command signature; refusing to signal an "
            "unverified process to avoid terminating an unrelated "
            "process group after PID reuse."
        )


def _terminate_process_group(pid: int, target_pgid: int, grace_seconds: int) -> tuple[bool, bool]:
    """SIGTERM the group, wait out the grace, then SIGKILL; ``(child_stopped, force_release)``."""
    child_stopped = False
    try:
        os.killpg(target_pgid, signal.SIGTERM)
    except ProcessLookupError:
        child_stopped = True
    except PermissionError:
        pass
    deadline = time.time() + grace_seconds
    while not child_stopped and time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            child_stopped = True
            break
        except PermissionError:
            break
        time.sleep(0.1)
    if child_stopped:
        return True, False
    return _escalate_to_sigkill(pid, target_pgid)


def _handle_unconfirmed_stop(
    state_dir: str, pr_number: int, child_dir: str, pid: int, force_release_lease: bool
) -> None:
    # hstack#1150: ``force_release_lease`` means the lease HOLDER (the
    # supervisor) is gone — but the lease's owner pid is NOT the per-PR
    # WRITER child (separate session). A writer wedged in a
    # SIGKILL-surviving salvage-push (D-state) can still be pushing, so
    # re-probe the WRITER's own liveness before force-releasing; freeing
    # the lease under a live writer is the double-writer race. Only
    # force-release when the writer is confirmed not-running.
    if force_release_lease and not _seam()._writer_runtime_is_live(state_dir, pr_number):
        print(
            "codex_own_pr: child runtime for "
            f"pr={pr_number} could not be confirmed stopped, but the "
            "owning supervisor is gone AND the writer child is confirmed "
            "not running — force-releasing the PR writer lease + worktree "
            "claim so it does not block manual pushes until the 6h TTL "
            "(hstack#1122 follow-up 3 / #1150).",
            file=sys.stderr,
        )
        _clear_runtime_files(
            _runtime_dir(state_dir, pr_number),
            release_claim=True,
            force_release=True,
        )
        return
    if force_release_lease:
        _rehome_lease_to_live_writer(pr_number, child_dir, pid)
        return
    print(
        "codex_own_pr: child runtime for "
        f"pr={pr_number} could not be confirmed stopped; retaining "
        "runtime files and PR writer lease so no second writer can "
        "start while the original child may still be running.",
        file=sys.stderr,
    )


def _rehome_lease_to_live_writer(pr_number: int, child_dir: str, pid: int) -> None:
    # hstack#1150: RETAINING alone is not enough — the lease is still
    # owned by the now-dead supervisor/loop pid, and a same-host
    # dead-owner lease is treated as not-live, so a fresh acquire would
    # steal it out from under the live writer and start a second
    # writer. Re-home the lease to the live WRITER's own pid: the
    # standard staleness machinery then keeps it live while the writer
    # runs and reclaims it the instant the writer exits (no 6h-TTL
    # wait). pid here is the writer child's pid (read above).
    rehome_state = _seam()._reassign_pr_writer_lease_to_pid(child_dir, pid) if pid > 0 else "failed"
    if _report_benign_rehome(rehome_state, pr_number, pid):
        return
    # rehome_state == "failed": a lease is still present but could not
    # be re-homed off the dead supervisor/loop pid (a rival holds it,
    # or a transient store error) — stealable (dead same-host owner →
    # not live) under a still-live writer. Fail loud so the caller
    # treats this PR as unreaped (supervisor refuses to spawn fresh
    # children / clean-orphans exits nonzero) rather than letting a
    # second writer start.
    raise ChildRuntimeIntegrityError(
        f"pr={pr_number}: writer child still verifiably alive but its "
        "PR-writer lease is still present and could not be re-homed off "
        f"the dead supervisor pid (writer pid={pid}); the lease is "
        "stealable. Refusing to report this PR as cleaned so no second "
        "writer can start."
    )


def _report_benign_rehome(rehome_state: str, pr_number: int, pid: int) -> bool:
    """Report a re-homed or already-released lease; ``False`` for the stealable ``failed`` state."""
    if rehome_state == "rehomed":
        print(
            "codex_own_pr: child runtime for "
            f"pr={pr_number} could not be confirmed stopped AND the "
            "writer child is still verifiably alive (e.g. wedged in a "
            "SIGKILL-surviving salvage-push) — RE-HOMED the PR writer "
            f"lease to the live writer pid={pid} so no second writer "
            "can start; it is reclaimed when the writer exits "
            "(hstack#1150 double-writer guard).",
            file=sys.stderr,
        )
        return True
    if rehome_state == "gone":
        # The lease is already gone — the writer finished and ran its
        # own release in the TOCTOU window between the liveness probe
        # and here. No lease, no live-owner, no double-writer possible:
        # benign, so do NOT fail loud (that would spuriously abort
        # supervisor start / fail clean-orphans on a cleanup that in
        # fact succeeded). hstack#1150.
        print(
            "codex_own_pr: child runtime for "
            f"pr={pr_number} could not be confirmed stopped, but its "
            "PR writer lease is already released (writer self-released "
            "on exit) — nothing to re-home; treating as cleaned.",
            file=sys.stderr,
        )
        return True
    return False


def clear_child_runtime_for_pr(state_dir: str, pr_number: int) -> None:
    """Remove persisted child runtime files for *pr_number*."""
    _clear_runtime_files(_runtime_dir(state_dir, pr_number), release_writer_lease=True)


# Type alias for collections of children
ChildMap = collections.OrderedDict[int, ChildProcess]
