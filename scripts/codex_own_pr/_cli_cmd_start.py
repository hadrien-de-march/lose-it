"""Split out of cli to keep both under the size cap (#1489); cli re-exports these names."""

from __future__ import annotations

import argparse
import importlib
import sys
from types import ModuleType
from typing import TYPE_CHECKING

from codex_own_pr._cli_args import (
    _MAX_CONCURRENT_ENV_VAR,
    _positive_int,
)
from codex_own_pr._cli_cmd_batch import (
    _add_batch_parser,
    _add_daemon_start_foreign_pr_option,
    _add_daemon_start_runtime_options,
    _add_daemon_watch_parsers,
    _add_internal_parsers,
    _add_run_parser,
)
from codex_own_pr._cli_cmd_daemon import (
    _cmd_daemon_stop,
    _in_agent_scoped_daemon_context,
)
from codex_own_pr.daemon import (
    refuse_daemon_start_if_disabled,
)

if TYPE_CHECKING:
    from pathlib import Path

    from codex_own_pr._orphan_gc import OrphanChild, TerminationResult


def _seam() -> ModuleType:
    """``codex_own_pr.cli``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.cli")


def _cmd_daemon_start(args: argparse.Namespace) -> None:
    """Fork a background daemon process. Delegates to ``_cli_daemon_lifecycle``.

    hstack#1051: ``--all-open`` now starts a SINGLE *universal* daemon that
    owns EVERY open non-draft same-repo PR. Agent identity no longer filters
    the watch set; the per-PR writer lease (keyed by PR number) arbitrates
    concurrent writers, so the cross-agent boundary refusal is bypassed in
    this mode. This REVERSES hstack#578's "--all-open defaults to the
    supervisor", which coupled PR ownership to the daemon's (often
    session-inherited) agent slug and silently stranded foreign-owner PRs —
    the 7th recurrence of that coupling (see the issue).

    The per-agent supervisor fan-out is now EXPLICIT via ``--multi-agent``
    (the only route to the supervisor). Owner-scoping — the legacy per-prefix
    isolation where a daemon owns ONLY its agent's PRs — is an explicit
    opt-in via ``--owner-scoped`` (``--strict-agent-prefix`` is the legacy
    alias) and is NEVER silently inherited from a session/worktree env
    (``cmd_daemon_start`` strips the inherited owner-scope env unless the flag
    is passed).

    Operator kill-switch (hstack#1471): ``refuse_daemon_start_if_disabled()`` is the
    VERY FIRST action here — BEFORE the ``multi_agent`` branch dispatches to
    ``cmd_supervisor_start`` and therefore before that branch's ``_detect_repo_root``
    / ``_setup_gh_config_dir_before_first_gh`` gh-config work. This is the REGISTERED
    ``daemon start`` handler (``ds_start.set_defaults(func=_cmd_daemon_start)``), so
    BOTH the supervisor (``--multi-agent``) and single-daemon branches refuse before
    any setup work when the switch is engaged. The single-daemon delegate
    (``_cli_daemon_lifecycle.cmd_daemon_start``) keeps its own first-action gate as a
    backstop; both call the SAME shared helper so they can never diverge.
    """
    refuse_daemon_start_if_disabled()
    if getattr(args, "multi_agent", False):
        repo_root = _seam()._detect_repo_root()
        _seam()._setup_gh_config_dir_before_first_gh(repo_root)
        from codex_own_pr._supervisor import cmd_supervisor_start
        cmd_supervisor_start(args)
        return
    _seam().cmd_daemon_start(args)


def _cmd_daemon_clean_orphans(args: argparse.Namespace) -> None:
    """GC ``_daemon-loop`` children whose owning supervisor is dead.

    Auto-invoked by ``cmd_supervisor_start`` so the operator never
    needs to call it explicitly in the happy path; the standalone
    subcommand is provided so an operator can dry-run / clean
    without restarting the supervisor.
    """
    from pathlib import Path

    from codex_own_pr._orphan_gc import find_orphan_children
    from codex_own_pr.state import (
        repo_env_prefix_for_repo,
        state_dir_segment,
    )

    repo_root = _seam()._detect_repo_root()
    prefix = repo_env_prefix_for_repo(repo_root)
    repo_state_root = Path.home() / ".codex" / state_dir_segment(prefix)
    orphans = find_orphan_children(repo_state_root)
    dry_run = bool(getattr(args, "dry_run", False))
    if not orphans:
        print(f"clean-orphans: no orphan children under {repo_state_root}")
        return
    results, failures = _terminate_listed_orphans(orphans, repo_state_root, dry_run=dry_run)
    _sweep_orphan_leases_and_report(results, failures, dry_run=dry_run)


def _terminate_listed_orphans(
    orphans: list[OrphanChild], repo_state_root: Path, *, dry_run: bool
) -> tuple[list[TerminationResult], int]:
    """List the orphans, terminate them (or not, on a dry run); ``(results, termination failures)``."""
    from codex_own_pr._orphan_gc import terminate_orphans

    print(
        f"clean-orphans: found {len(orphans)} orphan(s) under {repo_state_root}"
        f"{' (dry-run)' if dry_run else ''}"
    )
    for orphan in orphans:
        print(f"  pid={orphan.pid} state={orphan.state_dir.name} cmdline={orphan.cmdline[:80]!r}")
    results = terminate_orphans(orphans, dry_run=dry_run)
    failures = 0
    for result in results:
        status = "OK" if result.ok else "FAIL"
        if not result.ok:
            failures += 1
        print(f"  [{status}] {result.message}")
    return results, failures


def _sweep_orphan_leases_and_report(results: list[TerminationResult], failures: int, *, dry_run: bool) -> None:
    from codex_own_pr._orphan_gc import reap_and_sweep_terminated_orphans

    # hstack#1122 follow-up 2: free the PR-writer leases the reaped orphans
    # held, so they stop blocking manual pushes until the 6h TTL. hstack#1150:
    # reap each terminated orphan's per-PR writer children FIRST (and skip their
    # leases in the blanket sweep) so this CLI path cannot free a lease out from
    # under a live writer — the same race cmd_supervisor_start closes.
    swept, reap_failures = reap_and_sweep_terminated_orphans(results, dry_run=dry_run)
    if swept:
        print(
            f"clean-orphans: released {swept} PR-writer lease(s) held by "
            "reaped orphan(s) (hstack#1122)"
        )
    # hstack#1150: a child-reap failure means a terminated orphan's per-PR WRITER
    # could not be stopped AND its lease could not be re-homed off the dead loop
    # pid (the lease is left stealable). Treat it like a termination failure —
    # exit nonzero so the operator does not read a clean exit as "all leases
    # safe"; the affected pr/state was already logged to stderr.
    if failures or reap_failures:
        print(
            f"clean-orphans: {failures} orphan termination + {reap_failures} "
            "child-reap failure(s) encountered",
            file=sys.stderr,
        )
        sys.exit(1)


def _cmd_daemon_status(args: argparse.Namespace) -> None:
    """Print daemon status. Delegates to ``_cli_status``.

    hstack#421: when ``--multi-agent`` is set the status path
    delegates to the supervisor module, which aggregates per-child
    status into a unified report (per-PR ownership table + each
    child's full status output).
    """
    if getattr(args, "multi_agent", False):
        from codex_own_pr._supervisor import cmd_supervisor_status
        cmd_supervisor_status(args)
        return
    repo_root = _seam()._detect_repo_root()
    from codex_own_pr._supervisor import (
        cmd_supervisor_status,
        running_supervisor_state,
    )
    if (
        not _in_agent_scoped_daemon_context()
        and running_supervisor_state(repo_root) is not None
    ):
        cmd_supervisor_status(args)
        return
    _seam().cmd_daemon_status(args)


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the CLI."""
    parser = argparse.ArgumentParser(
        prog="codex-own-pr",
        description="Codex own-pr daemon and CLI",
    )
    sub = parser.add_subparsers(dest="command")
    _add_daemon_parsers(sub)
    _add_run_parser(sub)
    _add_batch_parser(sub)
    _add_internal_parsers(sub)
    return parser


def _add_daemon_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # -- daemon --
    daemon_parser = sub.add_parser("daemon", help="Daemon management")
    daemon_sub = daemon_parser.add_subparsers(dest="daemon_command")
    _add_daemon_start_parser(daemon_sub)
    _add_daemon_stop_status_parsers(daemon_sub)
    _add_daemon_clean_orphans_parser(daemon_sub)
    _add_daemon_watch_parsers(daemon_sub)


def _add_daemon_start_parser(daemon_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # daemon start
    ds_start = daemon_sub.add_parser("start", help="Start the daemon")
    _add_daemon_start_selection_options(ds_start)
    _add_daemon_start_runtime_options(ds_start)
    _add_daemon_start_concurrency_option(ds_start)
    _add_daemon_start_multi_agent_option(ds_start)
    _add_daemon_start_scoping_options(ds_start)
    _add_daemon_start_foreign_pr_option(ds_start)
    ds_start.add_argument("positional", nargs="*", help="PR refs [-- extra instructions]")
    ds_start.set_defaults(func=_cmd_daemon_start)


def _add_daemon_start_selection_options(ds_start: argparse.ArgumentParser) -> None:
    ds_start.add_argument("--all-open", action="store_true", help="Watch all open PRs")
    ds_start.add_argument(
        "--ultramerge",
        action="store_true",
        dest="ultramerge",
        help=(
            "Operator-confirmed velocity-override mode. When set, the "
            "daemon's per-PR sessions are invoked with the ``ultramerge`` "
            "prompt token so HIGH findings get deferred via Rule 3 "
            "instead of blocking the parent. Follow-up PRs the daemon "
            "creates do NOT inherit ultramerge (single-level bound). "
            "See ``templates/claude/commands/own-pr.md`` for the full "
            "policy. Explicitly opts out of the standard "
            "'HIGH = absolute merge block' invariant."
        ),
    )
    ds_start.add_argument(
        "--model",
        default="gpt-5.5",
        help="Codex model for child ownership runs (default: gpt-5.5)",
    )


def _add_daemon_start_concurrency_option(ds_start: argparse.ArgumentParser) -> None:
    # Concurrency cap (hstack#299): static gate on the number of
    # children the daemon spawns simultaneously. Defaults to 4 but
    # can be overridden via ``HSTACK_OWN_PR_MAX_CONCURRENT_CHILDREN``
    # env var so operators can tune it without modifying the daemon
    # service file. Recommended budget: ``N × peak_ci_memory ≤
    # vm_total − main_stack_overhead`` — for a 31GB Docker VM with
    # a ~6GB main stack and ~3-4GB peak per ``pytest -n 4 + mypy
    # strict`` child, the safe cap is N=2-3, NOT 4. The CLI flag
    # takes precedence over the env var; the env var takes
    # precedence over the hard-coded default. hstack#302's pre-
    # flight memory-pressure check is a runtime safety net on top
    # of this static gate.
    ds_start.add_argument(
        "--max-workers",
        "--max-concurrent",
        "--max-concurrent-children",
        dest="max_concurrent",
        type=_positive_int,
        default=None,
        help=(
            "Max concurrent children (default: 4 or "
            f"${_MAX_CONCURRENT_ENV_VAR} if set). "
            "Tune to N where N × peak_ci_memory ≤ vm_total − "
            "main_stack_overhead; default 4 was the trigger for "
            "the 2026-04-28 Docker VM kernel panic on a 31GB host. "
            "hstack#299."
        ),
    )


def _add_daemon_start_multi_agent_option(ds_start: argparse.ArgumentParser) -> None:
    ds_start.add_argument(
        "--multi-agent",
        action="store_true",
        dest="multi_agent",
        help=(
            "hstack#421: enable multi-agent supervisor mode. The "
            "supervisor enumerates open PRs (typically with --all-open), "
            "groups them by branch-owner agent identity, and spawns one "
            "single-agent child daemon per group. Each child preserves "
            "the cross-agent boundary check fail-CLOSED. Use this when "
            "the open PR set has mixed-owner branches "
            "(``data-agent/...``, ``cto-agent/...``, etc.) and one daemon "
            "identity cannot cover the full set."
        ),
    )


def _add_daemon_start_scoping_options(ds_start: argparse.ArgumentParser) -> None:
    ds_start.add_argument(
        "--owner-scoped",
        action="store_true",
        dest="owner_scoped",
        help=(
            "hstack#1051: opt INTO owner-scoping — the daemon owns ONLY "
            "open PRs whose branch-owner prefix matches its agent "
            "identity (the legacy per-prefix isolation). Default "
            "``--all-open`` is now a single UNIVERSAL daemon that owns "
            "EVERY open PR (the per-PR writer lease arbitrates concurrent "
            "writers). Owner-scoping is EXPLICIT and is never silently "
            "inherited from a session/worktree env. The multi-agent "
            "supervisor sets this on each child it spawns."
        ),
    )
    ds_start.add_argument(
        "--strict-agent-prefix",
        action="store_true",
        dest="strict_agent_prefix",
        help=(
            "Deprecated alias for ``--owner-scoped`` (hstack#1051). "
            "Previously (hstack#578) it opted out of the supervisor "
            "default; now that ``--all-open`` is a single universal "
            "daemon by default, this flag just opts into owner-scoping."
        ),
    )


def _add_daemon_stop_status_parsers(daemon_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # daemon stop
    ds_stop = daemon_sub.add_parser("stop", help="Stop the daemon")
    ds_stop.add_argument(
        "--multi-agent",
        action="store_true",
        dest="multi_agent",
        help="hstack#421: stop the multi-agent supervisor and every child daemon it tracks.",
    )
    ds_stop.set_defaults(func=_cmd_daemon_stop)
    # daemon status
    ds_status = daemon_sub.add_parser("status", help="Show daemon status")
    ds_status.add_argument(
        "--multi-agent",
        action="store_true",
        dest="multi_agent",
        help="hstack#421: show aggregated status for the multi-agent supervisor and its children.",
    )
    ds_status.set_defaults(func=_cmd_daemon_status)


def _add_daemon_clean_orphans_parser(daemon_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # daemon clean-orphans (hstack#???)
    ds_clean = daemon_sub.add_parser(
        "clean-orphans",
        help=(
            "GC ``_daemon-loop`` children whose owning supervisor is "
            "dead or missing (operator-runnable; also auto-invoked on "
            "``daemon start --multi-agent``)."
        ),
    )
    ds_clean.add_argument(
        "--dry-run",
        action="store_true",
        help="Report orphans without sending any signal.",
    )
    ds_clean.set_defaults(func=_cmd_daemon_clean_orphans)
