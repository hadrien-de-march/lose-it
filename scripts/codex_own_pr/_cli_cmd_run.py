"""Split out of cli to keep both under the size cap (#1489); cli re-exports these names."""

from __future__ import annotations

import argparse
import importlib
import os
import signal
import subprocess
import sys
from types import ModuleType
from typing import NoReturn

from codex_own_pr._cli_args import (
    normalize_pr_ref,
)
from codex_own_pr.child import (
    _resolve_executing_runner_path,
)
from codex_own_pr.pr_writer_lease import (
    DEFAULT_TTL_SECONDS,
    LeaseConflict,
    LeaseNotOwned,
    LeaseNotShared,
)


def _seam() -> ModuleType:
    """``codex_own_pr.cli``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.cli")


def _writer_lease_heartbeat_interval(ttl_seconds: int) -> int:
    raw_interval = os.environ.get("HSTACK_PR_WRITER_LEASE_HEARTBEAT_SECONDS", "60").strip()
    try:
        requested_interval = int(raw_interval)
    except ValueError as exc:
        raise ValueError(
            "HSTACK_PR_WRITER_LEASE_HEARTBEAT_SECONDS must be a positive integer; "
            f"got {raw_interval!r}"
        ) from exc
    if requested_interval <= 0:
        raise ValueError(
            "HSTACK_PR_WRITER_LEASE_HEARTBEAT_SECONDS must be a positive integer; "
            f"got {requested_interval}"
        )
    return max(1, min(requested_interval, max(1, ttl_seconds // 3)))


def _exit_holding_writer_lease(rc: int) -> None:
    # Skip the held_lease __exit__ unwind so release_lease does NOT run while
    # the legacy writer may still be alive; the lease metadata stays put and
    # naturally TTL-expires, covering the same orphan-writer window. Tests
    # monkeypatch this hook to avoid killing the test runner.
    os._exit(rc)


def _writer_lease_ttl_seconds_from_metadata(metadata: dict[str, object]) -> int:
    try:
        ttl_seconds = int(metadata.get("ttl_seconds") or DEFAULT_TTL_SECONDS)
    except (TypeError, ValueError):
        ttl_seconds = DEFAULT_TTL_SECONDS
    return max(1, ttl_seconds)


def _signal_writer_process_group(proc: subprocess.Popen[object], sig: int) -> bool:
    try:
        os.killpg(proc.pid, sig)
        return True
    except ProcessLookupError:
        return True
    except OSError as exc:
        print(
            f"Failed to signal PR writer process group pgid={proc.pid} "
            f"with signal {sig}: {exc}",
            file=sys.stderr,
        )
    try:
        proc.send_signal(sig)
        return True
    except ProcessLookupError:
        return True
    except OSError as exc:
        print(
            f"Failed to signal PR writer process pid={proc.pid} "
            f"with signal {sig}: {exc}",
            file=sys.stderr,
        )
        return False


def _terminate_writer_process_group(proc: subprocess.Popen[object]) -> bool:
    terminated = _signal_writer_process_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=10)
        return terminated
    except subprocess.TimeoutExpired:
        terminated = _signal_writer_process_group(proc, signal.SIGKILL) and terminated
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            print(
                f"Timed out waiting for PR writer process group pgid={proc.pid} "
                "after SIGKILL; the legacy writer may still be running.",
                file=sys.stderr,
            )
            return False
    return terminated


def _run_with_writer_lease_heartbeat(
    cmd: list[str],
    *,
    env: dict[str, str],
    repo_root: str,
    pr_number: int,
    token: str,
    ttl_seconds: int,
) -> int:
    """Run the legacy shell workflow while refreshing the held PR writer lease."""
    # Validate the heartbeat-interval env BEFORE Popen so a bad config aborts
    # cleanly without leaking a subprocess.
    interval = _writer_lease_heartbeat_interval(ttl_seconds)
    proc = subprocess.Popen(cmd, env=env, start_new_session=True)
    previous_sigterm_handler = signal.getsignal(signal.SIGTERM)

    def _handle_sigterm(signum: int, _frame: object) -> None:
        _terminate_writer_process_group(proc)
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        return _wait_with_lease_heartbeats(proc, interval, repo_root=repo_root, pr_number=pr_number, token=token)
    except KeyboardInterrupt:
        _terminate_writer_process_group(proc)
        raise
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm_handler)


def _wait_with_lease_heartbeats(
    proc: subprocess.Popen[bytes], interval: float, *, repo_root: str, pr_number: int, token: str
) -> int:
    """The writer's exit code, heartbeating the lease every ``interval``; a failed heartbeat stops it (75)."""
    while True:
        try:
            return proc.wait(timeout=interval)
        except subprocess.TimeoutExpired:
            try:
                _seam().heartbeat_lease(repo_root=repo_root, pr_number=pr_number, token=token)
            except (LeaseNotOwned, OSError, TimeoutError) as exc:
                return _stop_writer_after_failed_heartbeat(proc, pr_number, exc)


