"""Split out of pr_writer_lease to keep both under the size cap (#1489); pr_writer_lease re-exports
these names.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import os
import sys
from collections.abc import Callable
from types import ModuleType
from typing import Any, TextIO

from codex_own_pr._pwl_config import (
    LEASE_TOKEN_ENV,
    LeaseConflict,
    LeaseNotOwned,
    LeaseNotShared,
    PRResolutionError,
    _detect_repo_root,
)
from codex_own_pr._pwl_parser import (
    TOKEN_REQUIRED_COMMANDS,
    _cmd_check,
    _cmd_heartbeat,
    _cmd_release,
    _is_shell_format_acquire,
    _missing_token_message,
    _push_lease_ok,
    _replay_after_stdout,
    _split_run_command,
    build_parser,
)
from codex_own_pr._pwl_release import (
    shell_acquire_failure_line,
)
from codex_own_pr._pwl_share import share_if_due
from codex_own_pr._pwl_sweep import (
    _cmd_acquire,
    _cmd_heartbeat_loop,
    _cmd_run,
    _cmd_status,
    _cmd_sweep_broken_pid_leases,
    _Invocation,
    _move_aside_leases_where,
    _resolve_pr_for_branch,
    cli_default_owner_pid,
)


def _seam() -> ModuleType:
    """``codex_own_pr.pr_writer_lease``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.pr_writer_lease")


