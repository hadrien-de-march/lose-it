"""``PRDaemon`` methods split out of ``daemon`` to keep both under the size cap (#1489).

Each function here is bound back into ``PRDaemon`` by name, so it runs as the same method.
"""

from __future__ import annotations

import importlib
import os
import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches
from types import ModuleType
from typing import TYPE_CHECKING

from codex_own_pr._child_runtime import (
    _runtime_dir,
)
from codex_own_pr._daemon_recovery import recover_block_anchor_if_missing
from codex_own_pr._daemon_watchset import (
    GhEnumerationTransientError,
    reconcile_all_open,
    retire_stale_persisted_refs,
)
from codex_own_pr.snapshots import (
    PRSnapshot,
)
from codex_own_pr.state import (
    PRState,
    add_excluded_watch_refs,
    delete_pr_state,
    read_watch_override_refs,
    remove_watch_refs,
    resolve_daemon_agent,
)

if TYPE_CHECKING:
    from codex_own_pr.daemon import PRDaemon


def _seam() -> ModuleType:
    """``codex_own_pr.daemon``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.daemon")


def _rehome_live_writer_leases(self: PRDaemon) -> set[int] | None:
    """Re-home every still-live WRITER's lease off its recorded owner pid;
    return the PR numbers the lease release/sweep passes must skip.

    Called at SHUTDOWN before the blanket loop-pid release (hstack#1157
    hole 1) and at STARTUP before the dead-owner sweep (hstack#1163 — a
    lease inherited from a dead prior loop looks dead-owner while its
    writer may still push).

    The lease's owner pid is THIS daemon loop, not the separate-session
    writer child, so ``release_leases_held_by_pid(os.getpid())`` would free
    a lease out from under a writer ``_stop_all_children`` could not
    confirm dead (killpg ``PermissionError``, SIGKILL-surviving D-state
    salvage-push) — the double-writer race. ``terminate_child`` already
    re-homes on its own unconfirmed exits; this pass is the shutdown
    backstop for transient re-home failures there and for per-PR runtimes
    left by a prior daemon incarnation in this state dir.

    Returns ``None`` when the per-PR runtimes cannot even be enumerated:
    the caller must then SKIP both the blanket release AND the dead-owner
    sweep (an unprobed live writer must not lose its lease — including a
    lease inherited from a dead prior loop pid, which the sweep would
    otherwise treat as dead-owner; the TTL leak is the lesser harm and
    the failure is surfaced loudly).
    """
    state_dir = str(self.config.state_dir)
    try:
        runtime_prs = _seam().list_child_runtime_prs(state_dir)
    except OSError:
        _seam().logger.exception(
            "lease-release: could not enumerate per-PR child runtimes "
            "under %s; skipping the blanket loop-pid lease release "
            "entirely (fail safe: an unprobed live writer must not lose "
            "its lease; leftover leases clear via re-home at orphan-GC "
            "or the TTL). hstack#1157.",
            state_dir,
        )
        return None
    protected: set[int] = set()
    for pr in runtime_prs:
        try:
            if not _seam()._writer_runtime_is_live(state_dir, pr):
                # Writer confirmed not running → its lease is genuinely
                # leaked and the blanket release below may free it.
                continue
            # Live writer: NEVER blanket-release this PR's lease,
            # whatever the re-home outcome below.
            protected.add(pr)
            _rehome_writer_lease(state_dir, pr)
        except (OSError, RuntimeError, ValueError):
            protected.add(pr)
            _log_rehome_probe_failure(pr)
    return protected


def _log_rehome_probe_failure(pr: int) -> None:
    """Logged with the active exception's traceback (called from the except block)."""
    _seam().logger.exception(
        "lease-release: could not probe/re-home the writer lease "
        "for PR #%d; RETAINING it in the blanket-release skip set "
        "(fail safe against the double-writer race). hstack#1157.",
        pr,
    )


def _rehome_writer_lease(state_dir: str, pr: int) -> None:
    """Move a live writer's lease onto the writer's own pid (or log why it cannot)."""
    runtime_dir = _runtime_dir(state_dir, pr)
    writer_pid, _pgid = _seam()._read_runtime_pid_pgid(runtime_dir)
    if writer_pid is None or writer_pid <= 0:
        _seam().logger.error(
            "lease-release: writer for PR #%d is live but its "
            "runtime records no usable pid; lease kept owned by "
            "this exiting loop (stealable after exit until the "
            "writer finishes or orphan-GC retries). hstack#1157.",
            pr,
        )
        return
    rehome_state = _seam()._reassign_pr_writer_lease_to_pid(
        runtime_dir, writer_pid
    )
    _log_rehome_outcome(pr, writer_pid, rehome_state)


