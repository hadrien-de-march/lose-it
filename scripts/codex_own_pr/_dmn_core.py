"""Split out of daemon to keep both under the size cap (#1489); daemon re-exports these names."""

from __future__ import annotations

import logging
import os
import re
import stat
import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches
from datetime import datetime, timezone

UTC = timezone.utc


#: Priority tier per follow-up severity word, read by ``_pr_category_priority``.
#: The keys are the same vocabulary as ``_FOLLOWUP_SEVERITY_WORDS`` in
#: ``own_pr_review_state`` and ``_daemon_orchestrate_defer`` (a test binds the
#: three). Before hstack#1653 this tier was four ``startswith`` checks on the
#: PLURAL spellings only, so the singular ``Follow-up MEDIUM from #N`` a
#: one-finding follow-up is naturally titled (8 of 9 sampled on a consumer)
#: fell through to tier 1 and was driven ahead of every real follow-up as if
#: it were a main PR. ``DESIGN_CONFLICT`` ranks with HIGH: both block merge.
_FOLLOWUP_TIER_BY_SEVERITY: dict[str, int] = {
    "high": 2,
    "design_conflict": 2,
    "finding": 3,
    "medium": 4,
    "low": 5,
}


#: Singular or plural, any case: authors write ``MEDIUM``/``MEDIUMs`` and
#: ``finding``/``findings`` interchangeably.
_FOLLOWUP_TITLE_TIER_RE = re.compile(
    r"^Follow-up (" + "|".join(_FOLLOWUP_TIER_BY_SEVERITY) + r")s? from #",
    re.IGNORECASE,
)


def _followup_title_tier(title: str) -> int | None:
    """Return the follow-up priority tier ``title`` names, or ``None`` if none."""
    match = _FOLLOWUP_TITLE_TIER_RE.match(title)
    if match is None:
        return None
    return _FOLLOWUP_TIER_BY_SEVERITY[match.group(1).lower()]


def _utc_now_iso() -> str:
    """UTC ISO-8601 timestamp.

    Kept module-local (not imported from ``_daemon_recovery``) so the
    test suite can monkeypatch ``daemon_module._utc_now_iso`` and have
    every call site — including the recovery helper, which receives
    the callable explicitly — see the patched value.
    """
    return datetime.now(tz=UTC).isoformat()


logger = logging.getLogger("codex_own_pr.daemon")


# Tuning constants. ``_LAUNCH_FAILURE_CAP=2``: child-never-ran retries.
# ``_PREFLIGHT_REFUSAL_CAP=20``: Docker-VM hiccup refusals, separate +
# higher because transient pressure exceeds 2 polls (hstack#338,
# QTP#1693). ``_CLAIM_BACKOFF_CAP=60s`` < ``_BACKOFF_CAP=300s`` for
# worktree-claim pool-exhaustion retries (hstack#156).
# ``_CLAIM_EXHAUSTION_EXIT=75`` matches EX_TEMPFAIL in
# ``child.py::_build_shell_command``.
_BACKOFF_CAP: float = 300.0


_LAUNCH_FAILURE_CAP: int = 2


_PREFLIGHT_REFUSAL_CAP: int = 20


_CLAIM_BACKOFF_CAP: float = 60.0


_CLAIM_EXHAUSTION_EXIT: int = 75


_CLAIM_EXHAUSTION_ESCALATE_AFTER: int = 3


_CLAIM_EXHAUSTION_COMMENT_SIGIL = "own-pr-daemon:pool-exhausted"


def _resolve_sentinel_path(env_var: str, *default_parts: str) -> str:
    """Resolve ONE kill-switch SENTINEL FILE path from its override env var.

    An ABSOLUTE override is used verbatim. A RELATIVE override is made absolute
    against the cwd of the FIRST resolution and PINNED back into ``os.environ``
    as that absolute value, so every later resolution — after the daemon-loop
    child chdirs to the repo root, in a forked child, on every per-poll check —
    reads the SAME file. That is exactly what the bash side does: both the
    daemon launcher (``codex-own-pr-daemon.sh``) and the shared helper
    (``_own_pr_killswitch.sh``, ``_own_pr_ks_absolute``) canonicalise a relative
    override against the CALLER's ``$PWD`` and export the absolute result, so in
    the normal flow this function only ever sees an absolute value. Resolving the
    SAME relative override against HOME here — the pre-round-10 shape — meant an
    operator with ``OWN_PR_DISABLE_FILE=.control/own-pr.disabled`` in the launch
    directory stopped Claude and the direct wrappers while this daemon checked
    ``$HOME/.control/own-pr.disabled`` and kept running (round-10 review HIGH on
    hstack#1633). The cwd-drift hazard that motivated HOME anchoring
    (hstack#1471) is closed by the PINNING, not by the anchor: once exported,
    the value is absolute and no later cwd can move it. The coercion is logged
    so the ambiguity is visible.

    Parameterised over the env var (round-9 review) because there are now TWO
    sentinels to resolve — the SHARED one and the codex-own one — and a second
    copy of this resolution rule is exactly how the two would come to disagree
    about where an operator's sentinel lives."""
    override = os.environ.get(env_var)
    if override:
        if os.path.isabs(override):
            return override
        anchored = _absolute_against_cwd(override)
        os.environ[env_var] = anchored
        logger.warning(
            "%s is a RELATIVE path (%r) — the bash launcher normally exports an "
            "absolute value; resolving it against the current directory (%s) "
            "and pinning that absolute value into the environment so the "
            "kill-switch resolves the SAME path regardless of any later process "
            "cwd. Set an absolute path to silence this.",
            env_var,
            override,
            anchored,
        )
        return anchored
    return os.path.join(os.path.expanduser("~"), *default_parts)


