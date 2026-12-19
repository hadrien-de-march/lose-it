"""Original CLI worktree paths operations behind the compatibility module."""

from __future__ import annotations

from codex_own_pr import _cli_worktree as runtime


def _is_linked_worktree(repo_root: str) -> bool:
    """True when git reports a git-dir distinct from the common dir (a linked worktree)."""
    try:
        git_common_dir = runtime.subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
            cwd=repo_root,
        ).stdout.strip()
        git_dir = runtime.subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            capture_output=True,
            text=True,
            check=True,
            cwd=repo_root,
        ).stdout.strip()
    except runtime.subprocess.CalledProcessError:
        return False
    return git_common_dir != git_dir


def _under_dropbox(repo_root_real: str) -> bool:
    """True when the resolved path lies inside a Dropbox root (a shared, synced checkout)."""
    for dropbox_root in (
        runtime.os.path.expanduser("~/Dropbox"),
        runtime.os.path.expanduser("~/Library/CloudStorage/Dropbox"),
    ):
        dropbox_real = runtime.os.path.realpath(dropbox_root)
        try:
            if runtime.os.path.commonpath([repo_root_real, dropbox_real]) == dropbox_real:
                return True
        except ValueError:
            continue

    return False


def _is_dedicated_worktree_silent(repo_root: str) -> bool:
    """Return True when *repo_root* satisfies the dedicated-worktree invariants.

    Same checks as :func:`_validate_dedicated_worktree` but returns a bool
    instead of exiting, so the bootstrap path can probe before deciding
    whether to re-exec.
    """
    git_path = runtime.os.path.join(repo_root, ".git")
    if not runtime.os.path.isfile(git_path):
        return False

    if not runtime._is_linked_worktree(repo_root):
        return False

    repo_root_real = runtime.os.path.realpath(repo_root)
    env_var_prefix = runtime.repo_env_prefix_for_repo(repo_root)
    if env_var_prefix:
        shared_repo = runtime.os.environ.get(f"{env_var_prefix}_REPO", "")
        if shared_repo and repo_root_real == runtime.os.path.realpath(shared_repo):
            return False

    return not runtime._under_dropbox(repo_root_real)


def _resolve_claim_script_for_release(repo_root: str) -> str:
    """Return the best available ``worktree-claim.sh`` path for a release call.

    hstack#912: prefer the EXACT claim_script path persisted at
    auto-claim time (env var ``OWN_PR_DAEMON_AUTOCLAIM_SCRIPT``) over
    any re-derivation. Without this, a daemon that auto-claimed in the
    shared checkout but re-execed into a worktree (whose own
    ``scripts/worktree-claim.sh`` resolves a different env-prefix /
    repo_slug default) would call release through the wrong helper and
    scan the wrong pool, surfacing as "No matching slot found".

    Fallback chain (legacy compat, used for callers that never saw
    auto-claim's persistence — e.g. consumers running an old layout):

      1. ``<repo_root>/scripts/worktree-claim.sh`` — direct.
      2. ``<<PREFIX>_REPO>/scripts/worktree-claim.sh`` — same shape as
         hstack#82 / #85 / #98: the daemon re-execed into a worktree
         carved from a pre-adoption base.

    Returns empty string when none exist so callers can early-return.
    """
    persisted = runtime.os.environ.get(runtime._AUTOCLAIM_SCRIPT_ENV, "")
    if persisted:
        if runtime.os.path.isfile(persisted):
            return persisted
        # hstack#912 (review MEDIUM): ``OWN_PR_DAEMON_AUTOCLAIM_SCRIPT``
        # being set means this EXACT helper existed at claim time and
        # the slot lives in whatever pool that helper resolves to.
        # Silently falling back to an env-derived helper would risk
        # releasing through a different one and scanning the wrong
        # pool. Fail loud naming the missing path so the operator can
        # recover the leaked slot manually.
        raise RuntimeError(
            f"Persisted auto-claim helper at {persisted!r} "
            f"(via ${runtime._AUTOCLAIM_SCRIPT_ENV}) is missing. The slot the "
            "daemon's startup claim wrote against THIS helper may be "
            "leaked — restore the file or run "
            f"'bash <orig_claim_script> release <slot> --force' from "
            "the original shared checkout."
        )
    primary = runtime.os.path.join(repo_root, "scripts", "worktree-claim.sh")
    if runtime.os.path.isfile(primary):
        return primary
    shared_repo = runtime.repo_env_var_value(repo_root, "REPO")
    if shared_repo:
        fallback = runtime.os.path.join(shared_repo, "scripts", "worktree-claim.sh")
        if runtime.os.path.isfile(fallback):
            return fallback
    return ""


