"""Part of ``gpu-training-lease``, split out for the size cap (#1489).

``gpu-training-lease`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``gpu-training-lease.<name>``.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import socket
import subprocess
import sys
from pathlib import Path
from types import ModuleType

_HOST: ModuleType  # set by gpu-training-lease._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``gpu-training-lease`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _prepare_runner_resumes(
    data: dict[str, object],
    args: argparse.Namespace,
) -> tuple[list[tuple[Path, Path, str]], bool]:
    """Validate every runner action before any Colima or runner mutation.

    Every fallible derivation a resume needs happens HERE, in front of the
    caller's single migration write: the recorded paths and helpers, and the pool
    prefix a legacy action never recorded (``_pool_prefix_for_resume``). A
    derivation that fails therefore leaves the host untouched and the lease
    retryable, and one that succeeds is journalled before it is used, so no retry
    has to reproduce it.
    """

    version = _seam()._validated_lease_version(data)
    actions_raw = _seam()._validated_yield_actions(data)
    migrated = False
    retain_legacy_version = False
    prepared: list[tuple[Path, Path, str]] = []
    # Shared across actions so one maintainer is asked once, no matter how many
    # of its runners a legacy lease recorded.
    resolved_prefixes: dict[str, str] = {}
    for index, action in enumerate(actions_raw):
        kind, action_row = _seam()._validated_action(index, action)
        if kind == "colima":
            colima_migrated, colima_retains_legacy = _prepare_colima_action(action_row, args, version)
            migrated = migrated or colima_migrated
            retain_legacy_version = retain_legacy_version or colima_retains_legacy
            continue
        entry, runner_migrated = _seam()._prepare_runner_action(action_row, args, version, resolved_prefixes)
        migrated = migrated or runner_migrated
        prepared.append(entry)

    if version == 1 and not retain_legacy_version:
        data["version"] = _seam().LEASE_VERSION
        migrated = True
    return prepared, migrated


def _prepare_colima_action(
    action: dict[str, object], args: argparse.Namespace, version: int
) -> tuple[bool, bool]:
    """Validate (and maybe migrate) one Colima action: ``(migrated, retain the legacy version)``."""
    colima_bin = action.get("bin")
    if not isinstance(colima_bin, str) or not colima_bin:
        raise _seam().LeaseResumeError(
            f"corrupt lease Colima action has invalid bin={colima_bin!r}; "
            "keeping lease for recovery"
        )
    colima_path = Path(colima_bin).expanduser()
    configured_colima = args.colima_bin or os.environ.get(
        "HSTACK_GPU_LEASE_COLIMA_BIN"
    )
    if not colima_path.is_absolute():
        return _prepare_relative_colima_action(action, args, version, colima_bin, configured_colima)
    # ``--no-resume-colima`` deliberately declines this recovery
    # action. Retain the v2 absolute-identity validation above,
    # but do not require an unused historical executable to exist
    # before independently restarting recorded runners.
    if args.no_resume_colima:
        return False, False
    return _seam()._prepare_absolute_colima_action(action, args, colima_bin, colima_path, configured_colima), False


def _prepare_relative_colima_action(
    action: dict[str, object],
    args: argparse.Namespace,
    version: int,
    colima_bin: str,
    configured_colima: object,
) -> tuple[bool, bool]:
    if version != 1:
        raise _seam().LeaseResumeError(
            f"version-{version} lease has relative Colima bin "
            f"{colima_bin!r}; keep the lease and retry legacy recovery "
            "with an explicit absolute --colima-bin"
        )
    if args.no_resume_colima:
        # There is no safe absolute identity to invent for an
        # intentionally skipped legacy action. Keep the lease v1
        # if a later runner restart fails, so the same explicit
        # no-resume recovery remains valid on retry.
        return False, True
    if not configured_colima:
        raise _seam().LeaseResumeError(
            "version-1 lease has relative Colima bin "
            f"{colima_bin!r}; keep the lease and retry legacy recovery "
            "with an explicit absolute --colima-bin"
        )
    action["bin"] = str(_seam()._explicit_colima_bin(args))
    return True, False


def _resume_host(
    data: dict[str, object],
    args: argparse.Namespace,
    *,
    dry_run: bool,
    lease_path: Path | None = None,
) -> None:
    runner_resumes, migrated = _prepare_runner_resumes(data, args)
    actions_raw = data.get("yield_actions", [])
    if not isinstance(actions_raw, list):
        raise AssertionError("yield_actions validation did not preserve a list")
    # Persist the schema/path migration before touching Colima or a runner. If
    # a later start fails, the retained lease is retryable from any CWD and
    # names the exact pool that still needs recovery -- INCLUDING a prefix that
    # had to be re-derived for a legacy action, so the retry replays a recorded
    # value instead of re-running the resolver that produced it.
    if migrated and not dry_run and lease_path is not None:
        _seam()._write_json(lease_path, data)
    # Restore Colima BEFORE the runners — the reverse of the drain order, which
    # stops runners before Colima. A runner brought up first can pick a
    # Docker-dependent job while Colima is still stopped (immediate CI failure),
    # and a failure partway through starting the runners would otherwise skip the
    # Colima-start step entirely, leaving Docker down after release. Bring Docker
    # back first, then re-enable the runners that consume it.
    if not args.no_resume_colima:
        _restart_recorded_colima(actions_raw, dry_run=dry_run)
    # Every entry already carries its prefix: journalled at claim time, or
    # re-derived AND backfilled by the validation pass above -- which ran before
    # this function mutated anything, and whose result the write above persisted.
    # Nothing here re-runs the fallible resolver, because calling it between two
    # starts is how rollback failed on exactly the condition that made the drain
    # fail (hstack#1508 review round 13 HIGH), and calling it on a retry is how a
    # once-resolved legacy lease still ended up unreleasable (round 17 HIGH).
    for runner_dir, runner_maintain, pool_prefix in runner_resumes:
        maintain_env = _seam()._runner_pool_env_for_prefix(
            os.environ.copy(), str(runner_dir.parent), pool_prefix
        )
        _seam()._run_command(
            [str(runner_maintain), runner_dir.name, "start"],
            dry_run=dry_run,
            env=maintain_env,
        )


def _restart_recorded_colima(actions_raw: list[object], *, dry_run: bool) -> None:
    """``colima start`` for every Colima the yield stopped (validated action objects only)."""
    for action in actions_raw:
        if not isinstance(action, dict):
            raise AssertionError("yield_actions validation did not preserve objects")
        if action.get("kind") != "colima":
            continue
        colima = str(action["bin"])
        _seam()._run_command([colima, "start"], dry_run=dry_run)


def _remove_lease(path: Path, *, dry_run: bool) -> None:
    if dry_run:
        print(f"[dry-run] remove {path}")
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _cmd_status(args: argparse.Namespace) -> int:
    path = Path(args.lease).expanduser()
    status, data = _seam()._lease_status(path)
    if args.json:
        payload = {
            "path": str(path),
            "status": status,
            "active": status == "active",
            "lease": data,
        }
        print(json.dumps(payload, sort_keys=True))
    elif status == "missing":
        print(f"gpu-training-lease: no lease at {path}")
    elif status == "expired":
        print(f"gpu-training-lease: expired {path}: {_seam()._summary(data)}")
    else:
        print(f"gpu-training-lease: active {path}: {_seam()._summary(data)}")
    return 0


def _cmd_is_active(args: argparse.Namespace) -> int:
    status, _ = _seam()._lease_status(Path(args.lease).expanduser())
    return 0 if status == "active" else 1


def _claim_refusal_under_lock(path: Path, args: argparse.Namespace) -> int | None:
    """An exit code refusing the claim, or ``None``: owner live, no active lease (a stale one is resumed)."""
    # Re-check owner liveness under the lock: acquiring _LeaseLock can wait up
    # to ten seconds for a competing holder, during which args.owner_pid may
    # exit. Claiming for a dead owner would stop runners and Colima with no
    # process left to release them. The pre-lock check above is only a fast
    # fail; this one guards the host mutation below.
    if not _seam()._pid_alive(args.owner_pid):
        print(
            f"gpu-training-lease: refusing to claim; owner pid {args.owner_pid} "
            "exited while waiting for the lease lock",
            file=sys.stderr,
        )
        return _seam().EXIT_NOT_ACTIVE
    status, data = _seam()._lease_status(path)
    if status == "active":
        print(f"gpu-training-lease: refusing to claim; {_seam()._summary(data)}", file=sys.stderr)
        return _seam().EXIT_CONFLICT
    if status == "expired" and data is not None and not args.dry_run:
        try:
            _resume_host(data, args, dry_run=False, lease_path=path)
        except (OSError, subprocess.CalledProcessError, _seam().LeaseResumeError, _seam().PoolPrefixUnresolvedError) as exc:
            print(
                "gpu-training-lease: stale lease resume failed; keeping lease: "
                f"{_seam()._command_failure_summary(exc)}",
                file=sys.stderr,
            )
            return _seam()._failure_exit_code(exc)
        _remove_lease(path, dry_run=False)
    return None


def _new_lease_record(args: argparse.Namespace) -> dict[str, object]:
    # token_hex, NOT token_urlsafe: the url-safe alphabet includes "-",
    # so ~1.5% of minted tokens began with one -- and this tool's own
    # documented form, ``release --token <value>``, is exactly what
    # argparse then rejects with "expected one argument", naming the
    # OPTION and never the token. Callers that happened to write
    # ``--token=<value>`` were immune, so the failure looked like a
    # flake that came and went. Hex has the same 144 bits and cannot
    # start with a dash, which matches what pr-writer-lease already
    # does with ``uuid4().hex``.
    token = secrets.token_hex(18)
    claimed_at = _seam()._now()
    return {
        "version": _seam().LEASE_VERSION,
        "host": socket.gethostname(),
        "owner": args.owner,
        "owner_pid": args.owner_pid,
        "reason": args.reason,
        "token": token,
        "claimed_at": claimed_at,
        "heartbeat_at": claimed_at,
        "ttl_seconds": args.ttl_seconds,
        "yield_in_progress": bool(args.yield_host),
        "yield_pid": os.getpid() if args.yield_host else None,
        "yield_actions": [],
    }


def _dry_run_claim(path: Path, lease: dict[str, object], args: argparse.Namespace) -> int:
    print(f"[dry-run] claim {path}: {_seam()._summary(lease)}")
    if args.yield_host:
        # ``_yield_host`` resolves+validates the runner-maintain helper,
        # which raises ``FileNotFoundError`` (an ``OSError``) when the bin
        # is missing/not executable. Mirror the real-claim host-yield
        # handler so a dry-run with a bad ``--runner-maintain-bin`` exits
        # with the controlled ``EXIT_COMMAND_FAILED`` instead of an
        # uncaught traceback (hstack#1381 review MEDIUM).
        try:
            _seam()._yield_host(args, dry_run=True)
        except (OSError, subprocess.CalledProcessError, _seam().LeaseResumeError, _seam().PoolPrefixUnresolvedError) as exc:
            print(
                "gpu-training-lease: host-yield dry-run failed: "
                f"{_seam()._command_failure_summary(exc)}",
                file=sys.stderr,
            )
            return _seam()._failure_exit_code(exc)
    return 0


def _write_lease_and_yield_host(path: Path, lease: dict[str, object], args: argparse.Namespace) -> int | None:
    """Persist the lease, then yield the host journalling each action; a failed yield is rolled back."""
    _seam()._write_json(path, lease)
    try:
        if args.yield_host:
            def _record_yield_action(action: dict[str, object]) -> None:
                _seam()._journal_yield_action(path, lease, action)

            lease["yield_actions"] = []
            lease["yield_actions"] = _seam()._yield_host(
                args,
                dry_run=False,
                on_action=_record_yield_action,
            )
            lease["yield_in_progress"] = False
            lease.pop("yield_pid", None)
            lease["heartbeat_at"] = _seam()._now()
            _seam()._write_json(path, lease)
    except (OSError, subprocess.CalledProcessError, _seam().LeaseResumeError, _seam().PoolPrefixUnresolvedError) as exc:
        return _roll_back_failed_yield(path, lease, args, exc)
    return None


def _roll_back_failed_yield(path: Path, lease: dict[str, object], args: argparse.Namespace, exc: BaseException) -> int:
    print(f"gpu-training-lease: host-yield command failed: {_seam()._command_failure_summary(exc)}", file=sys.stderr)
    try:
        _resume_host(lease, args, dry_run=False, lease_path=path)
    except (OSError, subprocess.CalledProcessError, _seam().LeaseResumeError, _seam().PoolPrefixUnresolvedError) as resume_exc:
        print(
            "gpu-training-lease: rollback resume failed; keeping lease for retry: "
            f"{_seam()._command_failure_summary(resume_exc)}",
            file=sys.stderr,
        )
        return _seam()._failure_exit_code(resume_exc)
    _remove_lease(path, dry_run=False)
        # The lease is gone and the host is resumed; report WHICH failure
        # stopped the claim rather than flattening every cause to one code.
    return _seam()._failure_exit_code(exc)


def _print_claimed_lease(output_format: str, path: Path, lease: dict[str, object]) -> None:
    token = str(lease["token"])
    if output_format == "json":
        print(json.dumps({"lease": str(path), "token": token, "active": True}, sort_keys=True))
    elif output_format == "shell":
        print(f"export HSTACK_GPU_TRAINING_LEASE={shlex.quote(str(path))}")
        print(f"export HSTACK_GPU_TRAINING_LEASE_TOKEN={shlex.quote(token)}")
    else:
        print(f"gpu-training-lease: claimed {path}: {_seam()._summary(lease)}")
        print(f"token: {token}")


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_claim_refusal_under_lock', '_cmd_is_active', '_cmd_status', '_dry_run_claim', '_new_lease_record',
    '_prepare_colima_action', '_prepare_relative_colima_action', '_prepare_runner_resumes', '_print_claimed_lease',
    '_remove_lease', '_restart_recorded_colima', '_resume_host', '_roll_back_failed_yield',
    '_write_lease_and_yield_host',
)