def _log_rehome_outcome(pr: int, writer_pid: int, rehome_state: str) -> None:
    if rehome_state == "rehomed":
        _seam().logger.warning(
            "lease-release: writer for PR #%d (pid=%d) is still "
            "alive at daemon shutdown; RE-HOMED its PR writer "
            "lease to the writer pid so this loop's exit cannot "
            "leave it stealable (hstack#1157).",
            pr, writer_pid,
        )
    elif rehome_state == "failed":
        _seam().logger.error(
            "lease-release: writer for PR #%d (pid=%d) is still "
            "alive but its lease could not be re-homed off this "
            "loop pid (rival holder or transient lease-store "
            "error) — excluded from the blanket release; it "
            "becomes stealable once this loop exits unless "
            "orphan-GC re-homes it first (hstack#1157).",
            pr, writer_pid,
        )
    # "gone": the writer self-released in the probe window —
    # nothing to protect; keeping the PR in the skip set is
    # harmless.


def _release_writer_leases(self: PRDaemon) -> None:
    """Release every PR-writer lease this daemon holds, on shutdown.

    Frees leases recorded under THIS daemon's PID (e.g. orchestrated-defer
    leases) and then sweeps any now-dead-PID leases left by the children
    ``_stop_all_children`` just terminated. Without this a shutting-down —
    especially self-orphaned — daemon leaves its ~28 leases behind,
    blocking every manual push until the 6 h TTL (hstack#1122).

    hstack#1157: the blanket pid-release is gated by a per-PR WRITER
    liveness re-probe (``_rehome_live_writer_leases``) — leases of
    still-live writers are re-homed to the writer's own pid and skipped,
    never freed under a writer that ``_stop_all_children`` could not
    confirm dead.
    """
    protected_prs = self._rehome_live_writer_leases()
    if protected_prs is None:
        # Runtimes could not be enumerated: NO writer could be probed, so
        # neither the blanket loop-pid release nor the dead-owner sweep is
        # provably safe — a lease inherited from a dead prior loop pid
        # looks dead-owner to the sweep while its separate-session writer
        # may still be pushing. Skip both (the failure was already
        # surfaced at ERROR); leftover leases clear via orphan-GC re-home
        # or the TTL. hstack#1157.
        return
    released = _seam().release_leases_held_by_pid(
        os.getpid(), skip_pr_numbers=protected_prs
    )
    if released:
        _seam().logger.info(
            "lease-release: freed %d writer lease(s) held by this daemon",
            released,
        )
    # The dead-owner sweep must honor the same skip set: a protected PR
    # whose re-home FAILED still has its lease owned by a dead prior-loop
    # pid, which this sweep would otherwise move aside — freeing it under
    # the live writer the skip set exists to protect (hstack#1157 review
    # HIGH on the unfiltered sweep).
    try:
        swept = _seam().sweep_broken_pid_leases(skip_pr_numbers=protected_prs)
    except OSError:
        _seam().logger.exception("lease-release: sweep of dead-PID leases failed")
        return
    if swept:
        _seam().logger.info(
            "lease-release: swept %d now-dead-PID lease(s) on shutdown", swept
        )


def _collect_watch_refs(self: PRDaemon) -> list[int]:
    """Read-only counterpart to ``_enumerate_watch_set``: returns
    every tracked PR (including ``max_runs_per_pr``-exhausted ones)
    WITHOUT any persisted-state mutations. Retirement is the
    run-loop's job; inspection callers must not trigger it
    (hstack#187 r3 HIGH). Kept inline (not delegated) so test
    monkeypatches on ``daemon_module.read_watch_refs`` /
    ``read_excluded_watch_refs`` intercept the lookups."""
    refs = set(_seam().read_watch_refs(self.config.state_dir))
    excluded_refs = set(_seam().read_excluded_watch_refs(self.config.state_dir))

    if self.config.all_open:
        override_refs = set(read_watch_override_refs(self.config.state_dir))
        owner_filter = ""
        if self._is_owner_scoped():
            owner_filter = resolve_daemon_agent(self.config.repo_root, default="")
            if not owner_filter:
                raise RuntimeError(
                    "owner-scoped own-pr daemon all-open discovery was requested "
                    "but no daemon agent identity resolved for "
                    f"repo_root={self.config.repo_root!r}"
                )
        refs = reconcile_all_open(
            refs,
            excluded_refs,
            repo_root=self.config.repo_root,
            owner_filter=owner_filter,
            override_refs=override_refs,
        )
    else:
        refs -= excluded_refs

    return sorted(refs)


