"""Persisted child-runtime files and the cleanup they drive.

Split out of ``codex_own_pr._child_runtime`` (which re-exports every name here,
so existing ``from codex_own_pr._child_runtime import ...`` callers keep
working): the ``children/pr-<N>/active-child.*`` paths, the ``key=value``
state reader, the pid/pgid file parsing, and releasing what a finished child
held -- its claimed worktree slot and its PR writer lease.

The process probes (``_pid_exists`` and the command inspectors) deliberately
stay in ``_child_runtime``: callers patch them there.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterable

from codex_own_pr.state import repo_env_prefix_for_repo


def _runtime_dir(state_dir: str, pr_number: int) -> str:
    return os.path.join(state_dir, "children", f"pr-{pr_number}")


def _runtime_pid_path(runtime_dir: str) -> str:
    return os.path.join(runtime_dir, "active-child.pid")


def _runtime_state_path(runtime_dir: str) -> str:
    return os.path.join(runtime_dir, "active-child.state")


def _runtime_exit_path(runtime_dir: str) -> str:
    return os.path.join(runtime_dir, "exit.code")


def _clear_runtime_files(
    runtime_dir: str,
    *,
    release_claim: bool = False,
    force_release: bool = False,
    release_writer_lease: bool | None = None,
) -> None:
    if release_writer_lease is None:
        release_writer_lease = release_claim
    # Resolved on ``_child_runtime`` at CALL time: that module is where these
    # release seams have always lived and where callers patch them, so a
    # by-name call here would bypass every such patch.
    from codex_own_pr import _child_runtime

    if release_writer_lease:
        _child_runtime._release_pr_writer_lease(runtime_dir)
    if release_claim:
        _child_runtime._release_claimed_worktree(runtime_dir, force=force_release)
    for path in (
        _runtime_pid_path(runtime_dir),
        os.path.join(runtime_dir, "active-child.meta"),
        _runtime_state_path(runtime_dir),
        _runtime_exit_path(runtime_dir),
    ):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def _read_runtime_state_value(runtime_dir: str, key: str) -> str:
    state_path = _runtime_state_path(runtime_dir)
    try:
        with open(state_path) as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line.startswith(f"{key}="):
                    continue
                return line.split("=", 1)[1]
    except FileNotFoundError:
        return ""
    return ""


def _existing_dir_or_fallback(candidate: str) -> str:
    """Resolve an absolute existing directory for subprocess ``cwd``.

    Cleanup helpers may run after the daemon's cwd was purged (worktree
    deleted, parent ``rm -rf``); inheriting that cwd makes every fork
    crash with "getcwd: cannot access parent directories" before the
    helper logic ever runs. Caller passes the most-specific candidate
    it has (e.g. the derived repo root); we walk fallbacks until one
    exists. ``/`` always exists, so the loop terminates. hstack#911.
    """
    for path in (candidate, "/tmp", "/"):
        if path and os.path.isdir(path):
            return path
    return "/"


def _release_claimed_worktree(runtime_dir: str, *, force: bool = False) -> None:
    """Release a claimed worktree via the stored claim script.

    hstack#98: earlier versions silenced stderr to ``DEVNULL`` and did
    not propagate ``<PREFIX>_REPO`` into the subprocess env. That made
    two related failures invisible:

      1. Older claim scripts required ``<PREFIX>_REPO`` in the env and
         refused to run otherwise. The daemon process may not carry
         the var (e.g. started from a plain shell), so the release
         exited immediately and the worker slot stayed claimed. Pool
         filled up with leaked slots after enough of these, leading
         to ``no free slot`` cascades on every subsequent launch.

      2. The silenced stderr hid the actual failure, so the operator
         saw only the downstream pool exhaustion rather than the root
         cause.

    Derive the shared repo root from the claim script path
    (``<repo>/scripts/worktree-claim.sh`` → ``<repo>``) and export it
    under the rendered ``<PREFIX>_REPO`` name before calling release.
    Capture stderr and surface it on non-zero exit so release failures
    stop being silent.
    """
    claim_script = _read_runtime_state_value(runtime_dir, "claim_script")
    worktree_path = _read_runtime_state_value(runtime_dir, "worktree_path")
    claimed_slot = _read_runtime_state_value(runtime_dir, "claimed_slot")
    # hstack#912: ``worktree_root`` is the pool dir the claim wrote
    # into. Persisted by ``_child_salvage`` as ``dirname(WORKTREE_PATH)``;
    # falls back to that same derivation for older runtime-state files
    # written before the field was added.
    worktree_root = _read_runtime_state_value(runtime_dir, "worktree_root")
    if not worktree_root and worktree_path:
        worktree_root = os.path.dirname(worktree_path)
    release_target = claimed_slot or worktree_path
    if not claim_script or not release_target:
        return
    command = ["bash", claim_script, "release", release_target]
    if force:
        command.append("--force")

    release_env, release_repo_root = _claim_release_env(claim_script, worktree_root)

    # Pin subprocess cwd to an existing absolute path. If the parent
    # daemon's cwd was deleted between child launch and cleanup
    # (worktree purge, parent rm -rf), inheriting the parent cwd
    # crashes the fork on startup before the claim script ever runs.
    # release_repo_root is the canonical home of the script; fall back
    # to /tmp/`/` if it could not be derived. hstack#911.
    release_cwd = _existing_dir_or_fallback(release_repo_root)

    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            env=release_env,
            cwd=release_cwd,
        )
    except FileNotFoundError:
        return
    if result.returncode != 0:
        _report_release_failure(result, worktree_path, claim_script, release_target)


def _claim_release_env(claim_script: str, worktree_root: str) -> tuple[dict[str, str], str]:
    """``(env, repo root)`` the claim script's ``release`` must run under."""
    # Derive ``<repo>`` from ``<repo>/scripts/worktree-claim.sh`` — the
    # canonical layout the claim script is rendered under — and export
    # the repo-scoped ``<PREFIX>_REPO`` plus the generic ``HSTACK_REPO``.
    # hstack#912 (review HIGH): use OVERWRITE, not ``setdefault``.
    # ``worktree-claim.sh`` hashes ``REPO`` into the lock-dir prefix,
    # so an inherited ``HSTACK_REPO`` from the parent's drifted env
    # would scan a DIFFERENT lock namespace than the one the claim
    # wrote into, leaving the slot behind despite matching slot/worktree
    # paths. The claim_script's own location is the source of truth for
    # which repo owns the slot — pin both env vars to it.
    #
    # hstack#912 (round-2 review HIGH): use LEXICAL dirname, NOT
    # ``os.path.realpath``. In hstack's own checkout
    # ``scripts/worktree-claim.sh`` is a symlink to
    # ``templates/scripts/worktree-claim.sh``; realpath collapses the
    # symlink and dirname-of-dirname returns ``<repo>/templates``
    # instead of ``<repo>``. The claim ran with ``HSTACK_REPO=<repo>``
    # (the persisted ``shared_repo_root`` in ``_child_salvage``, which
    # also uses lexical paths), so release MUST match — anything else
    # produces a different REPO hash → different lock dir → leaked
    # slot.
    release_env = dict(os.environ)
    release_repo_root = os.path.dirname(os.path.dirname(claim_script))
    if release_repo_root:
        release_env["HSTACK_REPO"] = release_repo_root
        env_var_prefix = repo_env_prefix_for_repo(release_repo_root)
        if env_var_prefix:
            release_env[f"{env_var_prefix}_REPO"] = release_repo_root
    # hstack#912: OVERRIDE (not setdefault) ``HSTACK_WORKTREE_ROOT`` /
    # ``<PREFIX>_WORKTREE_ROOT`` with the value the claim wrote into.
    # Without the override, a daemon whose env was changed mid-run
    # would invoke release against a different pool root than the
    # claim's, and the script reports "No matching slot found".
    if worktree_root:
        release_env["HSTACK_WORKTREE_ROOT"] = worktree_root
        prefix_source = release_repo_root or worktree_root
        env_var_prefix = repo_env_prefix_for_repo(prefix_source)
        if env_var_prefix:
            release_env[f"{env_var_prefix}_WORKTREE_ROOT"] = worktree_root
    return release_env, release_repo_root


