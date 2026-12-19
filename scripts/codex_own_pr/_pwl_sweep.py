"""Split out of pr_writer_lease to keep both under the size cap (#1489); pr_writer_lease re-exports
these names.
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from codex_own_pr._gh_account import GhAccountPinError
from codex_own_pr._pwl_acquire import (
    acquire_lease,
    run_heartbeat_loop,
)
from codex_own_pr._pwl_config import (
    _INIT_PID,
    DEFAULT_TTL_SECONDS,
    PRUNE_EMPTY_DIGEST_DIR_GRACE_SECONDS,
    TTL_SECONDS_ENV,
    PRResolutionError,
    _base_dir,
    _metadata_path,
    _read_lease_json,
    logger,
)
from codex_own_pr._pwl_release import (
    _print_shell_exports,
)
from codex_own_pr._pwl_run import (
    _gh_open_pr_for_branch,
    run_under_lease,
)
from codex_own_pr._pwl_store import (
    _pid_alive,
    public_metadata,
)


def _seam() -> ModuleType:
    """``codex_own_pr.pr_writer_lease``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.pr_writer_lease")


def _resolve_pr_for_branch(repo_root: str, branch: str) -> int | None:
    # Freeze GH_TOKEN first: ~/.config/gh/hosts.yml is shared by every project
    # on the host, so an un-pinned `gh pr list` runs as whichever account a
    # peer's `gh auth switch` last made active and answers "Could not resolve
    # to a Repository" for this private repo — which reads as "no open PR" and
    # would let a push through the lease gate unnoticed. See
    # :mod:`codex_own_pr._gh_account`.
    try:
        _seam().pin_gh_token("resolve the open PR for a branch", repo_root=repo_root)
    except GhAccountPinError as exc:
        raise PRResolutionError(
            f"could not pin a gh identity to resolve branch {branch!r} in "
            f"{repo_root}: {exc}"
        ) from exc
    result = _gh_open_pr_for_branch(repo_root, branch)
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "").strip()
        if "no pull requests found" in message.lower():
            return None
        raise PRResolutionError(
            "gh failed while resolving open PR for "
            f"branch {branch!r} in {repo_root}: {message or f'exit {result.returncode}'}"
        )
    raw = result.stdout.strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise PRResolutionError(
            f"gh returned non-numeric PR number for branch {branch!r} in {repo_root}: {raw!r}"
        ) from exc


#: Upper bound on forked-subshell hops ``cli_default_owner_pid`` climbs. A
#: substitution adds one, a pipeline inside it one more; the cap only stops a
#: pathological chain from looping.
_MAX_SUBSHELL_HOPS = 8


