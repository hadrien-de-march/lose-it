"""Split out of daemon to keep both under the size cap (#1489); daemon re-exports these names."""

from __future__ import annotations

import os
import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches

from codex_own_pr._dmn_core import (
    _SENTINEL_FILES,
    _resolve_sentinel_path,
    _sentinel_engaged,
    logger,
)


def _resolve_disable_sentinel_path() -> str:
    """Resolve the CODEX-LEGACY kill-switch SENTINEL FILE path — the SINGLE source of
    truth shared by the startup refusal and the per-poll runtime check.

    ``$CODEX_OWN_PR_DAEMON_DISABLE_FILE`` overrides the default
    ``~/.codex/codex-own-pr-daemon.disabled``. This sentinel stops the CODEX
    executor only; the shared one below stops both. One entry of
    ``_SENTINEL_FILES``, kept as a named resolver for the callers that want
    this specific path (the bash launcher mirrors it)."""
    return _resolve_sentinel_path(
        "CODEX_OWN_PR_DAEMON_DISABLE_FILE", ".codex", "codex-own-pr-daemon.disabled"
    )


def _resolve_shared_disable_sentinel_path() -> str:
    """Resolve the SHARED (both-executors) kill-switch SENTINEL FILE path.

    ``$OWN_PR_DISABLE_FILE`` overrides the default ``~/.hstack/own-pr.disabled``.
    Both the env var name and the default MUST stay identical to
    ``templates/scripts/_own_pr_killswitch.sh`` (its ``_own_pr_ks_shared_file``),
    which is the switch every own-pr ENTRY POINT already honours: an operator who
    creates one file expects it to mean the same thing to the bash entry points
    and to this daemon, and two spellings of "the shared sentinel" would be a
    kill-switch that stops some of what it names.

    This is the file that closes the hole the round-9 review found: a RUNNING
    codex daemon read ONLY its own sentinel, so creating the shared one stopped
    the Claude loop while the codex daemon polled on — the exact opposite of the
    "ONE kill-switch stops BOTH executors" this feature promises."""
    return _resolve_sentinel_path("OWN_PR_DISABLE_FILE", ".hstack", "own-pr.disabled")


def _engaged_disable_sentinel() -> tuple[str, str] | None:
    """The ``(scope, path)`` of the FIRST kill-switch sentinel that is present or
    indeterminate, or ``None`` when every sentinel is CLEANLY absent.

    The sentinel SET is ``_SENTINEL_FILES`` -- ONE table, used by the startup
    refusal and the per-poll runtime check alike, and it is exactly the file set
    the bash helper (``_own_pr_killswitch.sh``, ``codex`` branch) advertises:

      * ``shared`` — ``$OWN_PR_DISABLE_FILE`` / ``~/.hstack/own-pr.disabled``.
        The switch that means "all autonomous own-pr activity, off", for BOTH
        executors. Checked FIRST so its name is the one an operator is told
        about when several are engaged.
      * ``codex-own`` — ``$CODEX_OWN_PR_DISABLE_FILE`` /
        ``~/.codex/codex-own-pr.disabled``. The advertised per-executor file.
        It was MISSING from the runtime set (only the legacy daemon file was
        read), so creating it after a codex daemon started left that daemon
        polling and spending while the Claude daemon's per-poll gate honoured
        it (round-13 review HIGH on hstack#1633).
      * ``codex-legacy`` — ``$CODEX_OWN_PR_DAEMON_DISABLE_FILE`` /
        ``~/.codex/codex-own-pr-daemon.disabled``. The older daemon-scoped
        name, kept working so a sentinel already in the field keeps meaning.

    The SCOPE travels with the path because the caller's log has to name WHICH
    file to remove: "the kill-switch is engaged" over a multi-file switch sends
    an operator hunting, and the files live under different dotdirs."""
    for scope, env_var, default_parts in _SENTINEL_FILES:
        path = _resolve_sentinel_path(env_var, *default_parts)
        if _sentinel_engaged(scope, path):
            return (scope, path)
    return None


def _disable_sentinel_present() -> bool:
    """True if ANY kill-switch sentinel is present or indeterminate — the boolean
    view of ``_engaged_disable_sentinel`` (which names WHICH one)."""
    return _engaged_disable_sentinel() is not None


# Every STARTUP env knob the bash side honours for the codex executor
# (``_own_pr_killswitch.sh``, ``codex`` branch): the SHARED one first — it is the
# switch that means "all autonomous own-pr activity, off", for BOTH executors —
# then the per-executor one, then the legacy daemon-scoped one. The daemon used
# to read only the last of these, so ``OWN_PR_DISABLED=1`` stopped Claude and
# the direct wrappers while a codex daemon started under it ran anyway, which
# defeats the one-switch guarantee this feature promises (round-10 review HIGH
# on hstack#1633). Kept as ONE tuple so a knob added to the bash helper has one
# place to be added here.
_STARTUP_DISABLE_ENV_VARS: tuple[str, ...] = (
    "OWN_PR_DISABLED",
    "CODEX_OWN_PR_DISABLED",
    "CODEX_OWN_PR_DAEMON_DISABLED",
)


def refuse_daemon_start_if_disabled() -> None:
    """Raise ``SystemExit(0)`` when the operator kill-switch is engaged.

    Callable BEFORE constructing ``PRDaemon`` — and before any gh-config / auth /
    fetch work — so ``cmd_daemon_loop`` (which sets up gh-config + identity BEFORE
    building the daemon) refuses without spending. ``PRDaemon`` re-checks in its
    constructor as a backstop. The env vars in ``_STARTUP_DISABLE_ENV_VARS`` are
    STARTUP-ONLY controls; the sentinel FILES (fail-closed, shared + codex-own)
    are checked too."""
    for env_var in _STARTUP_DISABLE_ENV_VARS:
        if os.environ.get(env_var) == "1":
            logger.warning(
                "Operator kill-switch set at startup (%s=1) — refusing to start "
                "before any gh-config / fetch work.",
                env_var,
            )
            raise SystemExit(0)
    engaged = _engaged_disable_sentinel()
    if engaged is not None:
        scope, path = engaged
        logger.warning(
            "Operator kill-switch engaged at startup (%s sentinel %s present or "
            "inaccessible) — refusing to start before any gh-config / fetch work. "
            "Re-enable with: rm -f %s",
            scope,
            path,
            path,
        )
        raise SystemExit(0)
