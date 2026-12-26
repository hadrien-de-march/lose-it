# Source part of ``_daemon_orchestrate_defer``: the parent follow-up lease, the deferral pickup claim, and
# ensure_single_tracking_issue.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import os
from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from codex_own_pr.pr_writer_lease import (
    LEASE_PR_ENV,
    LEASE_TOKEN_ENV,
    LeaseConflict,
    LeaseNotOwned,
    acquire_lease,
    format_holder,
    release_lease,
    validate_lease,
)

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_bodies import (
        OrchestrateDeferError,
        _deferral_claim,
        _FollowupClaimHeld,
        _LeaseHandle,
    )
    from codex_own_pr._daemon_defer_modes import OrchestrationMode
    from codex_own_pr._daemon_defer_tracker_identity import _still_this_deferrals_tracker_reason
    from codex_own_pr._daemon_defer_tracker_search import _existing_open_issue_by_source_sha, _reuse_open_title_match
    from codex_own_pr._daemon_orchestrate_defer import _create_or_reuse_after_failure, _refresh_tracking_issue, logger

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


def _acquire_parent_followup_claim(
    *, parent_pr: int, repo_root: str, mode: OrchestrationMode
) -> _LeaseHandle | None:
    if _inherited_parent_lease_is_valid(parent_pr=parent_pr, repo_root=repo_root):
        return None

    try:
        lease = acquire_lease(
            repo_root=repo_root,
            pr_number=parent_pr,
            owner=os.environ.get("OWN_PR_DAEMON_AGENT", ""),
            engine=os.environ.get("OWN_PR_DAEMON_ENGINE", "") or "codex",
            holder_kind="followup-deferral-claim",
            command=f"ensure_single_tracking_issue mode={mode}",
            owner_pid=os.getpid(),
        )
        return cast(_LeaseHandle, lease)
    except LeaseConflict as exc:
        raise _FollowupClaimHeld(format_holder(exc.metadata)) from exc
    except (OSError, TimeoutError) as exc:
        raise OrchestrateDeferError(
            f"failed to acquire parent follow-up claim for PR #{parent_pr}: {exc}"
        ) from exc


def _inherited_parent_lease_is_valid(*, parent_pr: int, repo_root: str) -> bool:
    """Whether this process already holds the parent PR writer lease through its inherited token."""
    token = os.environ.get(LEASE_TOKEN_ENV, "").strip()
    lease_pr = os.environ.get(LEASE_PR_ENV, "").strip()
    if token and (not lease_pr or lease_pr == str(parent_pr)):
        try:
            validate_lease(
                repo_root=repo_root,
                pr_number=parent_pr,
                token=token,
            )
            return True
        except LeaseNotOwned:
            logger.info(
                "orchestrate-defer: inherited parent lease token for "
                "PR #%d is not valid; acquiring a fresh follow-up claim",
                parent_pr,
            )
    return False


def _acquire_deferral_pickup_claim(
    *, repo: str, parent_pr: int, current_head: str
) -> str:
    """Take the ``(repo, parent PR, Source SHA)`` claim, returning its token.

    The SAME claim ``check_deferral_duplicate.py`` takes, so the daemon and an
    agent session are now serialised against each other rather than each
    holding a mutex the other cannot see.

    Raises ``_FollowupClaimHeld`` when another producer holds it — the caller
    already logs that and skips the poll cycle, which is the correct answer
    here too: the other producer is about to publish the tracker, and the next
    cycle will find it by title and reuse it.
    """
    claim = _deferral_claim()
    try:
        won, detail = claim.acquire(repo, parent_pr, current_head)
    except claim.ClaimStoreError as exc:
        raise OrchestrateDeferError(
            f"could not arbitrate the deferral pickup claim for {repo} PR #{parent_pr} "
            f"at {current_head}: {exc}"
        ) from exc
    if not won:
        raise _FollowupClaimHeld(f"deferral pickup claim: {detail}")
    return detail