def _release_subprocess_env(repo_root: str) -> dict[str, str]:
    """Build the env for an auto-claim release/heartbeat subprocess.

    The persisted auto-claim metadata (``OWN_PR_DAEMON_AUTOCLAIM_REPO``,
    ``OWN_PR_DAEMON_AUTOCLAIM_WORKTREE_ROOT``) overrides any same-key
    env value the daemon happens to be running with at release time.
    Without this override, ``worktree-claim.sh`` resolves
    ``<PREFIX>_WORKTREE_ROOT`` / ``HSTACK_WORKTREE_ROOT`` from the
    current env, scanning a different pool than the one the slot lives
    in — surfacing as "No matching slot found". hstack#912.
    """
    env = dict(runtime.os.environ)
    persisted_repo = runtime.os.environ.get(runtime._AUTOCLAIM_REPO_ENV, "")
    persisted_root = runtime.os.environ.get(runtime._AUTOCLAIM_WORKTREE_ROOT_ENV, "")
    if persisted_repo:
        env["HSTACK_REPO"] = persisted_repo
        env_var_prefix = runtime.repo_env_prefix_for_repo(persisted_repo)
        if env_var_prefix:
            env[f"{env_var_prefix}_REPO"] = persisted_repo
    if persisted_root:
        env["HSTACK_WORKTREE_ROOT"] = persisted_root
        prefix_source = persisted_repo or repo_root
        env_var_prefix = runtime.repo_env_prefix_for_repo(prefix_source)
        if env_var_prefix:
            env[f"{env_var_prefix}_WORKTREE_ROOT"] = persisted_root
    return env


def _missing_claim_script_error(repo_root: str, slot: str) -> RuntimeError:
    """The loud error when worktree-claim.sh cannot be found to release an auto-claimed slot."""
    # cli.py DID auto-claim (``_AUTOCLAIM_ENV == "1"`` and slot
    # is set), so the script existed at claim time. Its absence
    # at release time is a real anomaly — fail loud with both
    # attempted paths so the operator can recover the leaked
    # slot. hstack#111b.
    primary = runtime.os.path.join(repo_root, "scripts", "worktree-claim.sh")
    shared_repo = runtime.repo_env_var_value(repo_root, "REPO")
    fallback = (
        runtime.os.path.join(shared_repo, "scripts", "worktree-claim.sh")
        if shared_repo
        else "<no <PREFIX>_REPO env set>"
    )
    return RuntimeError(
        "Cannot resolve worktree-claim.sh for autoclaimed-worktree "
        f"release on slot {slot!r}: tried primary {primary!r} and "
        f"shared-checkout fallback {fallback!r}. Slot may be leaked "
        f"— manually run 'bash <claim_script> release {slot}' from "
        "a checkout that has the script."
    )


def _release_autoclaimed_worktree(repo_root: str) -> None:
    """Release the startup worktree only when this process auto-claimed it."""
    if runtime.os.environ.get(runtime._AUTOCLAIM_ENV) != "1":
        return
    slot = runtime.os.environ.get(runtime.repo_env_var_name(repo_root, "WORKTREE_SLOT"), "")
    if not slot:
        return
    claim_script = runtime._resolve_claim_script_for_release(repo_root)
    if not claim_script:
        raise runtime._missing_claim_script_error(repo_root, slot)
    result = runtime.subprocess.run(
        ["bash", claim_script, "release", slot],
        capture_output=True,
        text=True,
        check=False,
        env=runtime._release_subprocess_env(repo_root),
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to release own-pr CLI startup worktree claim: "
            f"command='bash {claim_script} release {slot}' "
            f"exit_code={result.returncode} stdout={result.stdout!r} "
            f"stderr={result.stderr!r}"
        )


def _validate_dedicated_worktree(repo_root: str) -> None:
    """Fail closed unless *repo_root* is a linked worktree outside Dropbox."""
    git_path = runtime.os.path.join(repo_root, ".git")
    if not runtime.os.path.isfile(git_path):
        print(
            "Refusing to run outside a linked git worktree. Claim a dedicated worktree first.",
            file=runtime.sys.stderr,
        )
        runtime.sys.exit(2)

    git_common_dir = runtime.subprocess.run(
        ["git", "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=True,
        cwd=repo_root,
    ).stdout.strip()
    git_dir = runtime.subprocess.run(
        ["git", "rev-parse", "--git-dir"],
        capture_output=True,
        text=True,
        check=True,
        cwd=repo_root,
    ).stdout.strip()
    if git_common_dir == git_dir:
        print(
            "Refusing to run from a regular clone. Claim a dedicated linked worktree first.",
            file=runtime.sys.stderr,
        )
        runtime.sys.exit(2)

    _validate_worktree_location(repo_root)


def _validate_worktree_location(repo_root: str) -> None:
    repo_root_real = runtime.os.path.realpath(repo_root)
    env_var_prefix = runtime.repo_env_prefix_for_repo(repo_root)
    if env_var_prefix:
        shared_repo_var = f"{env_var_prefix}_REPO"
        shared_repo = runtime.os.environ.get(shared_repo_var, "")
        if shared_repo and repo_root_real == runtime.os.path.realpath(shared_repo):
            print(
                f"Refusing to run from ${shared_repo_var}. Start from a dedicated worktree instead.",
                file=runtime.sys.stderr,
            )
            runtime.sys.exit(2)

    for dropbox_root in (
        runtime.os.path.expanduser("~/Dropbox"),
        runtime.os.path.expanduser("~/Library/CloudStorage/Dropbox"),
    ):
        dropbox_real = runtime.os.path.realpath(dropbox_root)
        try:
            if runtime.os.path.commonpath([repo_root_real, dropbox_real]) == dropbox_real:
                print(
                    "Refusing to run from a Dropbox-managed path. Claim a dedicated worktree outside Dropbox first.",
                    file=runtime.sys.stderr,
                )
                runtime.sys.exit(2)
        except ValueError:
            continue
