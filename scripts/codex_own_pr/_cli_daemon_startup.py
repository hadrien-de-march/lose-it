"""Extracted startup helpers for daemon lifecycle orchestration.

``cmd_daemon_start`` and ``cmd_daemon_stop`` are looked up through the
``cli`` module namespace for test patches (``monkeypatch.setattr(
cli_module, "_detect_repo_root", …)`` and similar) — keep the
indirection so existing test fixtures keep working unchanged.
"""

from __future__ import annotations

import argparse
import os
import sys
from types import ModuleType
from typing import Any

from codex_own_pr.state import (
    DaemonConfig,
    _agent_scope_identity,
    repo_env_prefix_for_repo,
)


def _apply_ultramerge_flag(args: argparse.Namespace) -> None:
    # Ultramerge mode: persist in process env so the daemon's per-PR
    # worker (which constructs the codex/claude prompt string later)
    # can read the flag without an explicit param threaded through
    # ``DaemonConfig`` + every intermediate function. Children inherit
    # the env var via fork/exec naturally. See
    # ``templates/claude/commands/own-pr.md`` § "Ultramerge Mode" for
    # the policy this enables.
    if getattr(args, "ultramerge", False):
        os.environ["OWN_PR_DAEMON_ULTRAMERGE"] = "1"
    elif os.environ.get("OWN_PR_DAEMON_ULTRAMERGE") == "1":
        # Operator did NOT pass --ultramerge on this start invocation
        # but the env is contaminated (e.g. previous start in the
        # same shell). Explicit ``--ultramerge`` controls the mode;
        # absence of the flag = explicit off.
        os.environ.pop("OWN_PR_DAEMON_ULTRAMERGE", None)


def _start_refs_and_extra(cli: ModuleType, args: argparse.Namespace) -> tuple[list[int], str]:
    """The validated PR refs and extra instructions; exit 2 when neither refs nor --all-open was given."""
    raw_refs, raw_extra = cli._split_refs_and_extra(
        list(args.positional),
        list(getattr(args, "extra_tokens", [])),
    )
    refs = cli._collect_valid_pr_refs(raw_refs, source="")
    extra = " ".join(raw_extra)
    if not args.all_open and not refs:
        print("No PRs provided. Use explicit refs or --all-open.", file=sys.stderr)
        sys.exit(2)
    return refs, extra


def _attached_to_running_daemon(
    cli: ModuleType, args: argparse.Namespace, repo_root: str, state_dir: str, lock_path: str, refs: list[int],
    extra: str,
) -> bool:
    """Attach refs to an already-running daemon (True), refuse (exit 2), or clear a dead lock (False)."""
    existing_state_pid = cli._running_daemon_pid_for_state_dir(state_dir)
    if existing_state_pid is not None:
        print(
            f"Daemon already running with PID {existing_state_pid}",
            file=sys.stderr,
        )
        sys.exit(2)
    lock_metadata = cli.read_repo_lock_metadata(lock_path)
    if lock_metadata is None:
        return False
    running_pid = int(lock_metadata.get("pid", -1))
    target_state_dir = str(lock_metadata.get("state_dir") or state_dir)
    startup_pending = os.path.exists(cli._startup_pending_path(target_state_dir))
    if running_pid > 0 and (
        cli._pid_is_running(running_pid, target_state_dir)
        or (startup_pending and cli._pid_exists(running_pid))
    ):
        _attach_or_refuse(cli, args, repo_root, running_pid, target_state_dir, refs, extra)
        return True
    cli.release_repo_lock(lock_path)
    return False


def _attach_or_refuse(
    cli: ModuleType, args: argparse.Namespace, repo_root: str, running_pid: int, target_state_dir: str,
    refs: list[int], extra: str,
) -> None:
    from codex_own_pr import _cli_daemon_lifecycle as lifecycle

    can_attach_with_defaults = (
        not args.all_open
        and bool(refs)
        and args.interval == 30
        and args.max_runs == 40
        and not extra
    )
    if not can_attach_with_defaults:
        print(f"Daemon already running with PID {running_pid}", file=sys.stderr)
        sys.exit(2)
    _refuse_incompatible_attach(cli.read_config(target_state_dir), args, running_pid)
    if getattr(args, "ultramerge", False):
        lifecycle._attach_refs_with_ultramerge_labels(
            repo_root=repo_root,
            refs=refs,
            running_pid=running_pid,
        )
    cli.add_manual_watch_override_refs(target_state_dir, refs)
    print(
        f"Added watched PRs to running daemon PID {running_pid}  "
        f"state_dir={target_state_dir}  refs="
        + " ".join(str(ref) for ref in refs)
    )


