"""Split out of cli to keep both under the size cap (#1489); cli re-exports these names."""

from __future__ import annotations

import argparse
import importlib
import os
import subprocess
import sys
from types import ModuleType

from codex_own_pr._cli_args import (
    _collect_valid_pr_refs,
    _positive_int,
    _read_stdin_refs,
    _split_refs_and_extra,
)
from codex_own_pr._cli_cmd_daemon import (
    _cmd_supervisor_loop,
    _cmd_watch_add,
)
from codex_own_pr._cli_cmd_run import (
    _cmd_run,
    _refuse_if_engine_unsupported,
)
from codex_own_pr.child import (
    ChildRuntimeIntegrityError,
    _resolve_executing_runner_path,
)
from codex_own_pr.daemon import (
    refuse_daemon_start_if_disabled,
)
from codex_own_pr.state import (
    add_excluded_watch_refs,
    delete_pr_state,
    remove_watch_override_refs,
    remove_watch_refs,
)


def _seam() -> ModuleType:
    """``codex_own_pr.cli``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.cli")


def _cmd_daemon_loop(args: argparse.Namespace) -> None:
    """Internal: run the actual daemon loop through cli-module seams."""
    # Operator kill-switch (hstack#1471): refuse a DIRECTLY-invoked ``_daemon-loop``
    # as the VERY FIRST action — BEFORE ``_setup_gh_config_dir_before_first_gh`` and
    # ``_ensure_github_identity`` below. This is the REGISTERED handler for the
    # ``_daemon-loop`` subcommand (``loop_parser.set_defaults(func=_cmd_daemon_loop)``),
    # so it is the real entry point a supervisor's ``python -m codex_own_pr
    # _daemon-loop`` child lands in. The ``PRDaemon`` constructor re-checks the same
    # switch as a backstop, but that runs only AFTER the gh-config/auth work here, so
    # without this preflight a child launched with the switch already engaged would
    # still do gh-config isolation + identity work before refusing. One shared helper
    # (also called by the constructor gate and ``cmd_daemon_start``) keeps them from
    # ever diverging.
    refuse_daemon_start_if_disabled()
    repo_root = _seam()._detect_repo_root()
    _seam()._setup_gh_config_dir_before_first_gh(repo_root)
    _seam()._ensure_github_identity()
    state_dir = args.state_dir or _seam().compute_state_dir(repo_root)
    config = _seam().read_config(state_dir)
    if not config.repo_root:
        config.repo_root = repo_root
    if not config.state_dir:
        config.state_dir = state_dir

    daemon = _seam().PRDaemon(config)
    daemon.run_loop()


def _cmd_watch_remove(args: argparse.Namespace) -> None:
    """Remove PR refs from the watch set."""
    repo_root = _seam()._detect_repo_root()
    state_dir = _seam()._require_running_daemon_state_dir(repo_root)
    refs = _collect_valid_pr_refs(list(args.refs), source="")
    if not refs:
        print("No valid PR refs provided", file=sys.stderr)
        sys.exit(2)
    try:
        for ref in refs:
            _seam().stop_child_runtime_for_pr(
                state_dir,
                ref,
                force_release_lease=_lease_holder_definitely_dead(repo_root, ref),
            )
    except ChildRuntimeIntegrityError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    remove_watch_refs(state_dir, refs)
    add_excluded_watch_refs(state_dir, refs)
    remove_watch_override_refs(state_dir, refs)
    for ref in refs:
        delete_pr_state(state_dir, ref)
    print(f"Removed {refs} from watch set")


def _lease_holder_definitely_dead(repo_root: str, pr_ref: str) -> bool:
    """True ONLY when the PR's writer lease is held by a process confirmed dead on this host."""
    # hstack#1122 follow-up 3: force-release a child's PR-writer lease ONLY when
    # that lease is held by a process that is DEFINITELY DEAD on this host — the
    # authoritative signal that nothing live still owns it. Otherwise keep the
    # safe retain (the lease expires at its TTL). A lease left stranded by a
    # dead holder is the #1122 incident (it blocks every manual push for 6h).
    #
    # This keys on the LEASE HOLDER's own liveness, NOT on supervisor state.
    # The earlier supervisor-state heuristic misfired two ways the reviewer
    # caught (hstack#1136): (a) an unreadable/corrupt supervisor file read as
    # "dead"; (b) a crashed supervisor's STALE state file plus a LIVE standalone
    # daemon made watch-remove force-release the live daemon's child lease. The
    # holder-liveness check sidesteps both — a live holder (supervisor child OR
    # standalone daemon OR manual session) keeps its lease; only a confirmed-dead
    # holder is released. ``_lease_owner_definitely_dead`` is same-host-only, so
    # a foreign-host holder is never force-released (it falls back to TTL).
    from codex_own_pr.pr_writer_lease import (
        _lease_owner_definitely_dead,
        read_lease,
    )

    try:
        metadata = read_lease(repo_root, int(pr_ref))
    except (OSError, ValueError) as exc:
        print(
            f"watch remove: cannot read PR #{pr_ref} writer lease "
            f"({type(exc).__name__}: {exc}); NOT force-releasing (safe "
            "retain until the lease TTL expires).",
            file=sys.stderr,
        )
        return False
    if not metadata:
        # No lease for this PR — nothing to force-release (the normal stop
        # path still cleans the worktree claim).
        return False
    return _lease_owner_definitely_dead(metadata)