def _report_release_failure(
    result: subprocess.CompletedProcess[str], worktree_path: str, claim_script: str, release_target: str
) -> None:
    print(
        f"codex_own_pr: release of claimed worktree {worktree_path!r} via "
        f"{claim_script!r} exited {result.returncode}. Retaining the stored "
        f"runtime state so the slot can be recovered manually — see "
        f"'bash {claim_script} release {release_target} --force'. hstack#98.",
        file=sys.stderr,
    )
    if result.stdout:
        print(
            "codex_own_pr: release stdout (first 40 lines):",
            file=sys.stderr,
        )
        for line in result.stdout.splitlines()[:40]:
            print(f"  {line}", file=sys.stderr)
    if result.stderr:
        print(
            "codex_own_pr: release stderr (first 40 lines):",
            file=sys.stderr,
        )
        for line in result.stderr.splitlines()[:40]:
            print(f"  {line}", file=sys.stderr)


def _writer_lease_record(runtime_dir: str) -> tuple[str, int, str] | None:
    """``(token, pr number, repo root)`` of the writer lease this child recorded; None when absent or malformed."""
    token = _read_runtime_state_value(runtime_dir, "writer_lease_token")
    pr_number = _read_runtime_state_value(runtime_dir, "writer_lease_pr")
    repo_root = _read_runtime_state_value(runtime_dir, "writer_lease_repo_root")
    if not token or not pr_number or not repo_root:
        return None
    try:
        return token, int(pr_number), repo_root
    except ValueError:
        return None