def _refuse_incompatible_attach(running_config: DaemonConfig, args: argparse.Namespace, running_pid: int) -> None:
    requested_engine = (
        getattr(args, "engine", "codex") or "codex"
    ).strip()
    running_engine = (running_config.engine or "codex").strip()
    if running_config.max_concurrent_children != args.max_concurrent:
        print(
            "Daemon already running with PID "
            f"{running_pid}; requested max-concurrent={args.max_concurrent} "
            "does not match running daemon "
            f"max-concurrent={running_config.max_concurrent_children}",
            file=sys.stderr,
        )
        sys.exit(2)
    # Engine compatibility (#450 round-2 review MEDIUM):
    # attaching extra refs to an already-running daemon
    # whose engine differs from the requested one would
    # silently route the requested PRs through the WRONG
    # runtime — a codex daemon would pick up a
    # ``--engine claude`` add and run codex on it. Refuse
    # with a clear message naming both engines so the
    # operator stops the running daemon first or attaches
    # with the matching ``--engine``.
    if running_engine != requested_engine:
        print(
            "Daemon already running with PID "
            f"{running_pid} engine={running_engine!r}; "
            f"requested --engine={requested_engine!r} "
            "does not match. Attaching would route the "
            "added PRs through the running daemon's "
            "engine, not the one you requested. Stop "
            "the running daemon ('daemon stop') and "
            "restart with the desired engine, or repeat "
            "the command with --engine matching the "
            "running daemon.",
            file=sys.stderr,
        )
        sys.exit(2)


def _new_daemon_config(
    cli: ModuleType, args: argparse.Namespace, repo_root: str, state_dir: str, extra: str
) -> DaemonConfig:
    return DaemonConfig(
        repo_root=repo_root,
        state_dir=state_dir,
        interval=args.interval,
        max_runs_per_pr=args.max_runs,
        max_concurrent_children=args.max_concurrent,
        all_open=args.all_open,
        codex_model=(getattr(args, "model", "") or "").strip(),
        extra_instructions=extra,
        owner_login=cli._owner_login(),
        engine=getattr(args, "engine", "codex") or "codex",
        # hstack#634 defect 2: persist the registry-identity triple so
        # Phase 2c peer-enforcement keys on (codex, <repo>, <agent>) —
        # distinct per supervised child — instead of collapsing every
        # codex daemon to (codex, "", "") and yielding all-but-one.
        repo_env_prefix=repo_env_prefix_for_repo(repo_root),
        agent=_agent_scope_identity(),
        **_gc_config_from_env(),
    )


def _gc_config_from_env() -> dict[str, Any]:
    """The daemon's GC / disk / port / docker / worktree knobs, from their HSTACK_DAEMON_* env overrides."""
    from codex_own_pr import _cli_daemon_lifecycle as lifecycle

    return {
        "gc_every_n_cycles": lifecycle._env_int("HSTACK_DAEMON_GC_EVERY_N_CYCLES", 60),
        "gc_incident_ttl_days": lifecycle._env_int("HSTACK_DAEMON_INCIDENT_TTL_DAYS", 10),
        "gc_incident_max_gb": lifecycle._env_float("HSTACK_DAEMON_INCIDENT_MAX_GB", 50.0),
        "gc_disk_refuse_pct": lifecycle._env_int("HSTACK_DAEMON_DISK_REFUSE_PCT", 95),
        "gc_disk_warn_pct": lifecycle._env_int("HSTACK_DAEMON_DISK_WARN_PCT", 90),
        "gc_port_refuse_pct": lifecycle._env_int("HSTACK_DAEMON_PORT_REFUSE_PCT", 90),
        "gc_port_warn_pct": lifecycle._env_int("HSTACK_DAEMON_PORT_WARN_PCT", 80),
        "gc_lock_min_age_hours": lifecycle._env_int("HSTACK_DAEMON_LOCK_MIN_AGE_HOURS", 1),
        "gc_docker_enabled": lifecycle._env_bool("HSTACK_DAEMON_DOCKER_GC", True),
        "gc_stale_docker_days": lifecycle._env_int("HSTACK_DAEMON_STALE_DOCKER_DAYS", 5),
        "gc_stale_docker_minutes": lifecycle._env_int("HSTACK_DAEMON_STALE_DOCKER_MINUTES", 60),
        "gc_docker_image_until_hours": lifecycle._env_int("HSTACK_DAEMON_DOCKER_IMAGE_UNTIL_HOURS", 120),
        "gc_docker_allow_prefixes": lifecycle._env_list("HSTACK_DAEMON_DOCKER_ALLOW_PREFIXES"),
        "gc_worktree_mode": lifecycle._env_worktree_gc_mode("HSTACK_DAEMON_WORKTREE_GC"),
    }


