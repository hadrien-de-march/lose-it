"""Orphan child-daemon detection + GC.

Background
==========

The multi-agent supervisor (hstack#421) spawns one long-lived
``_daemon-loop`` child per agent slug. The supervisor itself exits as
soon as initial dispatch completes (it does not poll forever); its
children continue polling independently on a 30-s cycle.

When the operator re-runs ``daemon start --multi-agent`` after the
supervisor has exited, ``cmd_supervisor_start`` happily spawns a
fresh supervisor and fresh children — but the OLD children are still
running. Net result: 2N children racing on the same writer leases,
double gh API load, double codex-CLI subprocess pressure.

Surfaced 2026-05-18: 11 orphan ``_daemon-loop`` processes
distributed across hstack (1), KLLM (4), QTP (6) after a single
session of ``start --all-open`` invocations. The dashboard's stale
codex-daemon rows (~100 zombies) all traced back to this pathology.

Scope
=====

* ``find_orphan_children(repo_state_root)`` — pure function. Walks
  ``supervisors/*.json`` under the repo state root, collects child
  PIDs from dead supervisor sessions, then verifies each is still
  running as a ``_daemon-loop`` process. Only PIDs listed in a
  supervisor JSON are ever candidates — standalone (non-supervisor)
  daemons are never touched.
* ``terminate_orphans(orphans, dry_run)`` — SIGTERM with cmdline
  guard (defends against PID recycling). Returns a structured
  outcome per orphan.

Cross-checks every PID's ``ps -o command=`` cmdline before signalling
(mirrors the dashboard's ``_pid_is_daemon`` recogniser). A PID whose
cmdline doesn't carry the ``_daemon-loop --state-dir`` tokens is
treated as recycled and skipped.
"""
from __future__ import annotations

# ``os`` / ``subprocess`` stay module attributes: tests patch
# ``codex_own_pr._orphan_gc.os.kill`` and ``mod.subprocess.run``.
import os  # noqa: F401 - preserved monkeypatch seam
import subprocess  # noqa: F401 - preserved monkeypatch seam
from pathlib import Path

# The implementation lives in cohesive sibling modules (hstack#1489 size cap);
# every name below stays importable from ``codex_own_pr._orphan_gc``.
from codex_own_pr._orphan_gc_leases import (
    reap_and_sweep_terminated_orphans_with as _reap_and_sweep_with,
)
from codex_own_pr._orphan_gc_leases import (
    sweep_terminated_orphan_leases as sweep_terminated_orphan_leases,
)
from codex_own_pr._orphan_gc_parse import (  # noqa: F401 - re-exported names
    _CHILD_START_STATE_DIR_PATTERNS,
    _CMDLINE_VALUE_BOUNDARY_FLAGS,
    _agent_scoped_state_dir,
    _cmdline_flag_value,
    _cmdline_matches_flag_value,
    _positive_finite_seconds_env,
    _read_pid_file,
    _state_dir_from_child_start_log,
    _state_dir_from_cmdline,
)
from codex_own_pr._orphan_gc_ps import probe_pid_cmdline as _probe_pid_cmdline_with_timeout
from codex_own_pr._orphan_gc_ps import probe_pid_started_at as _probe_pid_started_at_with_timeout
from codex_own_pr._orphan_gc_records import (  # noqa: F401 - re-exported names
    OrphanChild,
    PidCmdlineProbe,
    PidStartedAtProbe,
    TerminationResult,
)
from codex_own_pr._orphan_gc_sessions import (
    collect_supervised_pids as _collect_supervised_pids_with,
)
from codex_own_pr._orphan_gc_sessions import (
    fractional_started_at_error as _fractional_started_at_error,
)
from codex_own_pr._orphan_gc_sessions import (
    resolve_supervised_child_state_dir as _resolve_supervised_child_state_dir,
)
from codex_own_pr._orphan_gc_terminate import terminate_orphans_with as _terminate_orphans_with

# Both tokens must appear in the cmdline to be considered a _daemon-loop child.
# This intentionally excludes standalone ``daemon start`` processes (which also
# write daemon.pid) and any other codex_own_pr subcommand whose PID might be
# recycled into the same state dir.
_CODEX_LOOP_CMDLINE_TOKENS = ("_daemon-loop", "--state-dir")
_SUPERVISOR_START_CMDLINE_TOKENS = ("codex_own_pr", "_supervisor-loop")
_DEFAULT_GRACE_S = 3.0


