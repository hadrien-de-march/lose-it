"""Part of ``gpu-training-lease``, split out for the size cap (#1489).

``gpu-training-lease`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``gpu-training-lease.<name>``.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

_HOST: ModuleType  # set by gpu-training-lease._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``gpu-training-lease`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _cmd_claim(args: argparse.Namespace) -> int:
    path = Path(args.lease).expanduser()
    if not _seam()._pid_alive(args.owner_pid):
        print(
            f"gpu-training-lease: refusing to claim; owner pid {args.owner_pid} is not alive",
            file=sys.stderr,
        )
        return _seam().EXIT_NOT_ACTIVE
    with _seam()._LeaseLock(path):
        refusal = _seam()._claim_refusal_under_lock(path, args)
        if refusal is not None:
            return refusal
        lease = _seam()._new_lease_record(args)
        if args.dry_run:
            return _seam()._dry_run_claim(path, lease, args)
        failure = _seam()._write_lease_and_yield_host(path, lease, args)
        if failure is not None:
            return failure
    _seam()._print_claimed_lease(args.format, path, lease)
    return 0


def _cmd_heartbeat(args: argparse.Namespace) -> int:
    path = Path(args.lease).expanduser()
    with _seam()._LeaseLock(path):
        status, data = _seam()._lease_status(path)
        if status != "active" or data is None:
            return _seam().EXIT_NOT_ACTIVE
        _seam()._require_token(data, args.token, force=False, context=f"heartbeat {path}")
        data["heartbeat_at"] = _seam()._now()
        _seam()._write_json(path, data)
    if not args.quiet:
        print(f"gpu-training-lease: heartbeat {path}")
    return 0


def _cmd_heartbeat_loop(args: argparse.Namespace) -> int:
    interval = max(1, args.interval_seconds)
    while True:
        rc = _cmd_heartbeat(args)
        if rc != 0:
            return rc
        owner_pid = _seam()._read_json(Path(args.lease).expanduser()) or {}
        if not _seam()._pid_alive(owner_pid.get("owner_pid")):
            return _seam().EXIT_NOT_ACTIVE
        time.sleep(interval)


def _cmd_release(args: argparse.Namespace) -> int:
    path = Path(args.lease).expanduser()
    with _seam()._LeaseLock(path):
        status, data = _seam()._lease_status(path)
        if status == "missing" or data is None:
            if args.idempotent:
                return 0
            print(f"gpu-training-lease: no lease at {path}", file=sys.stderr)
            return _seam().EXIT_NOT_ACTIVE
        _seam()._require_token(data, args.token, force=args.force, context=f"release {path}")
        try:
            if not args.no_resume_host:
                _seam()._resume_host(data, args, dry_run=args.dry_run, lease_path=path)
        except (OSError, subprocess.CalledProcessError, _seam().LeaseResumeError, _seam().PoolPrefixUnresolvedError) as exc:
            print(
                "gpu-training-lease: resume command failed; keeping lease for retry: "
                f"{_seam()._command_failure_summary(exc)}",
                file=sys.stderr,
            )
            return _seam()._failure_exit_code(exc)
        _seam()._remove_lease(path, dry_run=args.dry_run)
    print(f"gpu-training-lease: released {path}")
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    path = Path(args.lease).expanduser()
    with _seam()._LeaseLock(path):
        status, data = _seam()._lease_status(path)
        if status == "active":
            print(f"gpu-training-lease: active; not reconciling: {_seam()._summary(data)}")
            return 0
        if status == "missing" or data is None:
            print("gpu-training-lease: no lease to reconcile")
            return 0
        try:
            if not args.no_resume_host:
                _seam()._resume_host(data, args, dry_run=args.dry_run, lease_path=path)
        except (OSError, subprocess.CalledProcessError, _seam().LeaseResumeError, _seam().PoolPrefixUnresolvedError) as exc:
            print(
                "gpu-training-lease: reconcile resume failed; keeping lease: "
                f"{_seam()._command_failure_summary(exc)}",
                file=sys.stderr,
            )
            return _seam()._failure_exit_code(exc)
        _seam()._remove_lease(path, dry_run=args.dry_run)
    print(f"gpu-training-lease: reconciled expired lease at {path}")
    return 0


def _cmd_guard_colima_autostart(args: argparse.Namespace) -> int:
    path = Path(args.lease).expanduser()
    status, data = _seam()._lease_status(path)
    if status == "active":
        print(f"gpu-training-lease: active; skip Colima autostart: {_seam()._summary(data)}", file=sys.stderr)
        return _seam().EXIT_ACTIVE_GUARD
    if status == "expired" and args.reconcile:
        return _cmd_reconcile(args)
    return 0


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--lease", default=str(_seam()._default_lease_path()), help="lease file path")


def _add_host_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--actions-runners-base",
        default=None,
        help=(
            "base directory containing actions-runner directories (defaults to "
            "$HSTACK_ACTIONS_RUNNERS_BASE or ~/VibeCode/ActionsRunners); an explicit "
            "absolute value is required to recover legacy relative lease paths"
        ),
    )
    parser.add_argument("--colima-bin", default=None, help="path to colima binary")
    parser.add_argument(
        "--runner-maintain-bin",
        default=None,
        help="path to the drain-first runner-maintain.sh helper",
    )
    parser.add_argument("--no-stop-colima", action="store_true", help="do not stop Colima during host yield")
    parser.add_argument("--no-pause-runners", action="store_true", help="do not stop runner services during host yield")
    parser.add_argument("--no-resume-colima", action="store_true", help="do not start Colima on release/reconcile")
    parser.add_argument("--no-resume-host", action="store_true", help="do not resume stopped services")
    parser.add_argument("--dry-run", action="store_true", help="print service actions without mutating")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="host-local GPU training lease for shared CI Macs")
    sub = parser.add_subparsers(dest="command", required=True)
    # Subcommands are added in the order ``--help`` lists them.
    _add_query_parsers(sub)
    _add_claim_parser(sub)
    _add_heartbeat_parsers(sub)
    _add_release_parsers(sub)
    return parser


def _add_query_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    status = sub.add_parser("status", help="show lease status")
    _add_common(status)
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=_seam()._cmd_status)

    active = sub.add_parser("is-active", help="exit 0 when an unexpired live-owner lease exists")
    _add_common(active)
    active.set_defaults(func=_seam()._cmd_is_active)


def _add_claim_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    claim = sub.add_parser("claim", help="claim the GPU training lease")
    _add_common(claim)
    _add_host_args(claim)
    claim.add_argument("--owner", required=True)
    claim.add_argument("--owner-pid", type=int, default=os.getppid())
    claim.add_argument("--reason", required=True)
    claim.add_argument("--ttl-seconds", type=_seam()._positive_int, default=_seam().DEFAULT_TTL_SECONDS)
    claim.add_argument("--yield-host", action="store_true", help="stop Colima and runner services after claiming")
    claim.add_argument("--format", choices=("text", "json", "shell"), default="text")
    claim.set_defaults(func=_cmd_claim)


def _add_heartbeat_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    heartbeat = sub.add_parser("heartbeat", help="refresh the lease heartbeat")
    _add_common(heartbeat)
    heartbeat.add_argument("--token", default=os.environ.get("HSTACK_GPU_TRAINING_LEASE_TOKEN"))
    heartbeat.add_argument("--quiet", action="store_true")
    heartbeat.set_defaults(func=_cmd_heartbeat)

    heartbeat_loop = sub.add_parser("heartbeat-loop", help="heartbeat until the lease is released or owner dies")
    _add_common(heartbeat_loop)
    heartbeat_loop.add_argument("--token", default=os.environ.get("HSTACK_GPU_TRAINING_LEASE_TOKEN"))
    heartbeat_loop.add_argument("--interval-seconds", type=int, default=_seam().DEFAULT_HEARTBEAT_INTERVAL_SECONDS)
    heartbeat_loop.add_argument("--quiet", action="store_true")
    heartbeat_loop.set_defaults(func=_cmd_heartbeat_loop)


def _add_release_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    release = sub.add_parser("release", help="release the lease and resume yielded host services")
    _add_common(release)
    _add_host_args(release)
    release.add_argument("--token", default=os.environ.get("HSTACK_GPU_TRAINING_LEASE_TOKEN"))
    release.add_argument("--force", action="store_true", help="release without matching token")
    release.add_argument("--idempotent", action="store_true", help="missing lease exits 0")
    release.set_defaults(func=_cmd_release)

    reconcile = sub.add_parser("reconcile", help="resume services for an expired lease and remove it")
    _add_common(reconcile)
    _add_host_args(reconcile)
    reconcile.set_defaults(func=_cmd_reconcile)

    guard = sub.add_parser("guard-colima-autostart", help="exit 75 when Colima autostart should yield")
    _add_common(guard)
    _add_host_args(guard)
    guard.add_argument(
        "--reconcile",
        action="store_true",
        help="resume/remove expired leases before allowing autostart",
    )
    guard.set_defaults(func=_cmd_guard_colima_autostart)


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_add_claim_parser', '_add_common', '_add_heartbeat_parsers', '_add_host_args', '_add_query_parsers',
    '_add_release_parsers', '_cmd_claim', '_cmd_guard_colima_autostart', '_cmd_heartbeat', '_cmd_heartbeat_loop',
    '_cmd_reconcile', '_cmd_release', '_parser',
)