def _release_deferral_pickup_claim(
    *, repo: str, parent_pr: int, current_head: str, token: str
) -> None:
    """Drop the pickup claim. Never fatal: the tracker already exists.

    Not fatal is not the same as not worth SAYING. ``release`` answers False
    when this token no longer owns the claim, which means the claim was taken
    over while this session held it -- the mutual exclusion the claim exists to
    provide was not in force for part of the critical section. Discarding that
    boolean hid exactly that (agent-review MEDIUM on hstack#1690), and it is
    the one outcome an operator reading the log needs to be able to correlate
    with a duplicate tracker.
    """
    claim = _deferral_claim()
    try:
        if not claim.release(repo, parent_pr, current_head, token):
            logger.warning(
                "orchestrate-defer: PR #%d in %s — the deferral pickup claim at %s was "
                "NOT ours to release; a peer took it over while this session held it, so "
                "the two producers were not mutually excluded for part of the filing. "
                "Check for a duplicate tracker on this head.",
                parent_pr, repo, current_head,
            )
    except claim.ClaimStoreError as exc:
        # ``repo`` too: PR numbers are repository-local, so without it this
        # caught failure cannot be tied to the consumer it happened in -- the
        # neighbouring token-mismatch warning above already names it
        # (agent-review MEDIUM on #1693).
        logger.warning(
            "orchestrate-defer: PR #%d in %s — failed to release the deferral pickup "
            "claim at %s cleanly (%s); it expires on its own TTL",
            parent_pr, repo, current_head, exc,
        )


def ensure_single_tracking_issue(
    *, parent_pr: int, mode: OrchestrationMode, repo: str, repo_root: str, title: str, issue_body: str,
    current_head: str, create_issue: Callable[[], int], resolve: Callable[[], int] | None = None,
) -> int | None:
    """Return the existing or newly-created tracking-issue number.

    ``resolve``, when given, replaces the per-parent lookup-or-create INSIDE both claims: the theme
    mode's section append (theme-medium-trackers PR 4). ``None`` keeps the per-parent path unchanged.

    The search+create sequence is atomic across executors because it
    runs under the parent PR writer lease. If another handler already
    owns the parent claim, return ``None`` so the caller can skip this
    poll cycle without opening a duplicate or spawning a parent LLM.

    It ALSO runs under the ``(repo, parent PR, Source SHA)`` deferral pickup
    claim (``deferral_claim``) — the same one an agent session takes through
    ``check_deferral_duplicate.py``. The writer lease excludes another DAEMON
    handler on this PR; it cannot exclude an agent, and until this claim was
    added the mutual exclusion between the two producers was voluntary. It held
    only for whoever chose to run the script, which is how lose-it
    #7073 (daemon) and #7074 (agent) were filed for the same parent, the same
    Source SHA and the same finding 25 seconds apart.

    An OPEN title match is reused, but its body is FIRST rewritten to
    ``issue_body`` (the current findings) AND a follow-up PR is re-triggered
    via a ``deferred-medium`` comment — a reused OPEN issue may have been filed by
    an earlier, different-SHA attempt, so reusing it without refreshing
    would cross-link the current head to stale findings, and re-adding the
    already-present label fires no ``labeled`` event so no real-fix run is
    scheduled (hstack#1104 round-3 HIGH; see ``_refresh_tracking_issue``). A
    CLOSED-only title match is NOT reused (it is a resolved tracker); the
    caller files a fresh issue for the current findings — see
    ``_existing_open_issue_by_title``. Idempotency for the SAME live
    deferral holds: a retry that finds THIS deferral's own OPEN issue
    reuses it (and re-refreshes the body to the same content + re-triggers)
    rather than creating a duplicate.
    """
    release_token = ""
    pickup_token = ""
    try:
        acquired = _acquire_parent_followup_claim(parent_pr=parent_pr, repo_root=repo_root, mode=mode)
        if acquired is not None:
            release_token = acquired.token
        # CLAIM FIRST, THEN LOOK UP — the ordering ``check_deferral_duplicate``
        # documents and was reviewed for (agent-review HIGH on
        # QuantTradingPoule#6059 round 5). Querying GitHub before acquiring puts
        # the read OUTSIDE the critical section: the other producer can start
        # its lookup, receive an empty result AFTER we file and release, then
        # acquire the now-free claim and file too. Holding the claim across the
        # title search means the loser's lookup is FRESH and sees our tracker.
        #
        # The LOOKUP inside that section is main's, not this branch's: since
        # hstack#1566 the title search live-checks EVERY open exact-title match
        # oldest-first, because the oldest can close between the list and the
        # re-read while a younger duplicate stays open, and re-checking only the
        # oldest then filed a third tracker (round-36 review of hstack#1566).
        # The claim decides WHO looks; that pass decides WHAT counts as a match.
        pickup_token = _acquire_deferral_pickup_claim(repo=repo, parent_pr=parent_pr, current_head=current_head)
        if resolve is not None:
            return resolve()
        return _tracking_issue_under_claims(
            parent_pr=parent_pr, mode=mode, repo=repo, title=title,
            issue_body=issue_body, current_head=current_head, create_issue=create_issue,
        )
    except _FollowupClaimHeld as exc:
        logger.info(
            "orchestrate-defer: PR #%d mode=%s — parent follow-up "
            "claim held by another handler (%s); skipping this cycle",
            parent_pr, mode, exc,
        )
        return None
    finally:
        _release_followup_claims(
            parent_pr=parent_pr, mode=mode, repo=repo, repo_root=repo_root,
            current_head=current_head, pickup_token=pickup_token, release_token=release_token,
        )