def _cmd_batch(args: argparse.Namespace) -> None:
    """Sequential batch via the preserved legacy shell workflow."""
    repo_root = _seam()._detect_repo_root()
    _seam()._exit_if_already_inside_own_pr(repo_root)
    raw_refs, raw_extra = _split_refs_and_extra(
        list(args.positional),
        list(getattr(args, "extra_tokens", [])),
    )
    stdin_refs = _read_stdin_refs()
    inherited_engine = os.environ.get("OWN_PR_DAEMON_ENGINE", "")
    explicit_engine = (getattr(args, "engine", "") or "").strip()
    resolved_engine = explicit_engine or inherited_engine
    _refuse_if_engine_unsupported(
        repo_root, resolved_engine, context="batch run"
    )
    script_path = _seam()._compat_script_path(repo_root, "codex-own-pr-batch.sh", "batch")
    cmd = _batch_command(script_path, raw_refs, stdin_refs, all_open=args.all_open, raw_extra=raw_extra)
    result = subprocess.run(cmd, env=_batch_env(args))
    sys.exit(result.returncode)


def _batch_command(
    script_path: str, raw_refs: list[str], stdin_refs: list[str], *, all_open: bool, raw_extra: list[str]
) -> list[str]:
    """``bash codex-own-pr-batch.sh <argv refs> <stdin refs> [--all-open] [-- extra…]``."""
    cmd = ["bash", script_path]
    for ref in _collect_valid_pr_refs(raw_refs, source=""):
        cmd.append(str(ref))
    for ref in _collect_valid_pr_refs(stdin_refs, source=" from stdin"):
        cmd.append(str(ref))
    if all_open:
        cmd.append("--all-open")
    if raw_extra:
        cmd.append("--")
        cmd.extend(raw_extra)
    return cmd


def _batch_env(args: argparse.Namespace) -> dict[str, str]:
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
    # ``=claude`` from the operator's shell. (#450 rounds 2 + 3.)
    engine = (getattr(args, "engine", "") or "").strip()
    if engine:
        env["OWN_PR_DAEMON_ENGINE"] = engine
    return env


def _cmd_probe_engine(args: argparse.Namespace) -> None:
    """Refuse the spawned-shell run when the per-worktree bash runner
    cannot honor the requested non-codex engine. Invoked from the
    daemon's spawned shell after ``WORKTREE_PATH`` is claimed (see
    ``_child_salvage._build_shell_command``); exits 0 for codex / no
    engine, exits 1 with a loud diagnostic when the probe refuses.
    Single source of truth for the engine refusal across the daemon
    spawn path AND the manual ``run``/``batch`` paths
    (``_refuse_if_engine_unsupported``). (#451 round-4 review MEDIUM.)"""
    worktree = args.worktree
    engine = (args.engine or "").strip()
    if not engine or engine == "codex":
        sys.exit(0)
    if _seam()._runner_supports_engine_env(worktree):
        sys.exit(0)
    runner_path = _resolve_executing_runner_path(worktree)
    print(
        f"ERROR: claimed worktree {worktree!r} runner does not carry "
        f"the engine-dispatch marker ``# hstack-engine-dispatch-marker"
        f":v1`` (resolved runner: {runner_path or '<none found>'!r}). "
        f"--engine={engine!r} would be silently ignored and the run "
        f"would execute through codex regardless. Either sync the "
        f"worktree to a current hstack release whose canonical "
        f"``scripts/legacy/codex-own-pr.sh.bak`` ships the marker "
        f"(hstack#454; the marker version is bumped in lock-step with "
        f"the engine-dispatch contract), or restart the daemon with "
        f"--engine codex.",
        file=sys.stderr,
    )
    sys.exit(1)


def _add_daemon_start_runtime_options(ds_start: argparse.ArgumentParser) -> None:
    ds_start.add_argument(
        "--engine",
        choices=("codex", "claude"),
        default="codex",
        help=(
            "AI runtime for per-PR ownership runs (hstack#450). "
            "``codex`` (default) invokes ``codex exec``; ``claude`` "
            "invokes the legacy ``claude --dangerously-skip-permissions "
            "-p`` path. Operator trigger phrase 'Summon Claude daemon' "
            "should use ``scripts/claude-own-pr-daemon.sh``; ambiguous "
            "'summon daemon' defaults to this Codex executor."
        ),
    )
    ds_start.add_argument("--interval", type=_positive_int, default=30, help="Poll interval in seconds")
    ds_start.add_argument(
        "--max-runs",
        "--max-runs-per-pr",
        dest="max_runs",
        type=_positive_int,
        default=40,
        help="Max runs per PR",
    )


