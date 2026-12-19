"""Split out of pr_writer_lease to keep both under the size cap (#1489); pr_writer_lease re-exports
these names.
"""

from __future__ import annotations

import argparse
import importlib
import sys
from types import ModuleType
from typing import NoReturn, TextIO

from codex_own_pr._pwl_config import (
    _INIT_PID,
    DEFAULT_TTL_SECONDS,
    HEARTBEAT_LOOP_DEFAULT_INTERVAL_SECONDS,
    HEARTBEAT_LOOP_EXIT_DEADLINE,
    HEARTBEAT_LOOP_EXIT_OWNER_DEAD,
    LEASE_TOKEN_ENV,
    TTL_SECONDS_ENV,
    LeaseNotOwned,
    format_holder,
)
from codex_own_pr._pwl_release import (
    validate_lease,
)
from codex_own_pr._pwl_sweep import (
    _Invocation,
    _print_notice,
)


def _seam() -> ModuleType:
    """``codex_own_pr.pr_writer_lease``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.pr_writer_lease")


def _push_lease_ok(repo_root: str, pr_number: int, branch: str, token: str, stderr: TextIO) -> bool:
    if not token:
        print(
            "hstack/pr-writer-lease: BLOCKED - push updates open PR "
            f"#{pr_number} branch {branch!r} without {LEASE_TOKEN_ENV}.",
            file=stderr,
        )
        print(
            "hstack/pr-writer-lease: acquire a writer lease first or let "
            "the owning daemon finish.",
            file=stderr,
        )
        return False
    try:
        validate_lease(repo_root=repo_root, pr_number=pr_number, token=token)
    except LeaseNotOwned as exc:
        print(
            "hstack/pr-writer-lease: BLOCKED - invalid writer lease for "
            f"open PR #{pr_number} branch {branch!r}: {exc}",
            file=stderr,
        )
        return False
    return True


def _parse_positive_pid(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--owner-pid expects a positive integer; got {raw!r}"
        ) from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(
            f"--owner-pid expects a positive integer; got {value}"
        )
    if value == _INIT_PID:
        raise argparse.ArgumentTypeError(
            f"--owner-pid must not be {_INIT_PID} (init/launchd): a lease "
            "recording it never expires and cannot be swept. Pass the live "
            'session\'s PID — "$$" evaluated in the LONG-LIVED shell, not in '
            "a one-shot subshell that exits before the lease is used."
        )
    return value


def _add_repo_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo-root",
        default="",
        help="Repository root; defaults to git rev-parse --show-toplevel from cwd.",
    )


def _add_holder_args(parser: argparse.ArgumentParser, *, holder_kind: str) -> None:
    parser.add_argument("pr", type=int)
    _add_holder_options(parser, holder_kind=holder_kind)


def _add_holder_options(parser: argparse.ArgumentParser, *, holder_kind: str) -> None:
    _add_repo_arg(parser)
    parser.add_argument("--owner", default="")
    parser.add_argument("--engine", default="")
    parser.add_argument("--holder-kind", default=holder_kind)
    parser.add_argument(
        "--ttl-seconds",
        type=int,
        default=None,
        help=f"lease TTL in seconds; default: ${TTL_SECONDS_ENV}, else {DEFAULT_TTL_SECONDS}",
    )


def _add_acquire_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--format", choices=("shell", "json"), default="shell")
    parser.add_argument(
        "--owner-pid",
        type=_parse_positive_pid,
        default=None,
        help=(
            "PID of the long-lived caller to record as the lease owner. "
            "Defaults to the shell running 'eval \"$(... acquire ...)\"' (the "
            "parent process, climbing past forked substitution/pipeline "
            "subshells), never this short-lived python3 process, whose pid is "
            "dead by the time the write runs. Pass --owner-pid \"$$\" to name a "
            "different long-lived owner."
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Acquire/check/release PR writer leases")
    sub = parser.add_subparsers(dest="command", required=True)

    acquire = sub.add_parser(
        "acquire",
        help=(
            "Acquire a PR writer lease. For a one-shot write prefer 'run', which "
            "cannot push unleased. If you eval the shell output, gate on the "
            "substitution's own status: "
            'lease_env="$(... acquire ...)" && eval "$lease_env" && <write>.'
        ),
    )
    _add_holder_args(acquire, holder_kind="manual")
    _add_acquire_options(acquire)

    run = sub.add_parser(
        "run",
        help=(
            "Hold the lease for exactly one command: acquire, run it with the "
            "lease env exported, ALWAYS release. The command never runs when "
            "acquisition fails, and no token has to survive a shell boundary: "
            "'pr-writer-lease.py run <pr> -- git push origin HEAD:<branch>'."
        ),
    )
    _add_holder_args(run, holder_kind="manual-run")
    _add_heartbeat_parsers(sub)
    _add_lease_query_parsers(sub)
    # Imported here, not at module top: the handoff module imports this one.
    from codex_own_pr.pr_writer_lease_handoff import add_handoff_parsers

    add_handoff_parsers(sub, _add_repo_arg)
    return parser


def _add_heartbeat_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    heartbeat = sub.add_parser("heartbeat", help="Refresh a held lease heartbeat")
    heartbeat.add_argument("pr", type=int)
    _add_repo_arg(heartbeat)
    heartbeat.add_argument("--token", default="")

    _add_heartbeat_loop_parser(sub)


def _add_heartbeat_loop_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    heartbeat_loop = sub.add_parser(
        "heartbeat-loop",
        help=(
            "Refresh a held lease every --interval-seconds until a terminal "
            "state: lease released/taken over (exit 0), recorded owner PID "
            f"dead (exit {HEARTBEAT_LOOP_EXIT_OWNER_DEAD}), or runtime budget "
            f"exhausted (exit {HEARTBEAT_LOOP_EXIT_DEADLINE}; --max-seconds, "
            "default = the lease's ttl_seconds). ALWAYS use this instead of a "
            "hand-rolled 'while true; do … heartbeat …; sleep …; done &' "
            "shell loop — orphaned shell loops observe no terminal state and "
            "run forever (QTP #2477: 15 days past merge)."
        ),
    )
    heartbeat_loop.add_argument("pr", type=int)
    _add_repo_arg(heartbeat_loop)
    heartbeat_loop.add_argument("--token", default="")
    heartbeat_loop.add_argument(
        "--interval-seconds",
        type=float,
        default=HEARTBEAT_LOOP_DEFAULT_INTERVAL_SECONDS,
        help="Seconds between beats (default %(default)s).",
    )
    _add_heartbeat_loop_budget_arg(heartbeat_loop)


def _add_heartbeat_loop_budget_arg(heartbeat_loop: argparse.ArgumentParser) -> None:
    heartbeat_loop.add_argument(
        "--max-seconds",
        type=float,
        default=None,
        help=(
            "Hard runtime budget; the loop exits "
            f"{HEARTBEAT_LOOP_EXIT_DEADLINE} once exhausted. Defaults to the "
            "lease's ttl_seconds — a heartbeat loop outliving the ownership "
            "TTL means the owner forgot it."
        ),
    )


def _add_lease_query_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    release = sub.add_parser("release", help="Release a held PR writer lease")
    release.add_argument("pr", type=int)
    _add_repo_arg(release)
    release.add_argument("--token", default="")

    check = sub.add_parser("check", help="Check that a lease token is valid")
    check.add_argument("pr", type=int)
    _add_repo_arg(check)
    check.add_argument("--token", default="")

    status = sub.add_parser("status", help="Show the active lease, if any")
    status.add_argument("pr", type=int)
    _add_repo_arg(status)

    guard_push_parser = sub.add_parser("guard-push", help="Pre-push guard for open PR branches")
    _add_repo_arg(guard_push_parser)

    sub.add_parser(
        "sweep-broken-pid-leases",
        help=(
            "Move local lease dirs whose recorded PID is dead aside. "
            "Called once per daemon startup to clear leases written by "
            "the legacy CLI shape that recorded the python3 acquire "
            "subprocess PID."
        ),
    )


class _FormatProbeError(Exception):
    pass


class _FormatProbeParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _FormatProbeError(message)


def _is_shell_format_acquire(argv: list[str]) -> bool:
    """True unless argparse itself would read this ``acquire`` as ``--format json``.

    The format is decided by a probe parser carrying the SAME option set as the
    real ``acquire`` subparser, so last-option-wins, ``--format=json`` and
    abbreviations such as ``--form json`` resolve exactly as they do for the
    real parse - no hand model of argparse to drift from it (hstack#1857). The
    ``pr`` positional is relaxed so an argparse rejection of it still yields a
    format. An option list argparse itself rejects (ambiguous or invalid
    option) has no effective format and fails CLOSED to shell.
    """
    if not argv or argv[0] != "acquire":
        return False
    probe = _FormatProbeParser(add_help=False)
    probe.add_argument("positionals", nargs="*")
    _add_holder_options(probe, holder_kind="manual")
    _add_acquire_options(probe)
    try:
        namespace, _unknown = probe.parse_known_args(argv[1:])
    except _FormatProbeError:
        return True
    return bool(namespace.format != "json")


# Every subcommand that can only act on a lease this shell already holds.
TOKEN_REQUIRED_COMMANDS = frozenset({"release", "check", "heartbeat", "heartbeat-loop", "handoff"})


def _missing_token_message(command: str, pr_number: int) -> str:
    return (
        f"{command} PR #{pr_number}: no lease token - pass --token or set "
        f"{LEASE_TOKEN_ENV}. The token exists only in the shell that eval'd "
        "'acquire --format shell'; a fresh shell cannot recover it. For a "
        f"one-shot write use 'pr-writer-lease.py run {pr_number} -- <command>', "
        "which acquires and releases inside ONE process."
    )


def _replay_after_stdout(text: str) -> None:
    # stdout is block-buffered on a pipe; flushing it first is what puts the
    # replayed stderr after it on a merged stream.
    sys.stdout.flush()
    if text:
        sys.stderr.write(text)
        sys.stderr.flush()


def _split_run_command(argv: list[str]) -> tuple[list[str], list[str]]:
    """Split ``run``'s own options from the command after the FIRST ``--``.

    Done before argparse because ``nargs=REMAINDER`` after the ``pr``
    positional swallows every option that follows it (``run 7 --owner x --
    git push`` would try to execute ``--owner``).
    """
    if not argv or argv[0] != "run" or "--" not in argv:
        return argv, []
    index = argv.index("--")
    return argv[:index], argv[index + 1 :]


def _cmd_heartbeat(inv: _Invocation) -> int:
    from codex_own_pr import pr_writer_lease_handoff as handoff

    beaten = _seam().heartbeat_lease(repo_root=inv.repo_root, pr_number=inv.args.pr, token=inv.token)
    _print_notice(handoff.pending_request_notice(beaten, inv.args.pr))
    return 0


def _cmd_release(inv: _Invocation) -> int:
    _seam().release_lease(repo_root=inv.repo_root, pr_number=inv.args.pr, token=inv.token)
    return 0


def _cmd_check(inv: _Invocation) -> int:
    from codex_own_pr import pr_writer_lease_handoff as handoff

    metadata = validate_lease(repo_root=inv.repo_root, pr_number=inv.args.pr, token=inv.token)
    print(format_holder(metadata))
    _print_notice(handoff.pending_request_notice(metadata, inv.args.pr))
    return 0