def _enumerate_watch_set(self: PRDaemon) -> list[int]:
    """Read-write counterpart of ``_collect_watch_refs``: same
    enumeration plus retirement of PRs that exhausted
    ``max_runs_per_pr`` or ``_PREFLIGHT_REFUSAL_CAP`` (run-loop
    only, not inspection commands)."""
    if self.config.all_open:
        persisted_refs = set(_seam().read_watch_refs(self.config.state_dir))
        try:
            reconciled_refs = set(self._collect_watch_refs())
        except GhEnumerationTransientError as exc:
            # ONLY catch transient transport-class failures (gh
            # subprocess rate-limit / network blip / GitHub down).
            # Parsing / schema-shape failures still raise plain
            # ``RuntimeError`` from ``reconcile_all_open`` and
            # propagate up so the operator sees the structural
            # break — silently using a stale watch set when
            # ``gh pr list``'s output schema actually changed
            # would let newly-opened PRs go untracked
            # indefinitely (hstack#387 round-1 MEDIUM, fixed in
            # the followup). Original transient-fallback rationale
            # (hstack#384): observed live on QTP 2026-04-29 16:14
            # — the ``gh pr list ... --limit 1000`` call hit
            # GraphQL rate limit and the daemon process exited.
            # The next cycle re-tries enumeration; an actually-
            # broken config eventually surfaces via repeated
            # warnings.
            excluded_refs = set(_seam().read_excluded_watch_refs(self.config.state_dir))
            _seam().logger.warning(
                "all-open enumeration failed (%s); falling back to "
                "persisted watch set for this cycle and retrying "
                "next poll. The daemon stays up rather than "
                "exiting on a transient enumeration error "
                "(hstack#384).",
                exc,
            )
            refs = sorted(persisted_refs - excluded_refs)
            # Skip stale-ref retirement on the fallback path: we
            # do not have an authoritative live PR list to compare
            # against, so dropping refs would risk losing a still-
            # live PR. Retirement (max_runs / preflight refusals)
            # still applies — those are read from per-PR state,
            # not from the live enumeration. Fall through to the
            # post-refs filter loop below.
            return self._filter_exhausted_refs(refs)
        stale_refs = persisted_refs - reconciled_refs
        if stale_refs:
            retire_stale_persisted_refs(
                self.config.state_dir, sorted(stale_refs)
            )
        refs = sorted(reconciled_refs)
    else:
        refs = self._collect_watch_refs()
    return self._filter_exhausted_refs(refs)


def _filter_exhausted_refs(self: PRDaemon, refs: list[int]) -> list[int]:
    """Drop refs that exhausted ``max_runs_per_pr`` or
    ``_PREFLIGHT_REFUSAL_CAP`` and retire their persisted state.
    Extracted from ``_enumerate_watch_set`` so the all-open
    rate-limit fallback path can apply the same retirement
    invariants without re-running the live enumeration."""
    filtered: list[int] = []
    for pr_number in refs:
        state = _seam().read_pr_state(self.config.state_dir, pr_number)
        if state.run_count >= self.config.max_runs_per_pr:
            _seam().logger.info(
                "PR #%d exhausted max_runs (%d), retiring persisted watch state",
                pr_number, self.config.max_runs_per_pr,
            )
            self._retire_pr(pr_number)
        elif state.preflight_refusal_count >= _seam()._PREFLIGHT_REFUSAL_CAP:
            # Mirror the ``max_runs`` retirement path for the
            # dedicated preflight-refusal budget (hstack#338) so
            # ``_PREFLIGHT_REFUSAL_CAP`` actually retires the PR
            # rather than only refusing launches forever.
            _seam().logger.info(
                "PR #%d exhausted preflight refusals (%d), retiring persisted watch state",
                pr_number, _seam()._PREFLIGHT_REFUSAL_CAP,
            )
            self._retire_pr(pr_number)
        else:
            filtered.append(pr_number)
    return filtered


def _retire_pr(self: PRDaemon, pr_number: int) -> None:
    """Common-tail for max-runs / preflight-refusal exhaustion."""
    remove_watch_refs(self.config.state_dir, [pr_number])
    if self.config.all_open:
        add_excluded_watch_refs(self.config.state_dir, [pr_number])
    delete_pr_state(self.config.state_dir, pr_number)


def _recover_block_anchor_if_missing(
    self: PRDaemon, pr_number: int, snapshot: PRSnapshot, state: PRState
) -> None:
    # Route ``latest_escalation_comment`` and ``_utc_now_iso``
    # through the daemon module's globals at call time so test
    # patches like ``monkeypatch.setattr(daemon_module,
    # "latest_escalation_comment", ...)`` and
    # ``daemon_module._utc_now_iso`` propagate into the recovery
    # helper. The daemon module's bindings are the seam tests
    # expect (hstack#377 round-1 deferred MEDIUM, fixed in #380).
    recover_block_anchor_if_missing(
        self.config.state_dir,
        pr_number,
        snapshot,
        state,
        _seam()._utc_now_iso,
        _seam().latest_escalation_comment,
    )
