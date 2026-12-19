"""Original CLI worktree reexec operations behind the compatibility module."""

from __future__ import annotations

from typing import NoReturn

from codex_own_pr import _cli_worktree as runtime


def _maybe_reexec_in_dedicated_worktree(repo_root: str, argv: list[str]) -> None:
    """Auto-claim a dedicated worktree and re-exec into it if needed.

    Restores the Dropbox-safe bootstrap path that the pre-Python bash
    canonical offered: users invoking the daemon from the shared
    ``$HSTACK_REPO`` checkout (or any non-dedicated clone) get silently
    relocated into a freshly claimed linked worktree before ``daemon start``
    actually runs. Without this, ``_validate_dedicated_worktree`` would hard-
    fail and the only recovery was to manually claim a worktree and re-
    invoke — a regression from the bash behaviour flagged by agent review.

    Invariants:
      * Returns immediately (no-op) when ``repo_root`` already looks like a
        linked worktree outside Dropbox.
      * Fails loud when the re-exec guard env is already set: don't want a
        bad claim to send us into an infinite bootstrap loop.
      * Releases the claim on any failure path before exiting, so the pool
        isn't leaked when bootstrap fails mid-flight.
    """
    if runtime._is_dedicated_worktree_silent(repo_root):
        return
    claim_script = _reexec_claim_script(repo_root)
    claim_result = _run_startup_claim(repo_root, claim_script)
    exports = _parse_startup_exports(claim_result.stdout)
    worktree_path = _claimed_worktree_path(claim_script, exports, claim_result.stdout)
    package_source_dir = _bootstrap_package_source(repo_root, worktree_path, claim_script)
    new_env = _build_startup_env(repo_root, worktree_path, claim_script, exports, package_source_dir)
    _exec_startup_claim(repo_root, worktree_path, claim_script, exports, argv, new_env)


def _reexec_claim_script(repo_root: str) -> str:
    if runtime.os.environ.get(runtime._REEXEC_GUARD_ENV) == "1":
        print(
            "Failed to relaunch daemon in a dedicated worktree automatically. "
            f"Remove {runtime._REEXEC_GUARD_ENV} from the environment and claim a worktree manually.",
            file=runtime.sys.stderr,
        )
        runtime.sys.exit(2)

    claim_script = runtime.os.path.join(repo_root, "scripts", "worktree-claim.sh")
    if not runtime.os.path.isfile(claim_script):
        print(
            "Refusing to run outside a dedicated worktree, and no claim script "
            f"was found at {claim_script}. Claim a worktree manually first.",
            file=runtime.sys.stderr,
        )
        runtime.sys.exit(2)

    return claim_script


def _run_startup_claim(repo_root: str, claim_script: str) -> runtime.subprocess.CompletedProcess[str]:
    agent = runtime.resolve_daemon_agent(repo_root)
    print(
        f"Auto-claiming a dedicated worktree for daemon launch (agent={agent})...",
        file=runtime.sys.stderr,
    )
    claim_result = runtime.subprocess.run(
        ["bash", claim_script, "claim", agent],
        capture_output=True,
        text=True,
        check=False,
    )
    if claim_result.returncode != 0:
        print("Worktree claim failed:", file=runtime.sys.stderr)
        print(claim_result.stdout, file=runtime.sys.stderr)
        print(claim_result.stderr, file=runtime.sys.stderr)
        runtime.sys.exit(2)

    return claim_result


def _parse_startup_exports(stdout: str) -> dict[str, str]:
    exports: dict[str, str] = {}
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("export "):
            continue
        assignment = stripped[len("export ") :]
        key, sep, raw_value = assignment.partition("=")
        if not sep or not key.strip():
            continue
        # Shell-unescape the value through shlex so quoted paths with spaces,
        # embedded quote escapes, or ``\\``-escaped whitespace survive. A
        # naive strip-the-outer-quotes parser regressed on common macOS
        # paths like ``/Users/you/Library/…`` under Dropbox.
        try:
            tokens = runtime.shlex.split(raw_value, posix=True)
        except ValueError:
            tokens = [raw_value]
        value = "".join(tokens) if tokens else ""
        exports[key.strip()] = value

    return exports


def _claimed_worktree_path(claim_script: str, exports: dict[str, str], stdout: str) -> str:
    worktree_path = exports.get("WORKTREE_PATH", "")
    if not worktree_path or not runtime.os.path.isdir(worktree_path):
        if worktree_path:
            runtime.subprocess.run(
                ["bash", claim_script, "release", worktree_path, "--force"],
                capture_output=True,
                text=True,
                check=False,
            )
        print("Worktree claim did not yield a valid WORKTREE_PATH:", file=runtime.sys.stderr)
        print(stdout, file=runtime.sys.stderr)
        runtime.sys.exit(2)

    return worktree_path


def _report_package_fallback(worktree_path: str, shared_package_path: str) -> None:
    print(
        f"Claimed worktree at {worktree_path} lacks scripts/codex_own_pr/ "
        f"(origin/main predates the daemon adoption); falling back to the "
        f"shared checkout's package at {shared_package_path}.",
        file=runtime.sys.stderr,
    )
    print(
        "This is the first-adoption bootstrap path (hstack#49). Once the "
        "consuming PR merges and main carries scripts/codex_own_pr/, this "
        "fallback stops firing and the worktree version is used.",
        file=runtime.sys.stderr,
    )


