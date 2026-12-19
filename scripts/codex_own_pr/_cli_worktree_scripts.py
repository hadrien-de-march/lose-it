"""Original CLI worktree scripts operations behind the compatibility module."""

from __future__ import annotations

from typing import NoReturn

from codex_own_pr import _cli_worktree as runtime


def _detect_repo_root() -> str:
    """Detect the active git repo root from the current working tree."""
    try:
        result = runtime.subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()
    except (runtime.subprocess.CalledProcessError, FileNotFoundError):
        print(
            "Refusing to run outside a git worktree. Start from a claimed dedicated worktree.",
            file=runtime.sys.stderr,
        )
        runtime.sys.exit(2)


def _legacy_script_path(repo_root: str, script_name: str) -> str:
    """Return the FIRST resolved legacy shell implementation path.

    Wrapper for compatibility with monkeypatch seams. New call sites
    that want all candidates should use :func:`_legacy_script_candidates`
    directly.
    """
    for candidate in runtime._legacy_script_candidates(repo_root, script_name):
        if runtime.os.path.isfile(candidate):
            return candidate
    # Preserve the legacy return shape (installed-layout path) so the
    # error-message path that prints "Expected <path>" still names a
    # path the operator recognises in production deploys.
    return runtime.os.path.join(repo_root, "scripts", "legacy", f"{script_name}.bak")


def _legacy_script_candidates(repo_root: str, script_name: str) -> list[str]:
    """Return the ordered list of legacy ``.bak`` candidate paths.

    1. ``<repo_root>/scripts/legacy/<name>.bak`` — installed layout
       (consumer repos with ``hstack sync``-rendered scripts).
    2. ``<repo_root>/templates/scripts/legacy/<name>.bak`` — source
       checkout layout (e.g. a fresh ``~/ClaudeWorktrees/HStack`` tree
       where ``scripts/legacy/`` is not rendered; only ``templates/``
       carries the preserved runner). hstack#913.
    """
    return [
        runtime.os.path.join(repo_root, "scripts", "legacy", f"{script_name}.bak"),
        runtime.os.path.join(repo_root, "templates", "scripts", "legacy", f"{script_name}.bak"),
    ]


def _is_python_delegate_wrapper(script_path: str, module_args: str) -> bool:
    """Return True when ``script_path`` delegates back into this Python CLI.

    The thin ``scripts/codex-own-pr.sh`` wrapper dispatches to
    ``<python> -m codex_own_pr run "$@"``. Pre-hstack#634 the python
    binary was always the literal ``python3``; the version-guarded
    launcher now resolves it through ``$CODEX_PR_PYTHON``, so matching
    on ``python3`` would miss the new wrapper and re-enter ``_cmd_run``
    via the fallback path — infinite recursion that surfaces as a
    fork-bomb SIGKILL (no clean exit). Match the
    interpreter-independent ``-m codex_own_pr <args>`` substring
    instead.
    """
    try:
        with open(script_path, encoding="utf-8") as fh:
            content = fh.read()
    except FileNotFoundError:
        return False
    return f"-m codex_own_pr {module_args}" in content


def _compat_script_path(repo_root: str, script_name: str, module_args: str) -> str:
    """Resolve a shell implementation without recursing into thin wrappers.

    Lookup order:
      1. ``<repo_root>/scripts/legacy/<name>.bak`` — the preserved pre-migration shell.
      2. ``<repo_root>/scripts/<name>`` — but only if it is NOT a thin
         Python-delegate wrapper (otherwise calling it would invoke
         ``python3 -m codex_own_pr <args>`` which would call back into us
         forever).
      3. ``<<PREFIX>_REPO>/scripts/legacy/<name>.bak`` then
         ``<<PREFIX>_REPO>/scripts/<name>`` — the bootstrap-fallback path
         (hstack#85). When ``child._build_shell_command`` falls back to the
         shared-checkout runner because the claimed worktree's base
         (``origin/main`` predating adoption) lacks ``codex-own-pr.sh``, the
         thin wrapper recurses back into ``_cmd_run`` with ``cwd`` = claimed
         worktree, and ``repo_root`` resolves to that worktree which also
         lacks ``scripts/legacy/*.bak``. The daemon bootstrap exports
         ``<PREFIX>_REPO`` pointing at the invoking shared checkout (the one
         that DOES carry the PR's new scripts), so probe it here before
         failing.
      4. Fail loud with an actionable message pointing at the expected
         path. Silent fallback would let the daemon exit "cleanly" without
         doing any PR work — exactly the failure mode hstack#59 flagged.
    """
    legacy_path = runtime._legacy_script_path(repo_root, script_name)
    if runtime.os.path.isfile(legacy_path):
        return legacy_path
    direct_path = runtime.os.path.join(repo_root, "scripts", script_name)
    if runtime.os.path.isfile(direct_path) and not runtime._is_python_delegate_wrapper(direct_path, module_args):
        return direct_path

    shared_repo_root = runtime.repo_env_var_value(repo_root, "REPO")
    shared_path = _shared_compat_script(repo_root, script_name, module_args, shared_repo_root)
    if shared_path is not None:
        return shared_path
    _missing_compat_script(repo_root, script_name, legacy_path, shared_repo_root)


