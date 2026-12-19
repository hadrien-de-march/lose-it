"""Helpers for the ``daemon status`` command.

Includes the ``_fetch_required_check_names`` probe, the per-class
blocker label renderer, and the full ``_cmd_daemon_status``
orchestrator. All patched-by-test names (``fetch_snapshot``,
``resolve_daemon_agent``, ``_pid_is_running``, ``_detect_repo_root``,
``_resolve_active_state_dir``, ``_fetch_required_check_names``,
``_resolve_claim_script_for_release``) are looked up dynamically via
the ``cli`` module's namespace so ``monkeypatch.setattr(cli_module,
"<name>", …)`` keeps working.
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
from types import ModuleType

from codex_own_pr._cli_status_checks import _blocker_label as _blocker_label
from codex_own_pr._cli_status_checks import _cli as _cli
from codex_own_pr._cli_status_checks import _fetch_required_check_names as _fetch_required_check_names
from codex_own_pr._cli_status_decisions import _cached_user_decision_summary as _cached_user_decision_summary
from codex_own_pr._cli_status_decisions import _collect_top_decisions as _collect_top_decisions
from codex_own_pr._cli_status_decisions import _render_open_pr_entry as _render_open_pr_entry
from codex_own_pr._cli_status_excluded import _collect_excluded_pr_statuses as _collect_excluded_pr_statuses
from codex_own_pr._cli_status_excluded import _render_open_excluded_prs as _render_open_excluded_prs
from codex_own_pr._cli_status_excluded import _render_unreachable_excluded_prs as _render_unreachable_excluded_prs
from codex_own_pr._cli_status_print import _bucket_tracked_refs as _bucket_tracked_refs
from codex_own_pr._cli_status_print import _print_decisions_needed as _print_decisions_needed
from codex_own_pr._cli_status_print import _print_last_pulse as _print_last_pulse
from codex_own_pr._cli_status_print import _print_status_header as _print_status_header
from codex_own_pr._cli_status_print import _print_tracked_buckets as _print_tracked_buckets
from codex_own_pr._cli_status_print import _print_watch_sets as _print_watch_sets
from codex_own_pr._cli_status_print import _status_daemon_agent as _status_daemon_agent
from codex_own_pr._cli_status_print import _status_tracked_refs as _status_tracked_refs
from codex_own_pr._cli_status_print import _StatusBuckets as _StatusBuckets
from codex_own_pr._cli_status_sections import _print_codex_peers as _print_codex_peers
from codex_own_pr._cli_status_sections import _render_blockers_footer as _render_blockers_footer

# Re-exported: these names lived here before the size-cap split (#1489); callers import them from here.
from codex_own_pr.daemon import (
    PRDaemon,
)
from codex_own_pr.state import (
    DaemonConfig,
    read_config,
)

# Re-exported: these names lived here before the size-cap split (#1489); callers import them from here.

logger = logging.getLogger("codex_own_pr.cli")


def _render_worktree_pool(config: DaemonConfig) -> None:
    """Print the worktree-claim pool summary section, when applicable.

    Resolves ``resolve_daemon_agent`` and
    ``_resolve_claim_script_for_release`` through the cli module so test
    patches on those names continue to apply.
    """
    cli = _cli()
    claim_script = os.path.join(config.repo_root, "scripts", "worktree-claim.sh")
    if not os.path.isfile(claim_script):
        claim_script = cli._resolve_claim_script_for_release(config.repo_root)
    agent = _worktree_pool_agent(cli, config)
    if not (claim_script and agent):
        return
    print(f"\n--- worktree pool ({agent}) ---")
    try:
        result = subprocess.run(
            ["bash", claim_script, "list", agent],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        print(f"worktree-claim list failed: {exc}")
        return
    if result.returncode != 0:
        print(
            f"worktree-claim list exited {result.returncode}; stderr:\n"
            f"{result.stderr.rstrip()}"
        )
    elif result.stdout.strip():
        print(result.stdout.rstrip())
    else:
        print("(no output)")


def _worktree_pool_agent(cli: ModuleType, config: DaemonConfig) -> str:
    if not config.repo_root:
        return ""
    try:
        return cli.resolve_daemon_agent(config.repo_root) or ""
    except Exception as exc:  # noqa: BLE001 — keep status alive
        # Surface the diagnostic instead of letting the unhandled
        # exception abort ``daemon status`` mid-section. Same
        # hidden-failure class as the excluded-PRs renderer
        # above; both call sites must guard the same resolver
        # (#449 review MEDIUM round-2).
        print(
            f"NOTE: status could not resolve daemon agent for "
            f"worktree-pool section (repo_root={config.repo_root!r}): "
            f"{type(exc).__name__}: {exc}; worktree-pool section omitted"
        )
        return ""


def _render_log_tail(state_dir: str) -> None:
    """Print the last 10 daemon-log lines, when present.

    Also surfaces a non-empty ``daemon_stderr.log`` (raw fd-1/fd-2
    capture from the daemon-loop child, hstack#634 defect 2) so an
    operator scanning ``daemon status`` after an apparent silent death
    sees the pointer instead of having to know about the file.
    """
    log_path = os.path.join(state_dir, "daemon.log")
    if os.path.exists(log_path):
        print("\n--- last 10 log lines ---")
        try:
            with open(log_path) as f:
                lines = f.readlines()
            for line in lines[-10:]:
                print(line, end="")
        except OSError:
            pass
    diag_log_path = os.path.join(state_dir, "daemon_stderr.log")
    try:
        diag_size = os.path.getsize(diag_log_path)
    except OSError:
        diag_size = 0
    if diag_size > 0:
        print(
            f"\n--- daemon_stderr.log ({diag_size} bytes) — raw uncaught traceback capture ---"
        )
        try:
            with open(diag_log_path) as f:
                lines = f.readlines()
            for line in lines[-20:]:
                print(line, end="")
        except OSError:
            pass


def cmd_daemon_status(args: argparse.Namespace) -> None:
    """Print daemon status — orchestrator for the full status output.

    Dispatches data collection (``fetch_snapshot``, repo-root /
    state-dir / pid resolution) through the cli module's namespace so
    test patches keep working, then hands the bucketed data to the
    pure render helpers above.
    """
    cli = _cli()
    repo_root = cli._detect_repo_root()
    state_dir = cli._resolve_active_state_dir(repo_root)

    config = read_config(state_dir)
    _print_status_header(cli, state_dir, config)
    refs, excluded_refs, override_refs = _print_watch_sets(state_dir)

    daemon = PRDaemon(config, startup_side_effects=False)
    tracked_refs = _status_tracked_refs(daemon, config, state_dir, refs)
    buckets = _StatusBuckets()
    if config.all_open and excluded_refs:
        buckets.excluded_open_entries, buckets.excluded_unreachable_entries = _collect_excluded_pr_statuses(
            excluded_refs
        )
    _bucket_tracked_refs(cli, state_dir, tracked_refs, buckets)
    _print_decisions_needed(daemon, config, buckets)
    _print_tracked_buckets(daemon, config, state_dir, buckets, override_refs)
    _render_open_excluded_prs(buckets.excluded_open_entries, daemon_agent=_status_daemon_agent(cli, config),
                              repo_root=config.repo_root or None, override_refs=override_refs)
    _render_unreachable_excluded_prs(buckets.excluded_unreachable_entries)
    _print_last_pulse(state_dir)
    _render_worktree_pool(config)
    _render_log_tail(state_dir)

    # End-of-status actionable summary (hstack#305): the operator's
    # primary question on every status query is "is anything blocked
    # on me right now?".
    print()
    _render_blockers_footer(buckets.pending_user_decisions, buckets.blockers_by_class,
                            buckets.probe_degraded_entries, buckets.unreachable_entries)