def guard_push(
    repo_root: str,
    stdin: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    stdin = stdin or sys.stdin
    stderr = stderr or sys.stderr
    repo_root = _detect_repo_root(repo_root)
    token = os.environ.get(LEASE_TOKEN_ENV, "").strip()
    guarded = _pushed_open_pr_branches(repo_root, stdin, stderr)
    if guarded is None:
        return 1
    for pr_number, branch in guarded:
        if not _push_lease_ok(repo_root, pr_number, branch, token, stderr):
            return 1
        # A lease taken before this checkout got the sharing scripts is on GitHub from its next push on.
        share_if_due(repo_root, pr_number, token)
    return 0


def _pushed_open_pr_branches(repo_root: str, stdin: TextIO, stderr: TextIO) -> list[tuple[int, str]] | None:
    """``(PR, branch)`` for each pushed non-default branch with an open PR; ``None`` (reported) if unprovable."""
    guarded: list[tuple[int, str]] = []
    for raw_line in stdin:
        parts = raw_line.split()
        if len(parts) < 3:
            continue
        remote_ref = parts[2]
        if not remote_ref.startswith("refs/heads/"):
            continue
        branch = remote_ref.removeprefix("refs/heads/")
        if branch in {"main", "master"}:
            continue
        try:
            pr_number = _resolve_pr_for_branch(repo_root, branch)
        except PRResolutionError as exc:
            print(
                "hstack/pr-writer-lease: BLOCKED - could not verify whether "
                f"branch {branch!r} maps to an open PR in {repo_root}: {exc}",
                file=stderr,
            )
            return None
        if pr_number is not None:
            guarded.append((pr_number, branch))
    return guarded


def release_leases_held_by_pid(
    pid: int,
    base_dir: str | None = None,
    *,
    skip_pr_numbers: set[int] | None = None,
) -> int:
    """Release every same-host lease whose recorded owner PID == ``pid``.

    Unlike ``sweep_broken_pid_leases`` (which only frees leases whose owner is
    already DEAD), this frees leases owned by a SPECIFIC, possibly-still-alive
    PID. A daemon calls it with ``os.getpid()`` when it self-terminates
    (orphaned supervisor / stale source) so it does not leave the ~28 writer
    leases the #1122 zombie held — blocking every manual push — behind. Only
    same-host leases are touched (a foreign-host PID match is coincidental and
    may belong to a live holder there).

    ``skip_pr_numbers`` (hstack#1150): PRs whose per-PR WRITER child was already
    handled by the orphan-GC child reap (released if dead, RETAINED if still
    pushing). The blanket pid-sweep must NOT touch those — re-freeing a retained
    live-writer lease here re-opens the double-writer race the reap closed. PRs
    not in the set (leaked leases with no live child) are still swept.
    """
    current_host = _seam()._hostname()
    skip = skip_pr_numbers or set()

    def _owned_by_pid_local(metadata: dict[str, Any]) -> bool:
        if str(metadata.get("host") or "") != current_host:
            return False
        try:
            if int(metadata.get("pr_number")) in skip:
                return False
        except (TypeError, ValueError):
            pass
        try:
            return int(metadata.get("pid")) == pid
        except (TypeError, ValueError):
            return False

    return _move_aside_leases_where(_owned_by_pid_local, suffix="released", base_dir=base_dir)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. A failed shell-format ``acquire`` - including an
    argparse rejection such as a branch name where the PR number belongs -
    prints :func:`shell_acquire_failure_line` so an ``eval`` of the output
    fails instead of succeeding on an empty string (hstack#1857).

    The acquire's own stderr is held back and replayed AFTER that sentinel, so
    a caller merging both streams (``claude-own-pr-daemon.sh``'s
    ``acquire_pr_writer_lease`` captures ``2>&1`` and logs only the LAST line)
    still ends on the diagnostic naming the lease holder, not on the sentinel.
    """
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not args_list or args_list[0] != "acquire":
        return _dispatch(args_list)
    # Deciding the format builds a parser, which can itself fail (an invalid
    # TTL env default): until the probe answers, the acquire counts as shell
    # format, so that failure prints the sentinel too.
    shell_format = True
    rc: object = 1
    held_stderr = io.StringIO()
    try:
        with contextlib.redirect_stderr(held_stderr):
            shell_format = _is_shell_format_acquire(args_list)
            rc = _dispatch(args_list)
    except SystemExit as exc:
        rc = 0 if exc.code is None else exc.code
        raise
    finally:
        if rc != 0 and shell_format:
            print(shell_acquire_failure_line(rc))
        _replay_after_stdout(held_stderr.getvalue())
    return int(rc) if isinstance(rc, int) else 1


def _dispatch(argv: list[str]) -> int:
    parser = build_parser()
    argv, run_cmd = _split_run_command(argv)
    args = parser.parse_args(argv)
    repo_root = _detect_repo_root(getattr(args, "repo_root", "") or None)
    token = getattr(args, "token", "") or os.environ.get(LEASE_TOKEN_ENV, "")
    if args.command in TOKEN_REQUIRED_COMMANDS and not token.strip():
        print(f"hstack/pr-writer-lease: {_missing_token_message(args.command, args.pr)}", file=sys.stderr)
        return 1
    # Imported here, not at module top: the handoff module imports this one.
    from codex_own_pr import pr_writer_lease_handoff as handoff

    try:
        if args.command in handoff.HANDOFF_COMMANDS:
            return handoff.dispatch_handoff(args, repo_root, token, cli_default_owner_pid())
        handler = _COMMAND_HANDLERS.get(args.command)
        if handler is not None:
            return handler(_Invocation(args, repo_root, token, run_cmd, parser))
    except LeaseConflict as exc:
        # One line: callers log only the LAST line of this output.
        print(f"hstack/pr-writer-lease: {exc}. Never take a live owner's lease; to ask for it, "
              f"run 'pr-writer-lease.py request {args.pr}'", file=sys.stderr)
        return 75
    except (handoff.HandoffError, LeaseNotOwned, LeaseNotShared, PRResolutionError, TimeoutError, FileExistsError,
            OSError) as exc:
        print(f"hstack/pr-writer-lease: {exc}", file=sys.stderr)
        return 1
    parser.print_help()
    return 2


def _cmd_guard_push(inv: _Invocation) -> int:
    return guard_push(inv.repo_root)


_COMMAND_HANDLERS: dict[str, Callable[[_Invocation], int]] = {
    "run": _cmd_run,
    "acquire": _cmd_acquire,
    "heartbeat": _cmd_heartbeat,
    "heartbeat-loop": _cmd_heartbeat_loop,
    "release": _cmd_release,
    "check": _cmd_check,
    "status": _cmd_status,
    "guard-push": _cmd_guard_push,
    "sweep-broken-pid-leases": _cmd_sweep_broken_pid_leases,
}