def _missing_bootstrap_package(
    claim_script: str, worktree_path: str, worktree_package_path: str, shared_package_path: str
) -> NoReturn:
    runtime.subprocess.run(
        ["bash", claim_script, "release", worktree_path, "--force"],
        capture_output=True,
        text=True,
        check=False,
    )
    print(
        f"Neither the claimed worktree ({worktree_package_path}) nor the "
        f"shared checkout ({shared_package_path}) carries "
        "scripts/codex_own_pr/. The consuming repo has not adopted the "
        "own-pr daemon scripts at all — run `hstack sync` in a repo pinned "
        "to an hstack version that ships this package.",
        file=runtime.sys.stderr,
    )
    runtime.sys.exit(2)


def _bootstrap_package_source(repo_root: str, worktree_path: str, claim_script: str) -> str:
    worktree_scripts_dir = runtime.os.path.join(worktree_path, "scripts")
    worktree_package_path = runtime.os.path.join(worktree_scripts_dir, "codex_own_pr")
    shared_scripts_dir = runtime.os.path.join(repo_root, "scripts")
    shared_package_path = runtime.os.path.join(shared_scripts_dir, "codex_own_pr")
    if runtime.os.path.isdir(worktree_package_path):
        package_source_dir = worktree_scripts_dir
        print(
            f"Using codex_own_pr package from claimed worktree: {worktree_package_path}",
            file=runtime.sys.stderr,
        )
    elif runtime.os.path.isdir(shared_package_path):
        package_source_dir = shared_scripts_dir
        _report_package_fallback(worktree_path, shared_package_path)
    else:
        _missing_bootstrap_package(claim_script, worktree_path, worktree_package_path, shared_package_path)
    return package_source_dir


def _build_startup_env(
    repo_root: str, worktree_path: str, claim_script: str, exports: dict[str, str], package_source_dir: str
) -> dict[str, str]:
    existing_pythonpath = runtime.os.environ.get("PYTHONPATH", "")
    pythonpath = f"{package_source_dir}:{existing_pythonpath}" if existing_pythonpath else package_source_dir
    repo_scoped_repo_var = runtime.repo_env_var_name(repo_root, "REPO")
    # Persist the claim metadata so the eventual release/heartbeat
    # subprocess uses the EXACT helper + pool that the claim ran
    # against. WORKTREE_ROOT = dirname(WORKTREE_PATH) is the canonical
    # parent pool dir worktree-claim.sh wrote into. hstack#912.
    worktree_root = runtime.os.path.dirname(worktree_path)
    new_env = {
        **runtime.os.environ,
        **exports,
        runtime._REEXEC_GUARD_ENV: "1",
        runtime._AUTOCLAIM_ENV: "1",
        runtime._AUTOCLAIM_SCRIPT_ENV: claim_script,
        runtime._AUTOCLAIM_REPO_ENV: repo_root,
        runtime._AUTOCLAIM_WORKTREE_ROOT_ENV: worktree_root,
        repo_scoped_repo_var: repo_root,
        "PYTHONPATH": pythonpath,
    }
    return new_env


def _exec_startup_claim(
    repo_root: str,
    worktree_path: str,
    claim_script: str,
    exports: dict[str, str],
    argv: list[str],
    new_env: dict[str, str],
) -> None:
    runtime.os.chdir(worktree_path)
    # os.execvpe replaces the process image on success, so control
    # normally doesn't return from this call. On OSError (exec
    # denied, ENOENT on the interpreter, EACCES on the worktree, …)
    # the call raises and the claimed slot would leak silently.
    # Catch it, release the slot, print the diagnostic to stderr, and
    # exit non-zero so the operator sees the fail-loud message and
    # the pool stays healthy. CLAUDE.md "fail-more / no-hidden-failures".
    try:
        runtime.os.execvpe(
            runtime.sys.executable,
            [runtime.sys.executable, "-m", "codex_own_pr", *argv],
            new_env,
        )
    except OSError as exc:
        release_status = _exec_failure_release_status(repo_root, worktree_path, claim_script, exports)
        _report_exec_failure(worktree_path, exc, release_status)


def _exec_failure_release_status(repo_root: str, worktree_path: str, claim_script: str, exports: dict[str, str]) -> str:
    release_result = runtime.subprocess.run(
        ["bash", claim_script, "release", worktree_path, "--force"],
        capture_output=True,
        text=True,
        check=False,
    )
    slot = exports.get(runtime.repo_env_var_name(repo_root, "WORKTREE_SLOT"), "?")
    if release_result.returncode == 0:
        release_status = f"released the claim (slot={slot})"
    else:
        # Release-after-exec-failure ALSO failed — don't lie about
        # the slot being freed. Surface the release subprocess's
        # exit code + stderr so the operator knows they need to
        # manually run ``bash <claim_script> release <worktree>
        # --force`` from a checkout that has the script.
        release_status = (
            f"tried to release the claim (slot={slot}) but the release "
            f"subprocess exited {release_result.returncode}: "
            f"stdout={release_result.stdout!r} stderr={release_result.stderr!r}. "
            "Slot may still be leaked — run the release manually."
        )
    return release_status


def _report_exec_failure(worktree_path: str, exc: OSError, release_status: str) -> NoReturn:
    print(
        f"Failed to exec auto-claimed daemon worktree at {worktree_path!r}: "
        f"{exc}. {release_status}. Exiting 2. Investigate the worktree "
        "filesystem / permissions / Python interpreter.",
        file=runtime.sys.stderr,
    )
    runtime.sys.exit(2)