def _tracking_issue_under_claims(
    *, parent_pr: int, mode: OrchestrationMode, repo: str, title: str, issue_body: str, current_head: str,
    create_issue: Callable[[], int],
) -> int:
    """Reuse this deferral's tracker (title pass, then Source-SHA pass) or file one; both claims are held."""
    existing = _reuse_open_title_match(
        parent_pr=parent_pr, mode=mode, repo=repo, title=title, issue_body=issue_body
    )
    if existing is not None:
        return existing
    # The title pass found nothing, which is NOT the same as "no tracker
    # exists": it can only see the title this producer would itself have
    # used. Ask the title-independent predicate before creating anything
    # (hstack#1516). Refreshing is safe here for the same reason it is on the
    # title path — a row only reaches this point by satisfying all four
    # identity clauses, THIS head's ``**Source SHA:**`` field among them, so
    # its body already describes these findings. And clause 4 is the same
    # cross-link check the pre-merge gate applies, so an adopted tracker
    # cannot wedge that gate.
    stamped = _reuse_source_sha_tracker(
        parent_pr=parent_pr, repo=repo, current_head=current_head, issue_body=issue_body
    )
    if stamped is not None:
        return stamped
    return _create_or_reuse_after_failure(
        parent_pr=parent_pr, mode=mode, repo=repo, title=title,
        issue_body=issue_body, create_issue=create_issue,
    )


def _reuse_source_sha_tracker(*, parent_pr: int, repo: str, current_head: str, issue_body: str) -> int | None:
    """The tracker stamped with THIS head's Source SHA, refreshed, when the live re-read still proves it."""
    stamped = _existing_open_issue_by_source_sha(
        repo=repo, parent_pr=parent_pr, current_head=current_head
    )
    if stamped is None:
        return None
    stale_reason = _still_this_deferrals_tracker_reason(
        repo=repo, number=stamped, parent_pr=parent_pr, current_head=current_head
    )
    if stale_reason is None:
        _refresh_tracking_issue(repo=repo, number=stamped, body=issue_body)
        return stamped
    # SAID OUT LOUD. Discovery matched this issue and the live re-read
    # then refused it -- closed, relabelled, retitled or repurposed in
    # between -- and the run fell through to filing a fresh tracker with
    # no record of either fact. The duplicate is the intended, safe
    # outcome; being unable to see WHY it happened is not, and it is the
    # only signal that the stale-snapshot race is occurring at all
    # (review of hstack#1566).
    logger.warning(
        "orchestrate-defer: issue #%d in %s matched the source-SHA search for "
        "parent #%d at head %s, but the live re-read no longer recognises it as "
        "this deferral tracker (%s); filing a FRESH tracker instead of overwriting it",
        stamped, repo, parent_pr, current_head, stale_reason,
    )
    return None


def _release_followup_claims(
    *, parent_pr: int, mode: OrchestrationMode, repo: str, repo_root: str, current_head: str,
    pickup_token: str, release_token: str,
) -> None:
    """Drop the pickup claim, then the parent follow-up lease -- whichever of the two was taken."""
    if pickup_token:
        _release_deferral_pickup_claim(repo=repo, parent_pr=parent_pr, current_head=current_head, token=pickup_token)
    if release_token:
        try:
            release_lease(repo_root=repo_root, pr_number=parent_pr, token=release_token)
        except (LeaseNotOwned, OSError) as exc:
            logger.warning(
                "orchestrate-defer: PR #%d mode=%s — failed to "
                "release parent follow-up claim cleanly: %s",
                parent_pr, mode, exc,
            )