def _absolute_against_cwd(relative: str) -> str:
    """``_own_pr_ks_absolute`` in Python: ``<cd dir && pwd -P>/<base>`` when the
    parent directory can be entered, else ``<cwd>/<relative>`` — absolute but
    unresolved. The decision is not taken here either way: the classifier
    re-reads the resolved path and treats an unresolvable component as ENGAGED,
    so the fallback can never reopen the switch.

    Neither half may FABRICATE a prefix. ``os.getcwd()`` raises when the
    working directory cannot be read, and that refusal is the behaviour to
    keep: the shell helper used to spell its fallback with an unchecked
    ``pwd -P`` command substitution, which read a FAILED ``pwd -P`` as the
    empty string and produced a ROOT-relative path -- an indeterminate
    sentinel rendered as absent, failing the switch OPEN (agent-review HIGH on
    hstack#1633 round 46). The shell now returns non-zero there, matching this
    side."""
    parent = os.path.dirname(relative) or "."
    base = os.path.basename(relative)
    if os.path.isdir(parent) and os.access(parent, os.X_OK):
        return os.path.join(os.path.realpath(parent), base)
    return os.path.join(os.getcwd(), relative)


# Every sentinel FILE the bash helper honours for the codex executor
# (``_own_pr_killswitch.sh``, ``codex`` branch): ``(scope, override env var,
# default path parts under HOME)``, shared first. ONE table feeds both the
# startup refusal and the per-poll runtime check (``_engaged_disable_sentinel``),
# so a sentinel added to the bash helper has one place to be added here -- and
# the parity test that holds this table to the helper's text is the place it
# gets caught when it is not.
_SENTINEL_FILES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("shared", "OWN_PR_DISABLE_FILE", (".hstack", "own-pr.disabled")),
    ("codex-own", "CODEX_OWN_PR_DISABLE_FILE", (".codex", "codex-own-pr.disabled")),
    ("codex-legacy", "CODEX_OWN_PR_DAEMON_DISABLE_FILE", (".codex", "codex-own-pr-daemon.disabled")),
)


def _unresolvable_component(path: str) -> str | None:
    """The FIRST component of ``path`` (root-down, the final component included)
    that exists as a SYMLINK but does not resolve, or ``None`` when the path is
    genuinely absent — ``_own_pr_ks_blocked_ancestor`` plus the classifier's
    final ``-L`` probe, in Python.

    Called only once ``os.stat(path)`` has raised ENOENT, so every component up
    to the first missing one is known traversable; the walk then has to tell a
    component nobody created (``lexists`` False -> stop: absent) from a link
    whose target is what is missing (``lexists`` True, ``exists`` False -> that
    is the answer). Components BEYOND a genuinely missing one are not inspected:
    nothing can be below it.

    Components are taken AS WRITTEN, never normalised first. ``normpath``
    collapses ``..`` lexically, which is a different question from the one the
    kernel answers: with a dangling symlink before it,
    ``dangling/../own-pr.disabled`` normalises to ``own-pr.disabled``, so
    ``dangling`` was never inspected and the path read as cleanly absent -- while
    the OS returns ENOENT and the Bash classifier fails closed. The two
    executors then disagreed about the SHARED kill switch (agent-review HIGH on
    hstack#1633 round 36). A ``..`` is simply a component the OS resolves during
    traversal; leaving it in place is what keeps this walk equal to that."""
    parts = path.split(os.sep)
    prefix = os.sep if path.startswith(os.sep) else ""
    for part in parts:
        if not part:
            continue
        prefix = os.path.join(prefix, part)
        if os.path.exists(prefix):
            continue
        if os.path.lexists(prefix):
            return prefix
        return None
    return None