def _stop_writer_after_failed_heartbeat(proc: subprocess.Popen[bytes], pr_number: int, exc: BaseException) -> int:
    """Stop the writer the lease no longer covers: 75, or exit holding the lease when the stop is unconfirmed."""
    print(
        f"PR writer lease heartbeat failed for PR #{pr_number}: {exc}",
        file=sys.stderr,
    )
    if not _terminate_writer_process_group(proc):
        print(
            "PR writer lease cleanup could not confirm the legacy "
            "writer was signaled; the writer lease will be left to "
            "TTL-expire rather than released, to prevent a second "
            "writer from acquiring the same PR while the orphan "
            "may still be running.",
            file=sys.stderr,
        )
        _seam()._exit_holding_writer_lease(75)
    return 75


def _refuse_if_engine_unsupported(
    worktree_root: str, engine: str, *, context: str
) -> None:
    """Refuse the run if a non-codex engine is requested but the bash
    runner that will actually execute does not carry the engine-
    dispatch marker (``# hstack-engine-dispatch-marker:v1``).
    Mirrors the post-claim probe injected by
    ``_child_salvage._build_shell_command``; this is the manual
    ``run``/``batch`` path where the user is already inside the
    worktree they want to operate on. (#451, hstack#454.)"""
    engine = (engine or "").strip()
    if not engine or engine == "codex":
        return
    if _seam()._runner_supports_engine_env(worktree_root):
        return
    runner_path = _resolve_executing_runner_path(worktree_root)
    print(
        f"ERROR: {context}: the runner that would execute in worktree "
        f"{worktree_root!r} does not carry the engine-dispatch marker "
        f"``# hstack-engine-dispatch-marker:v1`` (resolved runner: "
        f"{runner_path or '<none found>'!r}). --engine={engine!r} "
        f"would be silently ignored and the run would execute through "
        f"codex regardless. Either sync the worktree to a current "
        f"hstack release whose canonical "
        f"``scripts/legacy/codex-own-pr.sh.bak`` ships the marker "
        f"(hstack#454; the marker version is bumped in lock-step with "
        f"the engine-dispatch contract), or rerun with --engine codex.",
        file=sys.stderr,
    )
    sys.exit(1)


def _cmd_run(args: argparse.Namespace) -> None:
    """Single synchronous PR run via the preserved legacy shell workflow."""
    repo_root = _seam()._detect_repo_root()
    _seam()._exit_if_already_inside_own_pr(repo_root)
    pr_number, raw_extra = _parse_run_target(args)
    # Resolve the engine the run will execute under: an explicit
    # ``--engine`` clobbers the inherited env; otherwise the daemon's
    # ``OWN_PR_DAEMON_ENGINE`` is preserved (see argparse default
    # below). Refuse loudly here when the resolved engine is non-codex
    # but the per-worktree runner cannot honor it.
    inherited_engine = os.environ.get("OWN_PR_DAEMON_ENGINE", "")
    explicit_engine = (getattr(args, "engine", "") or "").strip()
    resolved_engine = explicit_engine or inherited_engine
    _refuse_if_engine_unsupported(
        repo_root, resolved_engine, context=f"run PR #{pr_number}"
    )
    script_path = _seam()._compat_script_path(repo_root, "codex-own-pr.sh", "run")

    cmd = ["bash", script_path, str(pr_number)]
    if raw_extra:
        cmd.append(" ".join(raw_extra))

    env = _run_child_env(args)
    inherited_token = env.get("HSTACK_PR_WRITER_LEASE_TOKEN", "").strip()
    if inherited_token:
        _run_under_inherited_lease(cmd, env, repo_root, pr_number, inherited_token)
    _run_under_fresh_lease(cmd, env, repo_root, pr_number, resolved_engine)