# Process-table reads can exceed two seconds when the shared Mac is saturated
# with xdist and reviewer subprocesses. Keep the fail-closed probe bounded, but
# leave enough headroom for a loaded host and let operators tune smaller/larger
# fleets without patching the managed template (hstack#1386 CI).
_PS_PROBE_TIMEOUT_SECONDS = _positive_finite_seconds_env(
    "HSTACK_ORPHAN_GC_PS_TIMEOUT_SECONDS",
    10.0,
)
# ps lstart is deterministic for a given process: the same kernel start time
# always parses to the same integer-second float, so any non-zero delta between
# the persisted and the live started_at means a DIFFERENT (recycled) PID, not
# the original session. A non-zero window let a supervisor-loop PID recycled
# within it be misclassified as the original live session, causing orphan-GC to
# skip stale children of the dead session. Keep it 0.0; the fractional-fallback
# guard in _pid_alive_as_multi_agent_supervisor is the matched safety
# counterpart for the time.time() fallback path. Integrated from QTP's daemon
# fork (QTP commits 5e358cfb2 + 614566faf) to un-fork it — these two changes are
# a coupled pair, integrate both or neither.
_SUPERVISOR_START_TIME_TOLERANCE_S = 0.0
# After SIGKILL, how long to poll for the PID to actually disappear before
# concluding it is NOT confirmed terminated (D-state survivor). Kept short —
# a killable process exits within milliseconds (hstack#1122 fu2 review HIGH).
_SIGKILL_CONFIRM_SECONDS = 2.0


def _probe_pid_cmdline(pid: int) -> PidCmdlineProbe:
    """Return the PID's argv plus any ``ps`` failure detail.

    ``cmdline=None`` signals "could not inspect" (timeout / OSError /
    ``ps`` stderr). Callers that need the diagnostic MUST use this helper
    instead of discarding it via ``_pid_cmdline``.
    """
    return _probe_pid_cmdline_with_timeout(pid, timeout=_PS_PROBE_TIMEOUT_SECONDS)


def _pid_cmdline(pid: int) -> str | None:
    """Return the PID's argv as one string, or ``None`` if ``ps`` failed.

    ``None`` signals "could not inspect" (timeout / OSError); callers
    MUST NOT treat this as "process absent" — that's the bug PR #719
    MEDIUM caught in the dashboard. Empty string vs ``None`` distinguishes
    "no row" (process exited) from "could not inspect".

    Callers that need the exact ``ps`` failure cause should use
    ``_probe_pid_cmdline`` instead.
    """
    return _probe_pid_cmdline(pid).cmdline


def _probe_pid_started_at(pid: int) -> PidStartedAtProbe:
    """Return the PID's ``ps lstart`` timestamp plus any probe failure detail."""
    return _probe_pid_started_at_with_timeout(pid, timeout=_PS_PROBE_TIMEOUT_SECONDS)


def _pid_alive_as_codex_loop(
    pid: int,
    *,
    expected_state_dir: Path | None = None,
) -> tuple[bool, str | None, str | None]:
    """Return ``(alive_and_daemon_loop, cmdline, probe_error)``.

    True iff ``ps`` confirms the PID is alive AND its cmdline carries
    BOTH ``_daemon-loop`` AND ``--state-dir`` tokens, AND if
    ``expected_state_dir`` is provided, the ``--state-dir`` argument
    value in the cmdline matches it exactly.

    The ``expected_state_dir`` guard defends against PID recycling by a
    different daemon loop on a different state dir: both processes carry
    the required tokens, but only the original owner has the matching
    state dir in its argv. ``probe_error`` is populated only when the
    underlying ``ps`` inspection failed and ``cmdline`` is ``None``.
    """
    probe = _probe_pid_cmdline(pid)
    cmdline = probe.cmdline
    if cmdline is None:
        return False, None, probe.error
    if not cmdline:
        return False, "", None
    if not all(tok in cmdline for tok in _CODEX_LOOP_CMDLINE_TOKENS):
        return False, cmdline, None
    if expected_state_dir is not None:
        if not _cmdline_matches_flag_value(
            cmdline,
            flag="--state-dir",
            expected_value=str(expected_state_dir),
        ):
            return False, cmdline, None
    return True, cmdline, None


def _pid_alive_as_multi_agent_supervisor(
    pid: int,
    *,
    expected_started_at: float | None = None,
) -> tuple[bool, str | None, str | None]:
    """Return ``(alive_and_matching, cmdline, probe_error)`` for a supervisor PID.

    Bare ``os.kill(pid, 0)`` is not sufficient here because a short-lived
    ``daemon start --multi-agent`` process can exit and later have its PID
    recycled by an unrelated process. The session is considered LIVE only when
    the current PID still looks like the multi-agent start command and, when
    available, its ``ps lstart`` timestamp still matches the session's
    persisted ``started_at`` value.
    """
    probe = _probe_pid_cmdline(pid)
    cmdline = probe.cmdline
    if cmdline is None:
        return False, None, probe.error
    if not cmdline:
        return False, "", None
    if not all(tok in cmdline for tok in _SUPERVISOR_START_CMDLINE_TOKENS):
        return False, cmdline, None
    if expected_started_at is None:
        return True, cmdline, None
    started_at_probe = _probe_pid_started_at(pid)
    current_started_at = started_at_probe.started_at
    if current_started_at is None:
        return False, cmdline, started_at_probe.error
    if abs(current_started_at - expected_started_at) > _SUPERVISOR_START_TIME_TOLERANCE_S:
        if expected_started_at % 1.0 != 0.0:
            # Fractional = the time.time() fallback; fail loud rather than
            # misclassify a LIVE supervisor as dead (see the helper).
            return False, cmdline, _fractional_started_at_error(pid, expected_started_at, current_started_at)
        return False, cmdline, None
    return True, cmdline, None