def _own_pr_active_env_var(repo_root: str) -> str:
    """Return the repo-scoped env var that marks an active own-pr run."""
    return runtime.repo_env_var_name(repo_root, "OWN_PR_ACTIVE")


def _exit_if_already_inside_own_pr(repo_root: str) -> None:
    """Preserve the legacy same-PR recursive launch guard.

    The pre-migration ``scripts/codex-own-pr.sh`` exported
    ``<PREFIX>_OWN_PR_ACTIVE=1`` before launching ``codex exec`` and
    refused to re-enter itself when the marker was already set. The
    Python port dropped that guard; codex can still be instructed to
    invoke ``scripts/codex-own-pr.sh`` from inside an ownership run
    and start a nested session instead of continuing the current one.

    Consumers surfaced this on KLLM #39 (review finding on head
    58eab9f); filed as hstack#58.
    """
    if not runtime.os.environ.get(runtime._own_pr_active_env_var(repo_root), ""):
        return
    print(
        "Already inside an own-pr session; continue the current ownership run "
        "instead of relaunching scripts/codex-own-pr.sh.",
        file=runtime.sys.stderr,
    )
    runtime.sys.exit(0)


def _ensure_github_identity() -> None:
    """Switch GitHub auth only when the caller requests a specific account."""
    target_login = runtime.os.environ.get("OWN_PR_GH_USER", "").strip()
    if not target_login:
        return
    gh_config_dir = runtime.os.environ.get("GH_CONFIG_DIR", "").strip()
    marker_expected_user = runtime._gh_config_dir_marker_expected_user(gh_config_dir)
    if gh_config_dir and marker_expected_user:
        runtime.logger.warning(
            "Ignoring OWN_PR_GH_USER=%r because GH_CONFIG_DIR=%r is already "
            "marked as pinned to %r by setup-daemon-gh-config.sh.",
            target_login,
            gh_config_dir,
            marker_expected_user,
        )
        return
    if runtime.os.environ.get("GH_TOKEN") or runtime.os.environ.get("GITHUB_TOKEN"):
        return
    runtime.subprocess.run(
        [runtime.gh_executable(), "auth", "switch", "--user", target_login],
        check=True,
        stdout=runtime.subprocess.DEVNULL,
        stderr=runtime.subprocess.DEVNULL,
    )


def _gh_config_dir_marker_expected_user(gh_config_dir: str) -> str:
    if not gh_config_dir:
        return ""
    marker_path = runtime.os.path.join(gh_config_dir, ".hstack-daemon-gh-config")
    try:
        with open(marker_path, encoding="utf-8") as handle:
            marker_lines = handle.read().splitlines()
    except OSError:
        return ""
    for line in marker_lines:
        if line.startswith("expected_user="):
            return line.split("=", 1)[1].strip()
    return ""


def _warn_unverified_identity(failure: object, env_login: str) -> None:
    runtime.logger.warning(
        "gh api user lookup failed (%s); refusing to trust OWN_PR_GH_USER=%r without verified GitHub identity.",
        failure,
        env_login,
    )


