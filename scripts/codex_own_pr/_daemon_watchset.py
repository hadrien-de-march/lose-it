"""Watch-set reconciliation helpers for the codex own-pr daemon.

Extracted from ``daemon.py`` so the orchestration loop stays readable.
The PRDaemon-method counterparts (``_collect_watch_refs`` and
``_enumerate_watch_set``) stay in ``daemon.py`` because the test suite
monkeypatches ``daemon_module.read_watch_refs`` and
``daemon_module.read_excluded_watch_refs`` — the patches must
intercept the lookups through daemon's globals.

The pieces in THIS module are pure-helpers without any monkeypatched-
binding requirement: the ``gh pr list`` subprocess call (patches via
``subprocess.run`` flow through because ``subprocess`` is a module
singleton) and the per-PR cleanup loop.
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from codex_own_pr._gh_cli import gh_executable
from codex_own_pr._ultramerge_payload import labeled_number, parse_result, same_owner
from codex_own_pr._watchset_logging import log_ownership_posture
from codex_own_pr.state import (
    delete_pr_state,
    followup_parent_pr_number_from_head_ref,
    normalize_agent_identity,
    reconcile_foreign_ultramerge_watch_refs,
    reconcile_owned_ultramerge_watch_refs,
    remove_watch_refs,
    resolve_head_ref_owner_identity,
)

logger = logging.getLogger("codex_own_pr.daemon")
OWNER_SCOPED_ALL_OPEN_ENV_VAR = "OWN_PR_DAEMON_OWNER_SCOPED_ALL_OPEN"


def _query_ultramerge(
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]],
) -> list[object] | None:
    cmd = [
        gh_executable(), "pr", "list",
        "--state", "open",
        "--json", "number,labels,headRefName",
        "--limit", "1000",
    ]
    try:
        result = run_subprocess(
            cmd, capture_output=True, text=True, check=False, timeout=30,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError) as exc:
        logger.warning(
            "register_ultramerge_overrides: gh pr list failed (%s); "
            "skipping ultramerge auto-registration this poll",
            exc,
        )
        return None
    if result.returncode != 0:
        logger.warning(
            "register_ultramerge_overrides: gh pr list exited rc=%d (%s); "
            "skipping ultramerge auto-registration this poll",
            result.returncode, (result.stderr or "").strip()[:200],
        )
        return None
    return parse_result(result, cmd)


def _reconcile_foreign(state_dir: str, foreign_labeled: list[int]) -> None:
    foreign_sorted = sorted(set(foreign_labeled))
    if foreign_sorted:
        _, legacy_untrusted, trusted_overrides = (
            reconcile_foreign_ultramerge_watch_refs(
                state_dir, foreign_sorted
            )
        )
        for pr_number in legacy_untrusted:
            logger.warning(
                "legacy_ultramerge_override_cleanup pr=%d "
                "reason=missing_trusted_provenance "
                "action=remove_watch_and_override_keep_excluded "
                "operator_action=daemon_watch_add_or_supervisor_reassign",
                pr_number,
            )
        for pr_number in trusted_overrides:
            logger.info(
                "cross_agent_trusted_override_preserved pr=%d "
                "source=watch_override_provenance",
                pr_number,
            )


def _reconcile_owned(state_dir: str, labeled: list[int]) -> list[int]:
    if not labeled:
        return []
    labeled_sorted = sorted(set(labeled))
    # Auto-watch only same-owner PRs. ``ultramerge`` is a velocity policy,
    # never cross-agent authorization. Existing explicit overrides retain their
    # provenance; this auto-registration path never manufactures one.
    newly_observed, _ = reconcile_owned_ultramerge_watch_refs(
        state_dir, labeled_sorted
    )
    if newly_observed:
        logger.info(
            "register_ultramerge_overrides: registered ultramerge-labeled "
            "same-owner PR(s) %s into watch_refs (ultramerge is not a "
            "cross-agent authorization override)",
            newly_observed,
        )
    return labeled_sorted


def register_ultramerge_overrides(
    state_dir: str,
    *,
    repo_root: str,
    daemon_agent: str,
    owner_scoped: bool = True,
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[int]:
    """Auto-watch same-owner open PRs carrying ``ultramerge``.

    The historical function name is retained for API compatibility, but the
    label is not an ownership override. For owner-scoped daemons, each
    candidate's ``headRefName`` must resolve to the daemon's normalized
    identity before any automatic watch state is added. Foreign or unresolved
    candidates log ``cross_agent_pr_skip``. Explicit manual or supervisor
    assignments survive; unprovenanced legacy overrides fail closed and remain
    excluded. Universal daemons retain their explicit all-owner contract, but
    still never manufacture an override entry or provenance.

    Returns the sorted same-owner ultramerge PR numbers observed this poll.

    Best-effort: a ``gh`` transport error logs a warning and returns
    an empty list rather than crashing the poll loop. State-file write errors
    are NOT swallowed: they propagate so the daemon surfaces a
    genuinely broken state dir loudly (hstack#819 round-1 MEDIUM).
    """
    daemon_owner = normalize_agent_identity(daemon_agent)
    if owner_scoped and not daemon_owner:
        logger.warning(
            "register_ultramerge_overrides: daemon owner identity is empty; "
            "skipping ultramerge auto-registration this poll"
        )
        return []
    prs = _query_ultramerge(run_subprocess)
    if prs is None:
        return []
    labeled: list[int] = []
    foreign_labeled: list[int] = []
    for pr in prs:
        number = labeled_number(pr)
        if number is None:
            continue
        matches = same_owner(pr, number, repo_root, daemon_owner, owner_scoped, resolve_head_ref_owner_identity)
        (labeled if matches else foreign_labeled).append(number)
    _reconcile_foreign(state_dir, foreign_labeled)
    return _reconcile_owned(state_dir, labeled)


class GhEnumerationTransientError(RuntimeError):
    """``gh pr list`` failed at the subprocess transport layer (rate
    limit, network blip, GitHub down). Distinct from a parsing /
    schema-shape failure so the daemon's run-loop fallback path can
    swallow only TRANSIENT errors and keep operating on the persisted
    watch set, while structural / schema-changed enumeration breakage
    still propagates and surfaces as a HARD failure (hstack#387 round-1
    review MEDIUM)."""


def gh_open_pr_list() -> list[dict[str, Any]]:
    """Run the ``gh pr list`` query that drives ``--all-open`` watch
    discovery. Fails LOUDLY on non-zero exit / unparseable output so
    the daemon never proceeds with a stale or partial watch set.

    Two distinct failure classes:
      * ``GhEnumerationTransientError`` — gh subprocess returned
        non-zero (rate limit / network / GitHub down). Caller MAY
        fall back to the persisted watch set for one cycle.
      * ``RuntimeError`` (plain) — JSON / schema-shape failure.
        Caller MUST propagate; this is a structural breakage that
        cannot be recovered from by retrying with the same command.
    """
    command = [
        gh_executable(), "pr", "list",
        "--state", "open",
        "--json", "number,headRefName,isCrossRepository,isDraft",
        "--limit", "1000",
    ]
    command_text = " ".join(command)
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise GhEnumerationTransientError(
            "Failed to enumerate open PRs for own-pr daemon all-open mode; "
            f"command={command_text!r}; refusing to continue with a stale "
            f"or partial watch set. stderr={(exc.stderr or '')!r}"
        ) from exc
    try:
        parsed: list[dict[str, Any]] = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            "Failed to parse open PR enumeration for own-pr daemon all-open mode; "
            f"command={command_text!r}; stdout={result.stdout!r}"
        ) from exc
    return parsed


@dataclass
class _OpenRefs:
    all_open: set[int] = field(default_factory=set)
    owner_matched: set[int] = field(default_factory=set)
    overrides: set[int] = field(default_factory=set)
    discovered: set[int] = field(default_factory=set)


def _matches_owner(pr: dict[str, Any], repo_root: str | None, normalized_owner_filter: str) -> bool:
    head_ref = str(pr["headRefName"] or "")
    owner = resolve_head_ref_owner_identity(head_ref, repo_root=repo_root)
    if owner is None and followup_parent_pr_number_from_head_ref(head_ref) is not None:
        raise GhEnumerationTransientError(
            "Failed to resolve owner for follow-up PR during "
            "owner-scoped own-pr daemon all-open reconciliation; "
            f"head_ref={head_ref!r}; owner_filter={normalized_owner_filter!r}"
        )
    return owner == normalized_owner_filter


def _collect_open_refs(
    open_prs: list[dict[str, Any]], repo_root: str | None,
    normalized_owner_filter: str, normalized_override_refs: set[int],
) -> _OpenRefs:
    refs = _OpenRefs()
    try:
        for pr in open_prs:
            number = int(pr["number"])
            refs.all_open.add(number)
            if normalized_owner_filter:
                if number in normalized_override_refs:
                    refs.overrides.add(number)
                    continue
                if not _matches_owner(pr, repo_root, normalized_owner_filter):
                    continue
                refs.owner_matched.add(number)
            if pr.get("isCrossRepository") or pr.get("isDraft"):
                continue
            refs.discovered.add(number)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(
            "Failed to parse open PR enumeration for own-pr daemon all-open mode; "
            "expected each entry to expose integer-like 'number', "
            "'headRefName', 'isCrossRepository', and 'isDraft' fields; "
            f"payload={open_prs!r}"
        ) from exc
    return refs


def reconcile_all_open(
    persisted: set[int],
    excluded: set[int],
    *,
    repo_root: str | None = None,
    owner_filter: str | None = None,
    override_refs: set[int] | None = None,
) -> set[int]:
    """Reconcile ``persisted`` watch refs against the live open-PR
    list under ``--all-open`` (hstack#290).

    Reconciliation rule:
    - Persisted ref ∈ all_open_numbers → KEEP (alive, including
      pinned drafts/cross-repo). Under owner-scoped filtering, keep
      persisted foreign-owner refs only when they also appear in the
      manual override set from ``daemon watch add`` / explicit attach.
    - Persisted ref ∉ all_open_numbers → DROP (closed/merged
      carryover from a prior cycle).
    - Newly-discovered ref ∈ discovered_auto_watch (open,
      non-draft, same-repo, owner-matched when scoped) → ADD.
    - Excluded refs (manual ``watch remove`` / max-runs
      retirement) are removed last.
    """
    open_prs = gh_open_pr_list()
    normalized_owner_filter = normalize_agent_identity(owner_filter or "")
    normalized_override_refs = {int(ref) for ref in (override_refs or set())}
    if normalized_owner_filter and not repo_root:
        raise RuntimeError(
            "Failed to reconcile owner-scoped own-pr daemon all-open mode: "
            "repo_root is required when owner_filter is set"
        )
    refs = _collect_open_refs(open_prs, repo_root, normalized_owner_filter, normalized_override_refs)
    persisted_open_numbers = (refs.owner_matched | refs.overrides) if normalized_owner_filter else refs.all_open
    log_ownership_posture(
        normalized_owner_filter, refs.all_open, refs.owner_matched, refs.overrides, refs.discovered,
    )
    return ((persisted & persisted_open_numbers) | refs.discovered) - excluded


def retire_stale_persisted_refs(state_dir: str, stale_sorted: list[int]) -> None:
    """Drop closed/merged carryover refs from the persisted watch state.

    Per-PR ordering: delete the on-disk state file FIRST, then remove
    from watch_refs only if the delete succeeded. Bulk
    ``remove_watch_refs`` followed by per-PR delete (the round-2
    review MEDIUM) leaves an orphaned ``pr_*.json`` on disk forever
    if any single delete raises OSError, because the PR is already
    gone from watch_refs and the next pass won't re-enter this
    cleanup loop.
    """
    logger.info(
        "Retiring %d stale persisted PR ref(s) from watch state "
        "(no longer in live open set): %s",
        len(stale_sorted), stale_sorted,
    )
    successfully_cleaned: list[int] = []
    for pr_number in stale_sorted:
        try:
            delete_pr_state(state_dir, pr_number)
        except OSError as exc:
            logger.warning(
                "Failed to delete stale per-PR state for #%d "
                "(will retry on next cycle): %s",
                pr_number, exc,
            )
            continue
        successfully_cleaned.append(pr_number)
    if successfully_cleaned:
        remove_watch_refs(state_dir, successfully_cleaned)