def _supervised_child_state_dir(
    child: dict[str, object] | int,
) -> tuple[int | None, Path | None]:
    """Return ``(pid, expected_state_dir)`` for one supervisor child entry.

    See ``_orphan_gc_sessions.resolve_supervised_child_state_dir``; the
    codex-loop probe is looked up HERE at call time so a patch on
    ``_orphan_gc._pid_alive_as_codex_loop`` reaches it.
    """
    return _resolve_supervised_child_state_dir(child, alive_probe=_pid_alive_as_codex_loop)


def _collect_supervised_pids(
    repo_state_root: Path,
) -> tuple[dict[int, Path | None], dict[int, Path | None]]:
    """Walk ``supervisors/*.json`` and split child PIDs by session liveness.

    See ``_orphan_gc_sessions.collect_supervised_pids`` for the contract; the
    probes are looked up HERE at call time so patches on ``_orphan_gc`` flow.
    """
    return _collect_supervised_pids_with(
        repo_state_root,
        child_state_dir=_supervised_child_state_dir,
        supervisor_probe=_pid_alive_as_multi_agent_supervisor,
    )


def find_orphan_children(repo_state_root: Path) -> list[OrphanChild]:
    """Walk dead supervisor sessions and return orphan ``_daemon-loop`` children.

    An orphan must satisfy ALL three conditions:

    1. Its PID appears in a supervisor JSON under ``supervisors/`` (so
       standalone single-agent daemons are never candidates).
    2. The supervisor session that listed it is DEAD (first-child reference
       PID no longer running).
    3. The PID is still alive as a ``_daemon-loop --state-dir`` process
       (verified by ``ps`` cmdline, same guard the dashboard uses).

    ``repo_state_root`` is e.g. ``~/.codex/loseit-pr-daemon/``.
    """
    live_supervised, dead_supervised = _collect_supervised_pids(repo_state_root)
    orphans: list[OrphanChild] = []
    for pid, state_dir in sorted(
        dead_supervised.items(),
        key=lambda item: (str(item[1]) if item[1] is not None else "", item[0]),
    ):
        # PIDs in a live session are still supervised — not orphans.
        if pid in live_supervised or state_dir is None:
            continue
        # Verify the process is still running as a _daemon-loop child for
        # this specific state dir — guards against cross-daemon PID recycling.
        alive_codex, cmdline, probe_error = _pid_alive_as_codex_loop(
            pid, expected_state_dir=state_dir
        )
        if cmdline is None:
            raise RuntimeError(
                "ps inspection failed for orphan candidate "
                f"pid={pid} state_dir={state_dir}: {probe_error or 'unknown ps failure'}"
            )
        if not alive_codex:
            continue
        orphans.append(
            OrphanChild(
                pid=pid,
                state_dir=state_dir,
                cmdline=cmdline,
                reason="supervisor session dead",
            )
        )
    return orphans


def terminate_orphans(
    orphans: list[OrphanChild],
    *,
    dry_run: bool = False,
    grace_seconds: float = _DEFAULT_GRACE_S,
) -> list[TerminationResult]:
    """SIGTERM each orphan, escalating to SIGKILL after ``grace_seconds``.

    Every PID is re-checked via ``ps`` immediately before SIGTERM AND again
    before SIGKILL so a PID that was recycled during discovery or the grace
    window doesn't get a stray signal. Dry-run reports what WOULD be
    signalled without sending any signal.
    """
    return _terminate_orphans_with(
        orphans,
        dry_run=dry_run,
        grace_seconds=grace_seconds,
        alive_probe=_pid_alive_as_codex_loop,
        sigkill_confirm_seconds=_SIGKILL_CONFIRM_SECONDS,
    )


def gc_orphans(
    repo_state_root: Path, *, dry_run: bool = False
) -> tuple[list[OrphanChild], list[TerminationResult]]:
    """Convenience: find + terminate in one call. Returns both lists
    for caller reporting."""
    orphans = find_orphan_children(repo_state_root)
    results = terminate_orphans(orphans, dry_run=dry_run)
    return orphans, results


def reap_and_sweep_terminated_orphans(
    results: list[TerminationResult],
    *,
    dry_run: bool = False,
) -> tuple[int, int]:
    """Reap each terminated orphan's per-PR writers, THEN sweep leftover loop-pid leases.

    See ``_orphan_gc_leases.reap_and_sweep_terminated_orphans_with`` for the
    contract (hstack#1150 / #1157). ``sweep_terminated_orphan_leases`` is looked
    up HERE at call time so a patch on ``_orphan_gc`` reaches the reap.
    Returns ``(leases_swept, reap_failures)``.
    """
    return _reap_and_sweep_with(results, dry_run=dry_run, sweep=sweep_terminated_orphan_leases)