def _gh_api_user_stdout(env_login: str) -> str:
    """``gh api user --jq .login`` with the gh-cache proxy bypassed; raises (logged) on failure.

    Split out of :func:`_owner_login`, whose docstring says why the cache is bypassed.
    """
    prev_disable = runtime.os.environ.get("HSTACK_GH_CACHE_DISABLE")
    runtime.os.environ["HSTACK_GH_CACHE_DISABLE"] = "1"
    try:
        try:
            result = runtime.subprocess.run(
                [runtime.gh_executable(), "api", "user", "--jq", ".login"],
                capture_output=True,
                text=True,
                check=True,
            )
        except runtime.subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            failure_detail = str(exc)
            if stderr:
                failure_detail = f"{failure_detail}; stderr={stderr!r}"
            runtime._warn_unverified_identity(failure_detail, env_login)
            raise
        except FileNotFoundError as exc:
            runtime._warn_unverified_identity(exc, env_login)
            raise
    finally:
        if prev_disable is None:
            runtime.os.environ.pop("HSTACK_GH_CACHE_DISABLE", None)
        else:
            runtime.os.environ["HSTACK_GH_CACHE_DISABLE"] = prev_disable

    return result.stdout


def _owner_login() -> str:
    """Return the authenticated GitHub login for daemon wake-up filtering.

    This is called AFTER ``gh auth switch``, so the gh-cache proxy
    daemon could otherwise replay a stale cached ``gh api user``
    response from the previous active account and the daemon would
    drive the wrong user's branches. Temporarily set
    ``HSTACK_GH_CACHE_DISABLE=1`` in the process env so the
    ``gh-cached`` wrapper short-circuits to direct ``gh`` exec
    and we get a fresh read. Restore the prior value in ``finally``.
    Round-4 review HIGH.
    """
    env_login = runtime.os.environ.get("OWN_PR_GH_USER", "").strip()
    gh_login = runtime._gh_api_user_stdout(env_login).strip()
    if not gh_login:
        raise RuntimeError("gh api user lookup returned an empty login")
    if env_login and gh_login and env_login != gh_login:
        runtime.logger.warning(
            "OWN_PR_GH_USER=%r does not match gh-authenticated user %r; using the authenticated GitHub identity.",
            env_login,
            gh_login,
        )
    return gh_login


def _shared_compat_script(repo_root: str, script_name: str, module_args: str, shared_repo_root: str) -> str | None:
    if shared_repo_root and runtime.os.path.realpath(shared_repo_root) != runtime.os.path.realpath(repo_root):
        shared_legacy_path = runtime._legacy_script_path(shared_repo_root, script_name)
        if runtime.os.path.isfile(shared_legacy_path):
            print(
                f"Claimed worktree at {repo_root} lacks scripts/legacy/{script_name}.bak "
                f"(origin/main predates the daemon adoption); falling back to the "
                f"shared checkout legacy at {shared_legacy_path}. hstack#85.",
                file=runtime.sys.stderr,
            )
            return shared_legacy_path
        shared_direct_path = runtime.os.path.join(shared_repo_root, "scripts", script_name)
        if runtime.os.path.isfile(shared_direct_path) and not runtime._is_python_delegate_wrapper(
            shared_direct_path, module_args
        ):
            print(
                f"Claimed worktree at {repo_root} lacks scripts/{script_name} "
                f"(origin/main predates the daemon adoption); falling back to the "
                f"shared checkout runner at {shared_direct_path}. hstack#85.",
                file=runtime.sys.stderr,
            )
            return shared_direct_path

    return None


def _missing_compat_script(repo_root: str, script_name: str, legacy_path: str, shared_repo_root: str) -> NoReturn:
    print(
        f"ERROR(codex-own-pr): missing preserved legacy implementation for {script_name}. Expected {legacy_path}.",
        file=runtime.sys.stderr,
    )
    if shared_repo_root:
        print(
            f"Also checked shared checkout {shared_repo_root} "
            f"(via {runtime.repo_env_var_name(repo_root, 'REPO')}) — neither scripts/legacy/"
            f"{script_name}.bak nor a non-wrapper scripts/{script_name} found there.",
            file=runtime.sys.stderr,
        )
    print(
        "The thin Python wrapper cannot safely recurse into itself; restore the "
        "scripts/legacy/*.bak file or run from a checkout that still has the "
        "pre-migration shell implementation.",
        file=runtime.sys.stderr,
    )
    runtime.sys.exit(1)
