"""Ownership posture diagnostics shared by watch-set reconciliation."""

from __future__ import annotations

import logging

logger = logging.getLogger("codex_own_pr.daemon")


def _log_owner(normalized_owner_filter: str, all_open_numbers: set[int], owned: set[int]) -> None:
    foreign = sorted(all_open_numbers - owned)
    if owned:
        logger.info(
            "all-open owner-scoped to agent=%s: owning %d/%d open PR(s); "
            "ignoring %d foreign-owner PR(s): %s. hstack#1051.",
            normalized_owner_filter, len(owned), len(all_open_numbers),
            len(foreign), foreign,
        )
    else:
        logger.warning(
            "owner-scoped daemon (agent=%s) owns 0 of %d open PR(s) — "
            "likely misconfigured (no open PR's branch-owner prefix "
            "matches this agent). Foreign-owner PR(s) ignored: %s. "
            "Restart with --all-open (no --owner-scoped) to own EVERY "
            "open PR, or --multi-agent for per-agent coverage. "
            "hstack#1051.",
            normalized_owner_filter, len(all_open_numbers), foreign,
        )


def log_ownership_posture(
    normalized_owner_filter: str, all_open_numbers: set[int],
    owner_matched_open_numbers: set[int], override_open_numbers: set[int],
    discovered_auto_watch: set[int],
) -> None:
    if normalized_owner_filter:
        _log_owner(normalized_owner_filter, all_open_numbers, owner_matched_open_numbers | override_open_numbers)
    else:
        logger.info(
            "all-open universal (not owner-scoped): owning all %d open "
            "non-draft same-repo PR(s) — agent identity does not filter the "
            "watch set; the per-PR writer lease arbitrates writers. "
            "hstack#1051.",
            len(discovered_auto_watch),
        )
