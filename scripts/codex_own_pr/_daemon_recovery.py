"""State-recovery helpers for the codex own-pr daemon.

Extracted from ``daemon.py`` so the orchestration loop stays readable.
``PRDaemon._recover_block_anchor_if_missing`` is a thin wrapper over
``recover_block_anchor_if_missing`` here.

Both the ``utc_now_iso`` callable AND the ``latest_escalation_comment``
callable are injected by the daemon module so the test suite can
monkeypatch ``daemon_module._utc_now_iso`` and
``daemon_module.latest_escalation_comment`` and have the patches flow
through to the recovery path. A direct ``from codex_own_pr.snapshots
import latest_escalation_comment`` import would bind the name once at
module load time and bypass any later patch on the daemon-module
binding (hstack#377 round-1 review MEDIUM, deferred to #380).
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from codex_own_pr.snapshots import PRSnapshot
from codex_own_pr.state import PRState, write_pr_state

logger = logging.getLogger("codex_own_pr.daemon")


def _looks_like_legacy_synthetic_anchor(anchor: str) -> bool:
    """Heuristic for pre-flag synthetic anchors from older daemon state.

    Before PR #383 added ``blocked_comment_anchor_is_synthetic``, the
    fallback anchor came from ``datetime.now(tz=UTC).isoformat()``,
    which serializes as ``...+00:00``. GitHub escalation timestamps
    arrive as ``...Z``. That shape difference lets recovery upgrade
    legacy stuck state from the old daemon without moving a known-real
    anchor backwards when a lagging snapshot only exposes an older
    escalation.
    """
    return bool(anchor) and not anchor.endswith("Z")


def _anchor_newer_than_floor(state: PRState) -> bool:
    """Return True when the stored anchor is set and strictly newer than the pre-run floor."""
    return bool(
        state.blocked_comment_published_at
        and (
            not state.blocked_comment_floor_published_at
            or state.blocked_comment_published_at
            > state.blocked_comment_floor_published_at
        )
    )


def _should_upgrade_to_visible_real_escalation(
    state: PRState, latest: tuple[str, str] | None
) -> bool:
    """Return True when a visible real escalation should replace the stored anchor."""
    real_escalation_newer_than_floor = latest is not None and (
        not state.blocked_comment_floor_published_at
        or latest[0] > state.blocked_comment_floor_published_at
    )
    anchor_missing_or_not_newer_than_floor = (
        not state.blocked_comment_published_at
        or (
            state.blocked_comment_floor_published_at
            and state.blocked_comment_published_at
            <= state.blocked_comment_floor_published_at
        )
    )
    anchor_is_synthetic = (
        state.blocked_comment_anchor_is_synthetic
        or _looks_like_legacy_synthetic_anchor(state.blocked_comment_published_at)
    )
    return bool(
        real_escalation_newer_than_floor
        and (
            anchor_is_synthetic
            or anchor_missing_or_not_newer_than_floor
        )
    )


def _upgrade_anchor_to_real_escalation(
    state_dir: str, pr_number: int, state: PRState, latest_published_at: str
) -> None:
    """Move the anchor onto the live real-escalation timestamp and persist it."""
    if state.blocked_comment_published_at == latest_published_at:
        state.blocked_comment_anchor_is_synthetic = False
        write_pr_state(state_dir, pr_number, state)
        return
    previous_anchor = state.blocked_comment_published_at or "<empty>"
    state.blocked_comment_published_at = latest_published_at
    state.blocked_comment_anchor_is_synthetic = False
    write_pr_state(state_dir, pr_number, state)
    logger.warning(
        "Upgraded block anchor for PR #%d from %s to the live "
        "real-escalation timestamp %s. The previous anchor was "
        "either empty or a synthetic ``utc_now_iso()`` value "
        "set by ``_on_child_completed`` while indexing was "
        "still catching up; keeping it would have hidden any "
        "operator reply posted between escalation-time and "
        "synthetic-anchor-time from "
        "``has_external_response_after`` (hstack#346 / #372).",
        pr_number,
        previous_anchor,
        latest_published_at,
    )


def _set_synthetic_recovery_anchor(
    state_dir: str, pr_number: int, state: PRState, utc_now_iso: Callable[[], str]
) -> None:
    """Anchor the block at the recovery time (synthetic) and persist it."""
    state.blocked_comment_published_at = utc_now_iso()
    state.blocked_comment_anchor_is_synthetic = True
    write_pr_state(state_dir, pr_number, state)
    logger.warning(
        "Recovered invalid block anchor for PR #%d with a local "
        "recovery timestamp %s: state "
        "had blocked_on_user_decision=True with an anchor that "
        "was empty or not newer than the pre-run escalation floor "
        "%s, and the live PR thread has no newer USER DECISION "
        "REQUIRED comment to anchor against yet. Keeping the PR "
        "blocked until a fresh external response arrives after the "
        "recovery time, rather than reusing a stale escalation or "
        "resuming autonomously before comment indexing catches up "
        "(hstack#346 / #372 — synthetic anchor will be upgraded to "
        "the real escalation timestamp once it indexes).",
        pr_number,
        state.blocked_comment_published_at,
        state.blocked_comment_floor_published_at or "<empty>",
    )


def recover_block_anchor_if_missing(
    state_dir: str,
    pr_number: int,
    snapshot: PRSnapshot,
    state: PRState,
    utc_now_iso: Callable[[], str],
    latest_escalation_comment: Callable[[PRSnapshot], tuple[str, str] | None],
) -> None:
    """Repair a blocked user-decision state whose anchor is invalid.

    A daemon that records ``blocked_on_user_decision=True`` with an
    empty ``blocked_comment_published_at`` cannot ever unblock via
    ``has_external_response_after`` (the live-thread reply-detector
    needs an anchor timestamp to compare against). hstack#346:
    live QTP usage on 2026-04-28 produced exactly this state on
    PR #1693 — operator answered ``USER DECISION REQUIRED:``
    in-thread, daemon kept logging ``Skipping PR #1693: blocked``.

    ``blocked_comment_floor_published_at`` is the latest escalation
    already visible BEFORE the blocked run started. A valid anchor
    for the current blocked run must therefore be STRICTLY newer
    than that floor; otherwise an older escalation plus an older
    owner reply can incorrectly unblock a fresh blocked run before
    the new escalation comment finishes indexing.

    Recovery paths, in order:

    1. If a NON-synthetic anchor is already newer than the floor,
       keep it unchanged. Legacy synthetic anchors from the pre-flag
       daemon still need the ``+00:00`` shape heuristic below, so
       only real anchors take this early return. A valid real anchor
       is already safe for reply detection, and replacing it with a
       later visible escalation can hide a legitimate reply that
       arrived after the stored anchor but before the newer
       escalation comment.
    2. If the live snapshot's latest ``USER DECISION REQUIRED:``
       comment exists AND is newer than the floor, set the anchor to
       that timestamp. The normal external-response check then fires
       next cycle.
    3. Otherwise set the anchor to "now" (the time of recovery).
       This preserves the user-decision block without reusing any
       historical escalation/reply pair and without resuming
       autonomously before the current escalation comment indexes.

    Mutates ``state`` in place and persists it. Idempotent: a
    no-op when ``state`` is consistent (not blocked, or blocked with
    an anchor newer than the floor).
    """
    if not state.blocked_on_user_decision:
        return
    if (
        not state.blocked_comment_anchor_is_synthetic
        and not _looks_like_legacy_synthetic_anchor(state.blocked_comment_published_at)
        and _anchor_newer_than_floor(state)
    ):
        return
    # Look for the real escalation comment FIRST, but only rewrite the
    # anchor when the state explicitly says the current anchor is
    # synthetic. A newer timestamp can also be a REAL escalation that a
    # fresher earlier poll already observed; blindly moving such an
    # anchor backwards to an older visible escalation would re-enable
    # stale-reply reuse (review HIGH on PR #383).
    latest = latest_escalation_comment(snapshot)
    if latest is not None and _should_upgrade_to_visible_real_escalation(state, latest):
        _upgrade_anchor_to_real_escalation(state_dir, pr_number, state, latest[0])
        return
    if _anchor_newer_than_floor(state):
        # Synthetic anchor is still in effect. Keep it so a stale
        # historical reply cannot unblock; recovery on a later cycle
        # will upgrade it once the real escalation indexes.
        return
    _set_synthetic_recovery_anchor(state_dir, pr_number, state, utc_now_iso)