def _parse_run_target(args: argparse.Namespace) -> tuple[int, list[str]]:
    """``(PR number, extra prompt tokens)``; exit 1 without a PR ref, 2 on an unrecognized one."""
    positional = list(args.positional)
    if not positional:
        print("Error: run requires a PR ref", file=sys.stderr)
        sys.exit(1)
    try:
        pr_number = normalize_pr_ref(positional[0])
    except ValueError:
        print(f"Error: unrecognized PR reference: {positional[0]}", file=sys.stderr)
        sys.exit(2)
    raw_extra = list(getattr(args, "extra_tokens", [])) or positional[1:]
    return pr_number, raw_extra


def _run_child_env(args: argparse.Namespace) -> dict[str, str]:
    env = os.environ.copy()
    model = (getattr(args, "model", "") or "").strip()
    if model:
        env["CODEX_OWN_PR_MODEL"] = model
    # Override the inherited ``OWN_PR_DAEMON_ENGINE`` ONLY when the
    # caller passed ``--engine`` explicitly. ``run`` and ``batch``
    # default ``--engine`` to "" so the daemon's child invocation
    # (which shims through ``scripts/codex-own-pr.sh`` →
    # ``python3 -m codex_own_pr run`` without forwarding the flag)
    # preserves the daemon's ``OWN_PR_DAEMON_ENGINE=claude`` env
    # set by ``launch_child`` from ``DaemonConfig.engine``. An
    # explicit ``run --engine codex`` still clobbers an inherited
    # ``=claude`` from the operator's shell. (#450)
    engine = (getattr(args, "engine", "") or "").strip()
    if engine:
        env["OWN_PR_DAEMON_ENGINE"] = engine
    return env


def _run_under_inherited_lease(
    cmd: list[str], env: dict[str, str], repo_root: str, pr_number: int, inherited_token: str
) -> NoReturn:
    """Run under the caller's PR writer lease; exit 75 when it is for another PR or no longer valid."""
    inherited_pr = env.get("HSTACK_PR_WRITER_LEASE_PR", "").strip()
    if inherited_pr != str(pr_number):
        print(
            "Inherited PR writer lease is for "
            f"PR #{inherited_pr or '<unset>'}, not requested PR #{pr_number}.",
            file=sys.stderr,
        )
        sys.exit(75)
    try:
        lease_metadata = _seam().validate_lease(
            repo_root=repo_root,
            pr_number=pr_number,
            token=inherited_token,
        )
    except (LeaseNotOwned, OSError, TimeoutError) as exc:
        print(
            f"Inherited PR writer lease for PR #{pr_number} is invalid: {exc}",
            file=sys.stderr,
        )
        sys.exit(75)
    ttl_seconds = _writer_lease_ttl_seconds_from_metadata(lease_metadata)
    _exit_with_heartbeat_run(cmd, env, repo_root, pr_number, inherited_token, ttl_seconds)


def _exit_with_heartbeat_run(
    cmd: list[str], env: dict[str, str], repo_root: str, pr_number: int, token: str, ttl_seconds: int
) -> NoReturn:
    try:
        sys.exit(
            _seam()._run_with_writer_lease_heartbeat(
                cmd,
                env=env,
                repo_root=repo_root,
                pr_number=pr_number,
                token=token,
                ttl_seconds=ttl_seconds,
            )
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)


def _run_under_fresh_lease(
    cmd: list[str], env: dict[str, str], repo_root: str, pr_number: int, resolved_engine: str
) -> NoReturn:
    """Acquire this PR's writer lease, export it to the child, and run; exit 75 on an active writer."""
    try:
        ttl_seconds = int(
            os.environ.get(
                "HSTACK_PR_WRITER_LEASE_TTL_SECONDS",
                str(DEFAULT_TTL_SECONDS),
            )
        )
        with _seam().held_lease(
            repo_root=repo_root,
            pr_number=pr_number,
            owner=os.environ.get("OWN_PR_DAEMON_AGENT", "") or "codex",
            engine=resolved_engine or "codex",
            holder_kind="codex-own-pr-run",
            ttl_seconds=ttl_seconds,
            command="codex_own_pr run",
        ) as lease:
            env["HSTACK_PR_WRITER_LEASE_TOKEN"] = lease.token
            env["HSTACK_PR_WRITER_LEASE_PR"] = str(pr_number)
            env["HSTACK_PR_WRITER_LEASE_REPO"] = repo_root
            _exit_with_heartbeat_run(cmd, env, repo_root, pr_number, lease.token, ttl_seconds)
    except LeaseConflict as exc:
        print(f"PR #{pr_number} already has an active writer: {exc}", file=sys.stderr)
        sys.exit(75)
    except LeaseNotShared as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(75)
