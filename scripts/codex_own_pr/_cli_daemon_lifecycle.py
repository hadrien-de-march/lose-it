"""Daemon start/stop orchestration for the codex own-pr CLI.

``cmd_daemon_start`` and ``cmd_daemon_stop`` are looked up through the
``cli`` module namespace for test patches (``monkeypatch.setattr(
cli_module, "_detect_repo_root", …)`` and similar) — keep the
indirection so existing test fixtures keep working unchanged.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from types import ModuleType

from codex_own_pr._cli_daemon_config import (
    _apply_gh_config_helper_result as _apply_gh_config_helper_result,
)
from codex_own_pr._cli_daemon_config import (
    _env_bool as _env_bool,
)
from codex_own_pr._cli_daemon_config import (
    _env_float as _env_float,
)
from codex_own_pr._cli_daemon_config import (
    _env_int as _env_int,
)
from codex_own_pr._cli_daemon_config import (
    _env_list as _env_list,
)
from codex_own_pr._cli_daemon_config import (
    _env_worktree_gc_mode as _env_worktree_gc_mode,
)
from codex_own_pr._cli_daemon_config import (
    _report_gh_config_import_failure as _report_gh_config_import_failure,
)
from codex_own_pr._cli_daemon_config import (
    _run_gh_config_helper as _run_gh_config_helper,
)
from codex_own_pr._cli_daemon_config import (
    _scope_start_environment as _scope_start_environment,
)
from codex_own_pr._cli_daemon_config import (
    _setup_gh_config_dir_before_first_gh as _setup_gh_config_dir_before_first_gh,
)
from codex_own_pr._cli_daemon_identity import (
    _all_open_daemon_identity_mismatches_open_prs as _all_open_daemon_identity_mismatches_open_prs,
)
from codex_own_pr._cli_daemon_identity import (
    _attach_refs_with_ultramerge_labels as _attach_refs_with_ultramerge_labels,
)
from codex_own_pr._cli_daemon_identity import (
    _foreign_open_prs as _foreign_open_prs,
)
from codex_own_pr._cli_daemon_identity import (
    _gh_list_failure_message as _gh_list_failure_message,
)
from codex_own_pr._cli_daemon_identity import (
    _gh_open_pr_list as _gh_open_pr_list,
)
from codex_own_pr._cli_daemon_identity import (
    _open_pr_heads_or_none as _open_pr_heads_or_none,
)
from codex_own_pr._cli_daemon_identity import (
    _print_all_foreign_warning as _print_all_foreign_warning,
)
from codex_own_pr._cli_daemon_identity import (
    _print_unresolvable_identity as _print_unresolvable_identity,
)
from codex_own_pr._cli_daemon_identity import (
    _warn_if_all_open_daemon_identity_mismatches_open_prs as _warn_if_all_open_daemon_identity_mismatches_open_prs,
)
from codex_own_pr._cli_daemon_process import (
    _abort_start as _abort_start,
)
from codex_own_pr._cli_daemon_process import (
    _await_daemon_ready as _await_daemon_ready,
)
from codex_own_pr._cli_daemon_process import (
    _fork_daemon_loop as _fork_daemon_loop,
)
from codex_own_pr._cli_daemon_process import (
    _refresh_autoclaim_holder_pid as _refresh_autoclaim_holder_pid,
)
from codex_own_pr._cli_daemon_process import (
    _refresh_holder_or_abort as _refresh_holder_or_abort,
)
from codex_own_pr._cli_daemon_process import (
    _spawn_daemon_loop as _spawn_daemon_loop,
)
from codex_own_pr._cli_daemon_process import (
    _start_daemon_loop as _start_daemon_loop,
)
from codex_own_pr._cli_daemon_startup import (
    _apply_ultramerge_flag as _apply_ultramerge_flag,
)
from codex_own_pr._cli_daemon_startup import (
    _attach_or_refuse as _attach_or_refuse,
)
from codex_own_pr._cli_daemon_startup import (
    _attached_to_running_daemon as _attached_to_running_daemon,
)
from codex_own_pr._cli_daemon_startup import (
    _gc_config_from_env as _gc_config_from_env,
)
from codex_own_pr._cli_daemon_startup import (
    _new_daemon_config as _new_daemon_config,
)
from codex_own_pr._cli_daemon_startup import (
    _print_foreign_only_refusal as _print_foreign_only_refusal,
)
from codex_own_pr._cli_daemon_startup import (
    _print_unverified_identity_refusal as _print_unverified_identity_refusal,
)
from codex_own_pr._cli_daemon_startup import (
    _refuse_incompatible_attach as _refuse_incompatible_attach,
)
from codex_own_pr._cli_daemon_startup import (
    _refuse_start_that_would_idle as _refuse_start_that_would_idle,
)
from codex_own_pr._cli_daemon_startup import (
    _start_refs_and_extra as _start_refs_and_extra,
)
from codex_own_pr._gh_cli import gh_executable
from codex_own_pr.child import ChildRuntimeIntegrityError
from codex_own_pr.state import (
    _AGENT_SCOPE_ENV_VAR,
)


def _fail_single_pr_agent_scope_resolution(pr_number: int, detail: str) -> None:
    """Abort a single-PR daemon start before any state-dir or slot claim."""
    print(
        f"hstack#565: refusing to start single-PR daemon for explicit PR "
        f"#{pr_number} before worktree claim: {detail}.",
        file=sys.stderr,
    )
    raise SystemExit(2)


def _maybe_scope_daemon_agent_to_single_pr(repo_root: str, refs: list[int], all_open: bool) -> None:
    """Use a single explicit PR's branch-owner as the daemon agent.

    This runs before state-dir/lock-path computation and before
    ``_maybe_reexec_in_dedicated_worktree`` can claim a slot. Without
    it, ``daemon start 155`` from a shared checkout claims the default
    daemon agent's pool even when PR #155 is on ``morpheus/...``.
    """
    if all_open or len(refs) != 1:
        return
    if os.environ.get("OWN_PR_DAEMON_AGENT", "").strip():
        return

    pr_number = refs[0]
    head_ref = _single_pr_head_ref(pr_number)

    from codex_own_pr.state import resolve_head_ref_owner_identity

    owner = resolve_head_ref_owner_identity(head_ref, repo_root=repo_root) or ""
    if not owner:
        _fail_single_pr_agent_scope_resolution(
            pr_number,
            f"could not derive a daemon owner from head_ref={head_ref!r}",
        )
    os.environ["OWN_PR_DAEMON_AGENT"] = owner
    os.environ[_AGENT_SCOPE_ENV_VAR] = "1"
    print(
        f"hstack#565: using branch owner '{owner}' from PR #{pr_number} "
        f"head_ref='{head_ref}' for this single-PR daemon start.",
        file=sys.stderr,
    )


def _single_pr_head_ref(pr_number: int) -> str:
    """The PR's head branch, refusing the start (via the scope-resolution failure) when it cannot be read."""
    try:
        result = subprocess.run(
            [gh_executable(), "pr", "view", str(pr_number), "--json", "headRefName", "--jq", ".headRefName"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        _fail_single_pr_agent_scope_resolution(
            pr_number,
            f"gh pr view --json headRefName failed "
            f"({type(exc).__name__}: {exc})",
        )
    if result.returncode != 0:
        _fail_single_pr_agent_scope_resolution(
            pr_number,
            f"gh pr view --json headRefName exited rc={result.returncode}: "
            f"{result.stderr.strip()[:200] or 'no stderr'}",
        )
    head_ref = result.stdout.strip()
    if not head_ref:
        _fail_single_pr_agent_scope_resolution(
            pr_number,
            "gh pr view --json headRefName returned an empty headRefName",
        )
    return head_ref


def _cli() -> ModuleType:
    """Return the loaded ``codex_own_pr.cli`` module for late-bound lookups."""
    return sys.modules["codex_own_pr.cli"]


def _refuse_if_supervisor_is_running(repo_root: str) -> None:
    if (
        os.environ.get("OWN_PR_DAEMON_SUPERVISED") == "1"
        and os.environ.get(_AGENT_SCOPE_ENV_VAR) == "1"
        and bool(os.environ.get("OWN_PR_DAEMON_AGENT", "").strip())
    ):
        return

    from codex_own_pr import _supervisor as supervisor_module

    active_supervisor = supervisor_module.running_supervisor_state(repo_root)
    if active_supervisor is None:
        return

    supervisor_path, supervisor_state = active_supervisor
    print(
        "Refusing to start a single-agent daemon while a multi-agent "
        "supervisor is already running for this repo "
        f"(state={supervisor_path!r}, children={supervisor_state.get('children', [])!r}). "
        "Run 'daemon stop --multi-agent' before starting plain 'daemon start'.",
        file=sys.stderr,
    )
    sys.exit(2)


def cmd_daemon_start(args: argparse.Namespace) -> None:
    """Fork a background daemon process."""
    # Operator kill-switch (hstack#1471): refuse the SUPERVISOR start path as the
    # VERY FIRST action — before ``_finalize_daemon_start_args`` /
    # ``_setup_gh_config_dir_before_first_gh`` (line ~628) and before the child is
    # forked. A supervisor enters here (``cli._cmd_daemon_start`` delegates to this
    # function), so without this preflight a start invoked with the switch already
    # engaged would do gh-config isolation work before the forked child's own gate
    # refused. Same shared helper as ``cli._cmd_daemon_loop`` and the ``PRDaemon``
    # constructor gate, so the gates can never diverge. Local import mirrors the
    # module's convention of not importing the heavy ``daemon`` module at load time.
    from codex_own_pr.daemon import refuse_daemon_start_if_disabled

    refuse_daemon_start_if_disabled()
    cli = _cli()
    cli._finalize_daemon_start_args(args)
    repo_root = cli._detect_repo_root()
    owner_scoped = _scope_start_environment(args)
    _setup_gh_config_dir_before_first_gh(repo_root)
    _refuse_if_supervisor_is_running(repo_root)
    _apply_ultramerge_flag(args)
    refs, extra = _start_refs_and_extra(cli, args)
    _maybe_scope_daemon_agent_to_single_pr(repo_root, refs, args.all_open)

    state_dir = cli.compute_state_dir(repo_root)
    lock_path = cli.compute_repo_lock_path(repo_root)
    os.makedirs(state_dir, exist_ok=True)
    if _attached_to_running_daemon(cli, args, repo_root, state_dir, lock_path, refs, extra):
        return
    # Bootstrap from the shared checkout by auto-claiming a dedicated
    # worktree only when we are truly starting a new daemon. Running this
    # before the repo-lock attach logic would leak an unnecessary claim when
    # the caller only meant to add refs to an already-running daemon.
    cli._maybe_reexec_in_dedicated_worktree(repo_root, sys.argv[1:])
    cli._validate_dedicated_worktree(repo_root)
    cli._ensure_github_identity()
    cli.write_config(state_dir, _new_daemon_config(cli, args, repo_root, state_dir, extra))
    _refuse_start_that_would_idle(cli, args, repo_root, owner_scoped)
    if refs or not args.all_open:
        cli.write_watch_refs(state_dir, refs)
    if refs:
        cli.remove_excluded_watch_refs(state_dir, refs)
    _start_daemon_loop(cli, repo_root, state_dir, lock_path)


def cmd_daemon_stop(args: argparse.Namespace) -> None:
    """Stop the running daemon."""
    cli = _cli()
    repo_root = cli._detect_repo_root()
    state_dir = cli._resolve_active_state_dir(repo_root)
    pid = cli._running_daemon_pid_for_state_dir(state_dir)
    if pid is None:
        print("No daemon PID file found", file=sys.stderr)
        sys.exit(1)

    try:
        for ref in cli.list_child_runtime_prs(state_dir):
            cli.stop_child_runtime_for_pr(state_dir, ref)
    except ChildRuntimeIntegrityError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    cli.stop_legacy_child_runtime(state_dir)
    _terminate_daemon_pid(cli, pid)


def _terminate_daemon_pid(cli: ModuleType, pid: int) -> None:
    """SIGTERM the daemon and wait up to 5 s for it to exit (exit 1 on refusal or timeout)."""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        print(f"Daemon pid={pid} not running")
        return
    except PermissionError:
        print(f"Permission denied sending signal to pid={pid}", file=sys.stderr)
        sys.exit(1)

    waited = 0
    while cli._pid_exists(pid):
        if waited >= 50:
            print(
                f"Timed out waiting for daemon PID {pid} to stop.",
                file=sys.stderr,
            )
            sys.exit(1)
        time.sleep(0.1)
        waited += 1

    print(f"Stopped daemon PID {pid}")


def cmd_daemon_loop(args: argparse.Namespace) -> None:
    """Internal: runs the actual daemon loop (forked by 'daemon start').

    NOTE: this is NOT the registered ``_daemon-loop`` handler — the parser wires
    ``_daemon-loop`` to ``cli._cmd_daemon_loop`` (``loop_parser.set_defaults``),
    which carries the operator kill-switch preflight (hstack#1471). This copy is
    retained only as a legacy seam; do NOT add the kill-switch guard here, where
    it would falsely imply coverage of a code path nothing dispatches to.
    """
    cli = _cli()
    repo_root = cli._detect_repo_root()
    _setup_gh_config_dir_before_first_gh(repo_root)
    cli._ensure_github_identity()
    state_dir = args.state_dir or cli.compute_state_dir(repo_root)
    config = cli.read_config(state_dir)
    if not config.repo_root:
        config.repo_root = repo_root
    if not config.state_dir:
        config.state_dir = state_dir

    daemon = cli.PRDaemon(config)
    daemon.run_loop()