def _refuse_start_that_would_idle(
    cli: ModuleType, args: argparse.Namespace, repo_root: str, owner_scoped: bool
) -> None:
    # hstack#391 + hstack#442: --all-open daemons can silently idle
    # when the resolved daemon identity does not match any open PR's
    # branch prefix. Probe once at start time and either:
    #   * REFUSE the start with a loud actionable diagnostic naming
    #     the foreign branches AND ``--multi-agent`` as the canonical
    #     remediation (default — closes #442 part 1).
    #   * WARN-and-continue when the operator passes
    #     ``--allow-idle-on-foreign`` (legitimate fresh-clone CI
    #     setups where the daemon should wait for the next agent-
    #     prefixed PR to land).
    # The refusal converts the silent-idle regression into an
    # operator-visible failure at start time so the obvious next
    # action ("restart with --multi-agent") is one CTRL-R away.
    #
    # hstack#1051: this idle refusal is an OWNER-SCOPED concern — it fires
    # only when the daemon would idle because its agent identity matches no
    # open PR. A UNIVERSAL `--all-open` daemon (the new default) owns EVERY
    # open PR regardless of identity, so it never "idles on foreign" and the
    # probe must be skipped (otherwise it would wrongly refuse to start the
    # very daemon meant to cover the foreign PRs). Gate on `owner_scoped`.
    from codex_own_pr import _cli_daemon_lifecycle as lifecycle

    if not (
        args.all_open
        and owner_scoped
        and os.environ.get("OWN_PR_DAEMON_SUPERVISED") != "1"
    ):
        return
    try:
        mismatch = lifecycle._warn_if_all_open_daemon_identity_mismatches_open_prs(repo_root)
    except Exception as exc:  # noqa: BLE001 — startup probe is best-effort
        print(
            f"hstack#391 startup probe failed (best-effort): {exc}. "
            f"Caller will fail-closed unless "
            f"``--allow-idle-on-foreign`` was passed.",
            file=sys.stderr,
        )
        mismatch = None
    allow_idle = bool(getattr(args, "allow_idle_on_foreign", False))
    # mismatch=True  -> confirmed foreign-only open set, refuse.
    # mismatch=None  -> probe could not verify identity coverage;
    #                    fail closed (hstack#442 MEDIUM follow-up)
    #                    so a probe outage cannot silently re-enter
    #                    the silent-idle mode this PR is closing.
    # mismatch=False -> at least one PR matches (or no open PRs);
    #                    proceed normally.
    if allow_idle or mismatch is False:
        return
    if mismatch is True:
        _print_foreign_only_refusal()
    else:
        _print_unverified_identity_refusal()
        # _maybe_reexec_in_dedicated_worktree may have auto-claimed
        # a slot upstream; release it before exiting so a refused
        # start does not leak the slot (review HIGH on PR #465).
    cli._release_autoclaimed_worktree(repo_root)
    sys.exit(2)


def _print_foreign_only_refusal() -> None:
    print(
        "\nhstack#442: refusing to start — every visible open "
        "PR's branch-owner prefix is foreign to this daemon's "
        "identity, so the daemon would idle silently. Pick one:\n"
        "  * Restart with ``--multi-agent`` to spawn one "
        "single-agent child per branch-owner identity "
        "(canonical remediation; preserves the cross-agent "
        "boundary inside each child).\n"
        "  * Restart from a worktree whose ``daemon`` agent "
        "slug matches the branches you intend to own (see "
        "the ``daemon`` mapping in ``.hstack.yaml`` agents).\n"
        "  * Pass explicit PR refs instead of ``--all-open``.\n"
        "  * Pass ``--allow-idle-on-foreign`` to opt out of "
        "this refusal — appropriate for fresh-clone CI "
        "runners waiting for the next agent-prefixed PR to "
        "land.",
        file=sys.stderr,
    )


def _print_unverified_identity_refusal() -> None:
    print(
        "\nhstack#442: refusing to start — the upfront "
        "identity-coverage probe could not verify whether any "
        "open PR matches this daemon's identity (probe "
        "diagnostic above names the cause: unresolvable daemon "
        "identity per hstack#480, missing gh CLI, timeout, "
        "auth/access/rate-limit failure, or unparseable JSON). "
        "Failing closed so a transient probe outage cannot "
        "silently re-enable the foreign-only silent-idle mode "
        "hstack#442 closes. Pick one:\n"
        "  * Fix the probe failure (e.g. populate the "
        "``daemon`` agent in ``.hstack.yaml`` for hstack#480, "
        "``gh auth status``, install ``gh``, retry once GitHub "
        "is reachable) and restart the daemon.\n"
        "  * Pass ``--allow-idle-on-foreign`` to opt out of "
        "this refusal when the probe outage is expected (e.g. "
        "fresh-clone CI runner without ``gh`` configured).",
        file=sys.stderr,
    )