def _release_pr_writer_lease(runtime_dir: str) -> None:
    """Release the PR-level writer lease recorded for this child, if any."""
    record = _writer_lease_record(runtime_dir)
    if record is None:
        return
    token, pr_int, repo_root = record
    try:
        from codex_own_pr.pr_writer_lease import LeaseNotOwned, release_lease

        release_lease(
            repo_root=repo_root,
            pr_number=pr_int,
            token=token,
        )
    except LeaseNotOwned:
        return
    except Exception as exc:  # noqa: BLE001 - cleanup must not hide child outcome
        print(
            "codex_own_pr: failed to release PR writer lease for "
            f"pr={pr_int} repo_root={repo_root!r}: {exc}",
            file=sys.stderr,
        )


def _reassign_pr_writer_lease_to_pid(runtime_dir: str, new_owner_pid: int) -> str:
    """Re-home this child's PR writer lease to ``new_owner_pid`` (hstack#1150).

    Used when a reaped orphan's WRITER is still alive: the lease is owned by the
    dead loop pid and would be stolen immediately (dead same-host owner → not
    live). Re-home it to the live writer pid so the standard staleness machinery
    protects it while the writer runs and reclaims it the moment it exits.

    Returns one of three states so the caller can react correctly:

    * ``"rehomed"`` — the lease was re-homed; the live writer is now protected.
    * ``"gone"``    — there is no lease to protect: none was recorded, or it was
      already released (the writer finished and ran its own release in the TOCTOU
      window between the liveness probe and here). BENIGN — no double-writer
      possible, so the caller must NOT fail loud.
    * ``"failed"``  — a lease is still present but could not be re-homed off the
      dead owner (a rival holds it under a different token, or a transient store
      error). DANGEROUS — stealable under a live writer; the caller must fail loud.
    """
    record = _writer_lease_record(runtime_dir)
    if record is None:
        return "gone"
    token, pr_int, repo_root = record
    try:
        from codex_own_pr.pr_writer_lease import LeaseNotOwned, lease_exists, reassign_lease_owner_pid

        reassign_lease_owner_pid(
            repo_root=repo_root,
            pr_number=pr_int,
            token=token,
            new_owner_pid=new_owner_pid,
        )
        return "rehomed"
    except LeaseNotOwned:
        # The lease is not present-and-ours. Distinguish a benign self-release
        # (no lease left at all → "gone") from a rival holding it under a
        # different token (still present → "failed", genuinely stealable).
        try:
            still_present = lease_exists(repo_root=repo_root, pr_number=pr_int)
        except OSError:
            still_present = True  # cannot prove it is gone → treat as dangerous
        return "failed" if still_present else "gone"
    except Exception as exc:  # noqa: BLE001 - cleanup must not hide child outcome
        print(
            "codex_own_pr: failed to re-home PR writer lease for "
            f"pr={pr_int} repo_root={repo_root!r}: {exc}",
            file=sys.stderr,
        )
        return "failed"


def _parse_runtime_pid_tokens(raw_value: str) -> tuple[int | None, int | None]:
    """Parse ``active-child.pid`` contents from both legacy and new formats."""
    tokens = raw_value.strip().split()
    if not tokens:
        return None, None
    try:
        pid = int(tokens[0])
    except ValueError:
        return None, None
    if len(tokens) >= 2:
        try:
            return pid, int(tokens[1])
        except ValueError:
            return pid, None
    return pid, None


def _read_pid_pgid_files(
    pid_path: str,
    meta_path: str,
    state_path: str,
    *,
    pid_keys: frozenset[str],
    pgid_keys: frozenset[str],
) -> tuple[int | None, int | None]:
    """``(pid, pgid)`` from the pid file, then the meta file, then ``key=value`` lines of the state file."""
    pid: int | None = None
    pgid: int | None = None

    try:
        with open(pid_path) as f:
            pid, pgid = _parse_runtime_pid_tokens(f.read())
    except FileNotFoundError:
        pass

    if pgid is None:
        try:
            with open(meta_path) as f:
                pgid = int(f.read().strip())
        except (FileNotFoundError, ValueError):
            pass

    if pid is None or pgid is None:
        try:
            with open(state_path) as f:
                pid, pgid = _scan_state_pid_pgid(f, pid, pgid, pid_keys=pid_keys, pgid_keys=pgid_keys)
        except FileNotFoundError:
            pass

    return pid, pgid


def _scan_state_pid_pgid(
    lines: Iterable[str],
    pid: int | None,
    pgid: int | None,
    *,
    pid_keys: frozenset[str],
    pgid_keys: frozenset[str],
) -> tuple[int | None, int | None]:
    """Fill whichever of ``pid``/``pgid`` is still None from the first parseable matching key."""
    for raw_line in lines:
        line = raw_line.strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if pid is None and key in pid_keys:
            try:
                pid = int(value)
            except ValueError:
                pass
        if pgid is None and key in pgid_keys:
            try:
                pgid = int(value)
            except ValueError:
                pass
    return pid, pgid