def _add_daemon_start_foreign_pr_option(ds_start: argparse.ArgumentParser) -> None:
    ds_start.add_argument(
        "--allow-idle-on-foreign",
        action="store_true",
        dest="allow_idle_on_foreign",
        help=(
            "hstack#442: opt out of the strict ``--all-open`` foreign-PR "
            "refusal. By default an ``--all-open`` start that would idle "
            "(daemon identity does not match any visible open PR's "
            "branch-owner prefix) refuses to start with an actionable "
            "remediation message naming ``--multi-agent`` as the usual "
            "fix. Pass this flag when you legitimately want the daemon "
            "to start and wait for new PRs to land — e.g. a "
            "fresh-clone CI runner where the next PR will be agent-"
            "prefixed and the daemon should be ready for it."
        ),
    )


def _add_daemon_watch_parsers(daemon_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # -- daemon watch --
    watch_parser = daemon_sub.add_parser("watch", help="Watch set management")
    watch_sub = watch_parser.add_subparsers(dest="watch_command")
    # daemon watch add
    wa_add = watch_sub.add_parser("add", help="Add PRs to watch set")
    wa_add.add_argument("refs", nargs="+", help="PR refs to add")
    wa_add.set_defaults(func=_cmd_watch_add)
    # daemon watch remove
    wa_remove = watch_sub.add_parser("remove", help="Remove PRs from watch set")
    wa_remove.add_argument("refs", nargs="+", help="PR refs to remove")
    wa_remove.set_defaults(func=_cmd_watch_remove)


def _add_run_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # -- run --
    run_parser = sub.add_parser("run", help="Single synchronous PR run")
    run_parser.add_argument(
        "--model",
        default="",
        help="Codex model for the ownership run, e.g. gpt-5.5",
    )
    run_parser.add_argument(
        "--engine",
        choices=("codex", "claude"),
        default="",
        help=(
            "AI runtime for the per-PR run (hstack#450). Empty "
            "default so an inherited ``OWN_PR_DAEMON_ENGINE`` from "
            "the parent ``launch_child`` Popen env is preserved when "
            "the caller does not pass ``--engine`` explicitly. "
            "Without this, the thin ``codex-own-pr.sh`` wrapper "
            "(which shims to ``python3 -m codex_own_pr run``) would "
            "clobber the daemon's claude env back to the parser "
            "default ``codex`` on every child invocation."
        ),
    )
    run_parser.add_argument("positional", nargs="*", help="PR ref [-- extra instructions]")
    run_parser.set_defaults(func=_cmd_run)


def _add_batch_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # -- batch --
    batch_parser = sub.add_parser("batch", help="Sequential batch run")
    batch_parser.add_argument("--all-open", action="store_true", help="All open PRs")
    batch_parser.add_argument(
        "--model",
        default="",
        help="Codex model for ownership runs, e.g. gpt-5.5",
    )
    batch_parser.add_argument(
        "--engine",
        choices=("codex", "claude"),
        default="",
        help=(
            "AI runtime for the per-PR runs (hstack#450). Empty "
            "default preserves an inherited ``OWN_PR_DAEMON_ENGINE`` "
            "from the parent process — see the ``run --engine`` "
            "docstring for the rationale."
        ),
    )
    batch_parser.add_argument("positional", nargs="*", help="PR refs [-- extra instructions]")
    batch_parser.set_defaults(func=_cmd_batch)


def _add_internal_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # -- probe-engine (internal; invoked from the daemon's spawned
    # shell after worktree claim to refuse runs whose per-worktree
    # bash runner cannot honor ``OWN_PR_DAEMON_ENGINE``). --
    probe_parser = sub.add_parser("probe-engine", help=argparse.SUPPRESS)
    probe_parser.add_argument("worktree", help="Claimed worktree path to probe")
    probe_parser.add_argument(
        "engine",
        help="Resolved engine value (codex/claude); empty/codex is a no-op",
    )
    probe_parser.set_defaults(func=_cmd_probe_engine)
    # -- _daemon-loop (internal) --
    loop_parser = sub.add_parser("_daemon-loop", help=argparse.SUPPRESS)
    loop_parser.add_argument("--state-dir", help=argparse.SUPPRESS)
    loop_parser.set_defaults(func=_cmd_daemon_loop)
    # -- _supervisor-loop (internal) --
    supervisor_loop_parser = sub.add_parser(
        "_supervisor-loop", help=argparse.SUPPRESS
    )
    supervisor_loop_parser.add_argument(
        "--bootstrap-file", help=argparse.SUPPRESS
    )
    supervisor_loop_parser.add_argument(
        "--ready-file", help=argparse.SUPPRESS
    )
    supervisor_loop_parser.set_defaults(func=_cmd_supervisor_loop)