def _process_parent_and_argv(pid: int) -> tuple[int, str]:
    """Return ``(ppid, full command line)`` of ``pid``, failing loudly."""
    result = subprocess.run(
        ["ps", "-ww", "-o", "ppid=", "-o", "command=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    fields = result.stdout.strip().split(None, 1)
    if result.returncode != 0 or not fields or not fields[0].isdigit():
        raise ValueError(
            f"acquire: cannot read the parent and command line of pid {pid} via ps "
            f"(rc={result.returncode}, stderr={result.stderr.strip()!r}), so the shell "
            'that will do the write cannot be identified; pass --owner-pid "$$".'
        )
    return int(fields[0]), fields[1] if len(fields) > 1 else ""


def cli_default_owner_pid() -> int:
    """Owner pid ``acquire`` records when ``--owner-pid`` is omitted (hstack#1820).

    The ``acquire`` CLI process exits the instant it prints the lease, so its
    own pid is dead before the write it authorises even starts: recording it
    made every lease from the documented ``eval "$(... acquire <pr>)"`` recipe
    dead on arrival, and ``guard-push`` refused the push. The owner must be the
    shell that evaluates the exports and runs the write.

    That shell is not always the direct parent. Measured on macOS: zsh, bash 5,
    and bash 3.2 / ``/bin/sh`` running a script file exec the substitution, so
    the parent is ``$$``; but ``/bin/bash`` 3.2 and ``/bin/sh`` under ``-c``
    FORK a subshell for it (and any shell forks one for a pipeline inside it),
    and that subshell exits right after. A forked, non-exec'd subshell carries
    its parent's exact command line, so climb while the candidate's argv
    equals its parent's.
    """
    owner = os.getppid()
    if owner == _INIT_PID:
        raise ValueError(
            "acquire: no --owner-pid was given and this process's parent is "
            f"{_INIT_PID} (init/launchd), i.e. the shell that started it has "
            "already exited; a lease recording that owner could never be valid. "
            'Run acquire from the shell that will do the write, or pass --owner-pid "$$".'
        )
    for _ in range(_MAX_SUBSHELL_HOPS):
        parent, argv = _seam()._process_parent_and_argv(owner)
        if parent <= _INIT_PID or argv != _seam()._process_parent_and_argv(parent)[1]:
            break
        owner = parent
    return owner


def _move_aside_leases_where(
    predicate: Callable[[dict[str, Any]], bool],
    *,
    suffix: str,
    base_dir: str | None,
) -> int:
    """Scan every locally-rooted lease dir and move aside those matching
    ``predicate`` (renamed to ``pr-N.lock.<suffix>.<ts>.<pid>`` so the
    ``pr-N.lock`` name is freed for the next acquirer). Returns the count.
    Shared by ``sweep_broken_pid_leases`` (dead-owner) and
    ``release_leases_held_by_pid`` (specific-owner) so both walk the store
    identically (hstack#1122).
    """
    root = base_dir if base_dir is not None else _base_dir()
    try:
        digest_dirs = os.listdir(root)
    except FileNotFoundError:
        return 0
    return sum(
        _move_aside_in_digest_dir(os.path.join(root, digest_name), predicate, suffix)
        for digest_name in digest_dirs
    )


def _move_aside_in_digest_dir(digest_path: str, predicate: Callable[[dict[str, Any]], bool], suffix: str) -> int:
    try:
        lock_entries = os.listdir(digest_path)
    except (FileNotFoundError, NotADirectoryError):
        return 0
    moved = 0
    for entry in lock_entries:
        if not entry.startswith("pr-") or not entry.endswith(".lock"):
            continue
        lock_dir = os.path.join(digest_path, entry)
        if not os.path.isdir(lock_dir):
            continue
        metadata = _read_lease_json(_metadata_path(lock_dir))
        if metadata is None:
            continue
        if not predicate(metadata):
            continue
        target_dir = f"{lock_dir}.{suffix}.{int(_seam()._now())}.{os.getpid()}"
        try:
            os.replace(lock_dir, target_dir)
        except FileNotFoundError:
            continue
        moved += 1
    return moved


def prune_empty_digest_dirs(
    base_dir: str | None = None,
    *,
    grace_seconds: float = PRUNE_EMPTY_DIGEST_DIR_GRACE_SECONDS,
) -> int:
    """Remove EMPTY digest dirs older than ``grace_seconds`` from the store.

    The litter (hstack#1168): ``release_lease`` historically removed only the
    ``pr-N.lock`` dir, and ``repo_digests`` digests the git common dir when a
    repo has no ``origin`` remote — unique per pytest ``tmp_path`` repo — so
    the operator's real store accumulated 10k+ empty digest dirs (~500/day),
    every one of them stat-probed by EVERY lease operation through
    ``_metadata_lease_paths_for_origin``.

    Fresh dirs are kept (see ``PRUNE_EMPTY_DIGEST_DIR_GRACE_SECONDS``).
    Non-empty dirs are kept because ``os.rmdir`` refuses them — that refusal,
    not an upfront listing, IS the emptiness check, so there is no
    listdir-then-rmdir race window. The base dir itself is never a candidate
    (only its children are visited). Returns the pruned count.
    """
    root = base_dir if base_dir is not None else _base_dir()
    try:
        entries = os.listdir(root)
    except FileNotFoundError:
        return 0
    now = _seam()._now()
    pruned = 0
    for name in entries:
        path = os.path.join(root, name)
        try:
            mtime = os.lstat(path).st_mtime
        except OSError:
            continue
        if now - mtime < grace_seconds:
            continue
        try:
            os.rmdir(path)
        except OSError:
            # Non-empty, not a dir, or already gone — all are "keep".
            continue
        pruned += 1
    return pruned


def sweep_broken_pid_leases(
    base_dir: str | None = None,
    *,
    skip_pr_numbers: set[int] | None = None,
) -> int:
    """Move locally-rooted lease dirs whose recorded PID is dead aside.

    Closes the migration gap left by the previous ``acquire_lease`` shape
    that recorded the short-lived python3 acquire subprocess PID instead
    of the long-lived caller's. Those leases look "dead-owner" the moment
    their writer exits; without a one-shot sweep they only clear via the
    6 h TTL — long enough to keep blocking every PR through a full
    workday. Each daemon's startup path invokes this once.

    Cross-host leases are NOT touched: ``_pid_alive`` returns False for
    every PID with a foreign ``host``, but the holder may be alive on
    that other host. TTL remains the only safe signal across hosts.

    ``skip_pr_numbers`` (hstack#1157): PRs whose per-PR WRITER child was
    probed live by the caller. A dead recorded OWNER pid says nothing about
    the separate-session writer — e.g. a lease inherited from a dead prior
    daemon loop whose writer is still pushing and whose re-home failed.
    Sweeping it would free the lease under the live writer (the
    double-writer race), so the caller excludes those PRs here exactly as
    it does for ``release_leases_held_by_pid``.

    hstack#1168: the same once-per-startup hook also prunes aged EMPTY
    digest dirs (``prune_empty_digest_dirs``). That count is logged
    separately and NOT folded into the return value — conflating the two
    would corrupt the broken-PID telemetry the daemon and the self-fix
    detectors read from this function's count.
    """
    current_host = _seam()._hostname()
    skip = skip_pr_numbers or set()

    def _dead_owner_local(metadata: dict[str, Any]) -> bool:
        host = str(metadata.get("host") or "")
        if host != current_host:
            return False
        try:
            if int(metadata.get("pr_number")) in skip:
                return False
        except (TypeError, ValueError):
            pass
        return not _pid_alive(metadata.get("pid"), host)

    moved = _move_aside_leases_where(_dead_owner_local, suffix="stale", base_dir=base_dir)
    pruned = prune_empty_digest_dirs(base_dir)
    if pruned:
        logger.info(
            "lease-sweep: pruned %d empty digest dir(s) older than %ds (hstack#1168)",
            pruned,
            PRUNE_EMPTY_DIGEST_DIR_GRACE_SECONDS,
        )
    return moved


def _resolve_ttl_seconds(explicit: int | None) -> int:
    # Read at dispatch, not as a parser default: a bad env value must not break
    # parser construction, which the acquire-format probe also performs.
    if explicit is not None:
        return explicit
    raw = os.environ.get(TTL_SECONDS_ENV, "")
    if not raw:
        return DEFAULT_TTL_SECONDS
    try:
        return int(raw)
    except ValueError:
        raise ValueError(
            f"{TTL_SECONDS_ENV}={raw!r} is not a whole number of seconds; unset it "
            f"for the default ({DEFAULT_TTL_SECONDS}) or set an integer"
        ) from None


def _print_notice(notice: str) -> None:
    if notice:
        print(notice, file=sys.stderr)


@dataclass(frozen=True)
class _Invocation:
    args: argparse.Namespace
    repo_root: str
    token: str
    run_cmd: list[str]
    parser: argparse.ArgumentParser


def _cmd_run(inv: _Invocation) -> int:
    args = inv.args
    if not inv.run_cmd:
        inv.parser.error(f"run {args.pr}: no command given; usage: run {args.pr} [options] -- <command> [args...]")
    return run_under_lease(
        repo_root=inv.repo_root,
        pr_number=args.pr,
        argv=inv.run_cmd,
        owner=args.owner,
        engine=args.engine,
        holder_kind=args.holder_kind,
        ttl_seconds=_resolve_ttl_seconds(args.ttl_seconds),
    )


def _cmd_acquire(inv: _Invocation) -> int:
    args = inv.args
    lease = acquire_lease(
        repo_root=inv.repo_root,
        pr_number=args.pr,
        owner=args.owner,
        engine=args.engine,
        holder_kind=args.holder_kind,
        ttl_seconds=_resolve_ttl_seconds(args.ttl_seconds),
        owner_pid=args.owner_pid if args.owner_pid is not None else cli_default_owner_pid(),
    )
    if args.format == "json":
        print(json.dumps(lease.metadata, indent=2, sort_keys=True))
    else:
        _print_shell_exports(lease)
    return 0


def _cmd_heartbeat_loop(inv: _Invocation) -> int:
    return run_heartbeat_loop(
        repo_root=inv.repo_root,
        pr_number=inv.args.pr,
        token=inv.token,
        interval_seconds=inv.args.interval_seconds,
        max_seconds=inv.args.max_seconds,
    )


def _cmd_status(inv: _Invocation) -> int:
    metadata = _seam().read_lease(inv.repo_root, inv.args.pr)
    if metadata is None:
        print(f"no active PR writer lease for PR #{inv.args.pr}")
        return 1
    print(json.dumps(public_metadata(metadata), indent=2, sort_keys=True))
    return 0


def _cmd_sweep_broken_pid_leases(inv: _Invocation) -> int:
    # Surface the empty-digest-dir prune count (logged at INFO inside
    # the sweep, hstack#1168) on the CLI path too; only this
    # standalone entry point configures logging — importers are
    # unaffected.
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    swept = sweep_broken_pid_leases()
    if swept:
        print(f"swept {swept} broken-PID lease(s) aside")
    else:
        print("0 broken-PID leases found")
    return 0
