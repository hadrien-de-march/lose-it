"""Required-check probing and check-blocker labels for daemon status (split out of _cli_status, which
re-exports these names; #1489).
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from types import ModuleType

from codex_own_pr._gh_cli import gh_executable
from codex_own_pr._medium_deferral import MediumDeferral, detect_medium_deferral
from codex_own_pr.daemon import (
    BLOCKER_CHECKS,
    BLOCKER_DAEMON,
    BLOCKER_MERGE_STATE,
    BLOCKER_REVIEW,
)

logger = logging.getLogger("codex_own_pr.cli")


def _cli() -> ModuleType:
    """Return the loaded ``codex_own_pr.cli`` module for late-bound lookups.

    Helpers in this module call patched names through the cli namespace
    (e.g. ``_cli().fetch_snapshot(pr)``) so ``monkeypatch.setattr(
    cli_module, "fetch_snapshot", …)`` continues to override them.
    Direct imports here would bypass the patches — keep the
    indirection.
    """
    return sys.modules["codex_own_pr.cli"]


def _fetch_required_check_names(
    pr_number: int,
) -> tuple[set[str] | None, str]:
    """Return ``(names, cause)`` for a PR's required-check probe.

    On success, ``names`` is the set of required-check names and
    ``cause`` is the empty string. On degradation, ``names`` is
    ``None`` and ``cause`` is a short human description of the
    failure mode (gh missing, timeout, rc + stderr head, parse
    error, payload shape mismatch) suitable for inclusion in the
    operator-facing footer entry. hstack#351 round-10 redesign
    (option C): callers render probe degradation in a separate
    ``STATUS INCOMPLETE`` section rather than as a synthetic
    ``BLOCKER_DAEMON`` entry — keeps the blocker taxonomy
    accurate to GitHub-merge semantics while still surfacing
    incomplete-information cases to operators.

    Branch-protection-required checks are a SUBSET of
    ``snapshot.checks`` (which also includes optional/advisory
    jobs). The status command needs the required subset to filter
    ``snapshot.checks`` so only required failures surface under
    CHECKS BLOCKED (hstack#351 round-3 MEDIUM).
    """
    cmd = [gh_executable(), "pr", "checks", str(pr_number), "--required", "--json", "name"]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except FileNotFoundError:
        return _required_probe_degraded(
            pr_number,
            "'gh' is not on PATH",
            "cli status footer will list this PR under STATUS INCOMPLETE rather "
            "than infer a checks-class result.",
        )
    except subprocess.TimeoutExpired:
        return _required_probe_degraded(
            pr_number,
            "'gh pr checks --required' timed out after 10s",
            "likely network/auth issue — inspect 'gh auth status'.",
        )
    return _parse_required_checks(pr_number, result)


def _required_probe_degraded(pr_number: int, cause: str, consequence: str) -> tuple[None, str]:
    """Log one required-check probe degradation and return ``(None, cause)``."""
    logger.warning(
        "Required-check probe degraded for PR #%d: %s; " + consequence,
        pr_number,
        cause,
    )
    return None, cause


def _parse_required_checks(pr_number: int, result: subprocess.CompletedProcess[str]) -> tuple[set[str] | None, str]:
    # ``gh pr checks --required`` uses exit code as a TRI-STATE
    # signal alongside the JSON output:
    #   0 — all required checks passed
    #   1 — at least one required check failed/cancelled/etc.
    #   8 — at least one required check is pending
    #   other — actual probe failure (auth, network, repo not
    #           found, gh missing, etc.)
    # Per round-7 + round-8 review, an rc-allowlist invited the
    # next reviewer to find another documented rc that emits
    # valid JSON (the rc set keeps growing). Per Step-Back
    # Discipline, the SIGNAL axis is parse-success (round-9
    # redesign): parse the JSON when present and accept whenever
    # parse succeeds, since rcs that carry a real failure mode
    # (auth/network/repo-not-found/gh-missing) all emit empty
    # stdout — tested by the empty-stdout-with-nonzero-rc guard
    # below.
    stripped_stdout = result.stdout.strip()
    if not stripped_stdout and result.returncode != 0:
        return _required_probe_degraded(
            pr_number,
            f"'gh pr checks --required' exited rc={result.returncode} "
            f"with empty stdout; stderr={result.stderr.strip()!r}",
            "cli status footer will list this PR under STATUS INCOMPLETE rather "
            "than infer an empty required-check set (which would "
            "silently suppress every checks blocker).",
        )
    try:
        parsed = json.loads(stripped_stdout or "[]")
    except json.JSONDecodeError as exc:
        return _required_probe_degraded(
            pr_number,
            f"'gh pr checks --required' exited rc={result.returncode} "
            f"with unparsable JSON ({exc}); stdout head="
            f"{result.stdout[:200]!r}",
            "cli status footer will list this PR under STATUS INCOMPLETE.",
        )
    if not isinstance(parsed, list):
        return _required_probe_degraded(
            pr_number,
            f"'gh pr checks --required' returned non-list JSON "
            f"(type={type(parsed).__name__}, rc={result.returncode})",
            "cli status footer will list this PR under STATUS INCOMPLETE.",
        )
    return _required_names_from_entries(pr_number, parsed)


def _required_names_from_entries(pr_number: int, parsed: list[object]) -> tuple[set[str] | None, str]:
    # Strict parse: ANY malformed entry (non-dict, missing/empty
    # name, wrong type) signals the response shape we expected has
    # drifted, so the partial set we'd otherwise return would
    # silently suppress real required-check failures (caller treats
    # ``set()`` as "no required checks at all"). hstack#351 round-5
    # MEDIUM 2.
    names: set[str] = set()
    for index, entry in enumerate(parsed):
        if not isinstance(entry, dict):
            return _required_probe_degraded(
                pr_number,
                f"entry {index} in 'gh pr checks --required' response "
                f"is not a dict (type={type(entry).__name__})",
                "cli status footer will list this PR under STATUS "
                "INCOMPLETE rather than risk a partial required-set.",
            )
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            return _required_probe_degraded(
                pr_number,
                f"entry {index} in 'gh pr checks --required' response "
                f"is missing a non-empty 'name' (got {name!r})",
                "cli status footer will list this PR under STATUS INCOMPLETE.",
            )
        names.add(name)
    return names, ""


def _blocker_label(
    blocker_class: str,
    snapshot: object,
    state: object,
    reason: str,
    required_check_names: set[str] | None = None,
) -> str:
    """Render a one-line label for a per-class blocker entry.

    Each blocker class needs a different short label so the operator
    can tell the PRs apart in the footer without clicking through:
    review surfaces ``CHANGES_REQUESTED`` (or whatever GitHub
    reported), checks names the offending check + status, merge_state
    surfaces the GitHub mergeability status, daemon surfaces the
    internal reason. Fail-soft: missing fields render as ``unknown``
    so the footer never raises while iterating.

    ``required_check_names`` mirrors the parameter on
    ``classify_pr_blockers``: when provided, the checks branch only
    surfaces checks whose name is in the set. ``None`` falls back to
    listing every check (matches the classifier's fallback). hstack#351
    round-3 MEDIUM.
    """
    if blocker_class == BLOCKER_REVIEW:
        decision = ""
        if snapshot is not None and hasattr(snapshot, "review_decision"):
            decision = getattr(snapshot, "review_decision", "") or ""
        return f"reviewDecision={decision or 'unknown'}"
    if blocker_class == BLOCKER_CHECKS:
        return _checks_blocker_label(snapshot, required_check_names)
    if blocker_class == BLOCKER_MERGE_STATE:
        merge_state = ""
        if snapshot is not None and hasattr(snapshot, "merge_state_status"):
            merge_state = (
                getattr(snapshot, "merge_state_status", "") or ""
            ).upper()
        return f"merge_state={merge_state or 'unknown'}"
    if blocker_class == BLOCKER_DAEMON:
        return f"daemon-local: {reason or 'unknown'}"
    return reason or "unknown"


_PENDING_CHECK_STATUSES = {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"}


_FAILING_CHECK_CONCLUSIONS = {
    "FAILURE",
    "TIMED_OUT",
    "CANCELLED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "STALE",
    "ERROR",
}


def _checks_blocker_label(snapshot: object, required_check_names: set[str] | None) -> str:
    medium_deferral = detect_medium_deferral(snapshot)
    if snapshot is None or not hasattr(snapshot, "checks"):
        return "checks unavailable (snapshot missing)"
    pending: list[str] = []
    failing: list[str] = []
    checks_attr = getattr(snapshot, "checks", []) or []
    for check in checks_attr:
        if not isinstance(check, dict):
            continue
        name = check.get("name") or "<unnamed>"
        if (
            required_check_names is not None
            and name not in required_check_names
        ):
            continue
        _bucket_check(check, name, medium_deferral, pending, failing)
    parts: list[str] = []
    if failing:
        parts.append("failing=" + ",".join(failing))
    if pending:
        parts.append("pending=" + ",".join(pending))
    return " ".join(parts) if parts else "no offending checks (state stale?)"


def _bucket_check(
    check: dict[str, str], name: str, medium_deferral: MediumDeferral | None, pending: list[str], failing: list[str]
) -> None:
    """Append one required check to ``pending`` or ``failing`` (or neither when it is green)."""
    status = (check.get("status") or "").upper()
    conclusion = (check.get("conclusion") or "").upper()
    if (
        name in {"Agent PR Review", "agent-review"}
        and medium_deferral is not None
        and status == "COMPLETED"
        and conclusion == "FAILURE"
    ):
        failing.append(
            "review=medium_only_deferred "
            f"followup=#{medium_deferral.followup_pr}"
        )
        return
    if status in _PENDING_CHECK_STATUSES:
        pending.append(f"{name}({status.lower()})")
    elif status == "COMPLETED" and conclusion in {"PENDING", "EXPECTED"}:
        # StatusContext (legacy commit statuses) — actual
        # GitHub state lives in ``conclusion``. hstack#351
        # round-2 MEDIUM.
        pending.append(f"{name}({conclusion.lower()})")
    elif status == "COMPLETED" and conclusion in _FAILING_CHECK_CONCLUSIONS:
        failing.append(f"{name}({conclusion.lower()})")