def _sentinel_engaged(scope: str, path: str) -> bool:
    """True if THIS sentinel is present OR its presence cannot be POSITIVELY
    determined — FAIL CLOSED (hstack#1471), applied PER PATH.

    ``os.stat`` classifies the outcome so an INACCESSIBLE sentinel is never read as
    "absent" (which would silently REOPEN the switch):

      * the file stats cleanly -> present -> engaged.
      * ``FileNotFoundError`` (clean ENOENT) AND no component of the path is a
        symlink that fails to resolve (``_unresolvable_component``): a path
        component is genuinely MISSING, so the operator's sentinel cannot be
        there. An inaccessible ancestor raises ``EACCES`` / ``ENOTDIR`` (below),
        NOT ENOENT, so ENOENT alone proves the parent chain was traversable up
        to the missing component -> genuinely absent -> switch OPEN.
      * ``FileNotFoundError`` WITH a dangling symlink somewhere on the path (the
        sentinel itself planted as a link, or ``~/.hstack`` a link to a missing
        or unsearchable target): ``os.stat`` follows links, so this is ENOENT
        too — but something WAS created there, and what it points at cannot be
        seen -> FAIL CLOSED, naming the link, exactly as the bash classifier
        answers ``blocked:`` for the same shape (round-10 review HIGH).
      * ANY other ``OSError`` (``EACCES`` / ``ELOOP`` / ``ENOTDIR`` on the sentinel
        OR on an inaccessible / malformed ANCESTOR): the presence CANNOT be
        determined -> FAIL CLOSED (engaged).

    The prior ``os.path.exists`` + ``os.path.isdir(parent)`` shape FAILED OPEN when
    an inaccessible ANCESTOR (e.g. a chmod-000 ``$HOME`` above ``~/.codex``) made
    ``os.path.isdir(parent)`` itself False: the guard was skipped and a
    pre-existing sentinel below that ancestor was treated as absent.

    The doctrine is applied to EACH sentinel separately rather than to the pair,
    so an unreadable SHARED sentinel engages the switch even while the codex-own
    one stats cleanly as absent — the fail-closed answer is a property of the
    file that could not be read, not of the set."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return _dangling_sentinel_engaged(scope, path)
    except OSError as exc:
        logger.warning(
            "Operator kill-switch %s sentinel %s could not be stat'd (%s: %s) — its "
            "presence cannot be determined (an inaccessible or malformed ancestor "
            "makes even a pre-existing sentinel unreadable); FAILING CLOSED "
            "(treating the switch as engaged).",
            scope,
            path,
            type(exc).__name__,
            exc,
        )
        return True
    _warn_non_regular_sentinel(scope, path, st.st_mode)
    return True


def _dangling_sentinel_engaged(scope: str, path: str) -> bool:
    """The ENOENT branch of ``_sentinel_engaged``: False for genuine absence,
    True (logged) when a component of the path is a symlink that does not
    resolve.

    ENOENT through a SYMLINK is not absence. ``os.stat`` follows links, so it
    raises ENOENT both for a path nobody created and for a sentinel (or an
    ancestor such as ``~/.hstack``) that IS there as a link whose target is
    missing or lies below a directory this process may not search — and the
    second is not "the operator planted nothing". The bash classifier
    (``_own_pr_ks_classify`` + ``_own_pr_ks_blocked_ancestor``) already answers
    ``blocked`` for exactly that shape; reading it as clean absence here stopped
    Claude while this daemon polled on (round-10 review HIGH on hstack#1633).
    Extracted from ``_sentinel_engaged`` (round-16 review MEDIUM: size cap)."""
    dangling = _unresolvable_component(path)
    if dangling is None:
        return False
    logger.warning(
        "Operator kill-switch %s sentinel %s presence cannot be determined: "
        "%s is a symlink that does not resolve (dangling, or its target is "
        "below a directory this process may not search); FAILING CLOSED "
        "(treating the switch as engaged).",
        scope,
        path,
        dangling,
    )
    return True


def _warn_non_regular_sentinel(scope: str, path: str, mode: int) -> None:
    """Engaged, and SAID so: the bash classifier fails closed on a directory /
    FIFO / socket at the sentinel path naming its kind, and the two gates must
    read one shared path the same way (round-12 review MEDIUM on hstack#1633).
    ``os.stat`` already succeeded, so this was engaged before too -- silently.
    Extracted from ``_sentinel_engaged`` (round-16 review MEDIUM: size cap)."""
    if stat.S_ISREG(mode):
        return
    logger.warning(
        "Operator kill-switch %s sentinel %s exists as a %s, not a regular "
        "file; its presence cannot be read as the operator's intent, so "
        "FAILING CLOSED (treating the switch as engaged).",
        scope,
        path,
        _object_kind(mode),
    )


def _object_kind(mode: int) -> str:
    """``_own_pr_ks_object_kind`` in Python, for the same diagnostic."""
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISFIFO(mode):
        return "fifo"
    if stat.S_ISSOCK(mode):
        return "socket"
    if stat.S_ISBLK(mode) or stat.S_ISCHR(mode):
        return "device"
    return "non-regular object"
