"""The ``MEDIUMs deferred to [issue ]#N`` cross-links on a parent, for ``own_pr_review_state.py``.

Split out of ``own_pr_review_state.py`` (hstack#1489); that module re-exports
every name a caller or test reads from it.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from _own_pr_review_state_locate import _bounded_sha_matches
from _own_pr_review_state_parse import JsonObject

# Top-level deferral cross-link first line, both canonical forms:
# ``MEDIUMs deferred to issue #N`` (issue-based A1b) and the legacy
# ``MEDIUMs deferred to #N`` (PR form). Counting these on the parent
# distinguishes a CLEAN first-round deferral (count 0) from the
# QTP-#1636 whack-a-mole shape (a SECOND defer after a prior one on the
# same parent surface) — gate on round count, NOT the binary HIGH=0
# (hstack#1141 secondary fix b).
#
# END-ANCHORED, and matched against the STRIPPED FIRST LINE only — exactly what
# ``guarded-gh-pr-merge.sh`` does (``first_line = body.splitlines()[0].strip()``
# then ``DEFERRED_FIRST_LINE_RE.match(first_line)``, whose pattern ends in
# ``$``). Without the anchor a comment opening ``MEDIUMs deferred to issue #999
# trailing-garbage`` matched here while the gate refused it, so a PR the gate
# blocks was counted as carrying a valid cross-link (review round 2 HIGH on
# #1585). A reader of this protocol must not be LOOSER than the gate that
# enforces it.
#: The issue number is CAPTURED (group 1) so a repeat round can name the tracker
#: it must re-stamp instead of filing a second one (operator ruling 2026-09-08).
#: Adding the group changes nothing about WHAT matches, so the shape stays
#: byte-compatible with the gate's own first-line contract.
_DEFERRAL_CROSSLINK_RE = re.compile(r"^MEDIUMs deferred to (?:issue )?#(\d+)$")


def _defer_crosslink_first_line(body: str) -> str:
    """The stripped first line, the only line the gate matches against."""

    lines = body.splitlines()
    return lines[0].strip() if lines else ""
# The ``**Source SHA:** `<sha>``` line a deferral cross-link carries. Used to
# tell a PRIOR round's deferral (older head) from the CURRENT round's deferral
# (this head — which must NOT count as a prior round, else the first deferral
# self-triggers the whack-a-mole escalation) (hstack#1141).
#
# BYTE-IDENTICAL to ``guarded-gh-pr-merge.sh``'s ``_SOURCE_SHA_RE``, including
# the ``(?im)`` flags and the line anchor. Unanchored, this matched a
# ``**Source SHA:** `<sha>``` written mid-sentence inside prose, which the gate
# does not see at all — so a cross-link the gate treats as having NO Source SHA
# (and therefore fails closed) was read here as naming the current head, and
# the blocked PR reported as ready. Case-insensitivity matters in the other
# direction: without it a differently-cased header the gate DOES accept was
# read here as missing. Both are the same defect — a reader of this protocol
# must parse it exactly as the gate that enforces it (review round 3 HIGH on
# #1585).
_SOURCE_SHA_RE = re.compile(
    r"(?im)^\s*\*\*Source SHA:\*\*\s*`([0-9a-f]{7,40})`"
)


class DeferralScan(NamedTuple):
    """What the ``MEDIUMs deferred to [issue ]#N`` cross-links on a parent say.

    A NamedTuple rather than a bare tuple because the fifth member
    (``prior_issues``) arrived after four positional ones, and a caller
    unpacking five same-typed-ish values positionally is one reordering away
    from silently swapping ``present`` and ``prior_round``.
    """

    prior_round: int
    latest_names_current_head: bool
    present: int
    latest_body: str
    #: The tracker issue numbers cited by the PRIOR-ROUND cross-links, OLDEST
    #: FIRST and de-duplicated. Prior-round means the same set ``prior_round``
    #: counts: a cross-link whose ``**Source SHA:**`` parses and names a head
    #: OTHER than the current one. Those are exactly the cross-links a repeat
    #: round must re-stamp, so this is the tracker list the caller acts on; the
    #: LAST entry is the newest and is the live tracker when a parent somehow
    #: carries more than one. A cross-link with no parseable Source SHA
    #: contributes nothing here for the same reason it contributes nothing to
    #: ``prior_round`` — it cannot be proven to belong to an earlier round.
    prior_issues: tuple[int, ...]
    #: The tracker issue numbers cited by EVERY cross-link that does not name
    #: the current head -- the prior-round ones above PLUS those with no
    #: parseable ``**Source SHA:**`` -- oldest first and de-duplicated. This is
    #: the RE-STAMP target list, which is a wider question than "which rounds
    #: count": a SHA-less ``MEDIUMs deferred to issue #4242`` cannot prove an
    #: earlier round, but it still names the tracker that exists, and dropping
    #: its number left the re-stamp instruction with no target (hstack#1813).
    restamp_issues: tuple[int, ...]
    #: The ``**Source SHA:**`` of the SAME comment ``latest_body`` holds -- the
    #: newest cross-link of any eligibility, i.e. the head the most recent
    #: deferral was BUILT for. ``None`` when there is no cross-link at all;
    #: ``""`` when the newest one carries no parseable Source SHA. The open-PR
    #: stale sweep names this value against the current head, so the operator
    #: reads WHICH head the deferral describes rather than a bare "stale"
    #: (hstack#1573). Deliberately not the gate-eligible one: in the common
    #: shape the deferral was posted for head A before head B's review, so no
    #: cross-link is eligible and "the eligible one's SHA" would be empty
    #: exactly when the stale SHA is the thing worth naming.
    latest_source_sha: str | None = None


def _scan_deferral_crosslinks(
    comments: list[JsonObject], head_sha: str, anchor: str = ""
) -> DeferralScan:
    """Read the ``MEDIUMs deferred to [issue ]#N`` cross-links on a parent.

    Returns a :class:`DeferralScan`.

    ``latest_body`` is the raw text of the SAME comment
    ``latest_names_current_head`` describes, so a caller can compare the
    findings that cross-link deferred against the findings on the current head.
    Staleness alone cannot tell a stale POINTER from moved FINDINGS -- it only
    compares SHAs and order -- and those two have opposite correct actions
    (review round 7 HIGH on #1585).

    ``prior_round`` counts cross-links whose ``**Source SHA:**`` names a head
    OTHER than the current one. The current round's own cross-link (Source SHA
    == *head_sha*, posted as part of THIS deferral) is excluded so a clean first
    deferral does not self-trigger the whack-a-mole escalation (hstack#1141). A
    cross-link with no parseable Source SHA is not counted (cannot prove it is a
    prior round). >=1 prior-round deferral on a ``medium_only_defer`` parent is
    the QTP-#1636 repeat-round shape. This one IS a count: it measures how many
    rounds have deferred, which is a question about history, not about what the
    gate will accept.

    ``latest_names_current_head`` describes ONE comment — the last ELIGIBLE
    cross-link in ``created_at`` order, ties broken toward the later-iterated
    comment. That is the gate's own selection rule verbatim (``created_at >=
    medium_deferral_created_at``, hstack#1428 latest-wins-fail-closed), and
    selecting is the whole point: the gate validates the comment it selects and
    nothing else. Counting current-head matches ANYWHERE instead let a
    current-head cross-link followed by a later stale-head one report "not
    stale" while the gate selected the later, stale one and refused — preserving
    exactly the silent deadlock this signal exists to surface (review round 3
    HIGH on #1585).

    *anchor* is a LOWER BOUND on the gate's deferral anchor — the earliest
    same-head review creation time (see ``_latest_review_and_anchor_at_head`` for the
    proof that it never exceeds either branch of the gate's rule). ELIGIBLE
    means posted at or after it: the gate ignores earlier cross-links entirely
    and refuses when none qualifies, so a cross-link naming the current head
    but posted BEFORE the review is current to a naive reader and rejected by
    the gate.

    The comparison is INCLUSIVE (``created_at < anchor`` skips) on purpose. The
    gate tightens to a STRICT comparison when its anchor came from an in-place
    edit, because at second precision a defer sharing that second cannot be
    proven to post-date the revised findings. Copying that would require
    knowing whether an edit happened, which this fetcher cannot observe — and
    it is not needed: a strict gate excludes MORE cross-links than an inclusive
    reader, which keeps the reader's eligible set a superset of the gate's.
    That is the safe direction (see the one-directional note below); matching
    the gate's strictness on data we do not have would be a guess that can only
    move the signal into the UNSAFE direction (review round 6 HIGH on #1585).

    Passing ``""`` (no review timestamp available) disables the filter, which
    is simply the widest superset of all.

    ``present`` counts every cross-link, INCLUDING one with no parseable Source
    SHA — the gate fails those closed (they cannot prove currency), so such a PR
    is just as blocked and just as silent, while ``prior_round`` deliberately
    stays 0 because the comment cannot prove it belongs to an earlier round
    either (review round 1 HIGH on #1585).

    ## The resulting signal is deliberately ONE-DIRECTIONAL

    ``present and not latest_names_current_head`` PROVES the gate refuses.
    Because *anchor* is a lower bound on the gate's, every cross-link the gate
    considers is one this reader considers too — the gate's candidate set is a
    SUBSET of this one. So:

    * No cross-link is eligible HERE → none is eligible there either → the gate
      finds no deferral target and refuses.
    * Some are eligible here and the LATEST of them, ``L``, does not name the
      head. If ``L`` is eligible for the gate, then — being the maximum of a
      superset — it is also the gate's latest, the gate validates ``L``, and
      its Source SHA is not the head: refuse. If ``L`` is NOT eligible for the
      gate, no cross-link is (they are all no later than ``L``), so the gate
      again finds no target: refuse.

    Both branches refuse, whichever anchor rule the gate applied and whether or
    not any review was edited.

    The converse is NOT claimed. This reader mirrors the gate's SELECTION —
    which comment is considered — but not its acceptance rules: the
    tracking-issue label, owner resolution and close-currency are not modelled
    here, so a quiet signal means "not provably stale", never "the gate will
    accept". Deciding acceptance is the gate's job and is what
    ``guarded-gh-pr-merge.sh --check-only`` (hstack#1588) exists to answer;
    re-deriving THAT here is what the dropped open-PR sweep was doing and what
    produced a finding in every round of this PR.
    """
    links = _crosslinks(comments, head_sha)
    # Tracked across EVERY cross-link, not just the anchor-eligible ones.
    # The anchor governs which comment the GATE will validate; "what did a
    # previous round defer" is a question about history, like ``prior``
    # below. The round-7 scenario is precisely a cross-link built for the
    # PREVIOUS head, which is ineligible against the CURRENT review by
    # construction -- filtering it out here would discard the only evidence
    # that the findings moved.
    newest = _newest(links)
    # A cross-link posted before *anchor* was posted before the findings it
    # claims to discharge. The gate does not consider it at all, so neither
    # does the selection here -- but it still counts toward ``present``,
    # because a PR carrying only ineligible cross-links is exactly as blocked
    # and exactly as silent as one carrying a stale-head cross-link.
    eligible = _newest([link for link in links if not (anchor and link.created_at < anchor)])
    prior_links = [link for link in links if link.source_sha is not None and not link.names_head]
    # ``(created_at, issue)`` per cross-link, sorted by ``_oldest_first_unique``
    # so the emitted order is oldest-first regardless of the order ``gh``
    # returned.
    # De-duplicated in the oldest-first order the sort produces: the SAME
    # tracker re-stamped across several rounds is one issue, and the caller's
    # question ("which tracker do I re-stamp") has one answer per issue.
    return DeferralScan(
        prior_round=len(prior_links),
        latest_names_current_head=eligible.names_head if eligible is not None else False,
        present=len(links),
        latest_body=newest.body if newest is not None else "",
        prior_issues=_oldest_first_unique([(link.created_at, link.issue) for link in prior_links]),
        restamp_issues=_oldest_first_unique(
            [(link.created_at, link.issue) for link in links if not link.names_head]
        ),
        latest_source_sha=None if newest is None else (newest.source_sha or ""),
    )


class _Crosslink(NamedTuple):
    """One ``MEDIUMs deferred to [issue ]#N`` comment, as the scan reads it."""

    created_at: str
    issue: int
    body: str
    #: The parsed ``**Source SHA:**``; ``None`` when the comment carries none.
    source_sha: str | None
    names_head: bool


def _crosslinks(comments: list[JsonObject], head_sha: str) -> list[_Crosslink]:
    """Every deferral cross-link among *comments*, in the order ``gh`` returned them."""
    links: list[_Crosslink] = []
    for comment in comments:
        body = comment.get("body") or ""
        crosslink = _DEFERRAL_CROSSLINK_RE.match(_defer_crosslink_first_line(body))
        if crosslink is None:
            continue
        sha = _SOURCE_SHA_RE.search(body)
        links.append(
            _Crosslink(
                created_at=comment.get("created_at") or comment.get("createdAt") or "",
                issue=int(crosslink.group(1)),
                body=body,
                source_sha=sha.group(1) if sha is not None else None,
                names_head=sha is not None and _bounded_sha_matches(sha.group(1), head_sha),
            )
        )
    return links


def _newest(links: list[_Crosslink]) -> _Crosslink | None:
    """The latest cross-link by ``created_at``; ``None`` when there is none.

    ``>=`` so a later API entry wins a same-second tie, matching the gate:
    GitHub timestamps are second-precision and comments arrive ascending,
    so on an equal ``created_at`` the later-iterated comment is the newer.
    """
    newest: _Crosslink | None = None
    for link in links:
        if newest is None or link.created_at >= newest.created_at:
            newest = link
    return newest


def _oldest_first_unique(stamps: list[tuple[str, int]]) -> tuple[int, ...]:
    """Issue numbers from ``(created_at, issue)`` stamps, oldest first, deduped."""

    issues: list[int] = []
    for _created_at, issue in sorted(stamps):
        if issue not in issues:
            issues.append(issue)
    return tuple(issues)


def _restamp_instruction(
    restamp_issues: list[int], *, defer_round: int, head_sha: str
) -> str:
    """The operator-free repeat-deferral instruction (ruling 2026-09-08).

    ONE producer for every branch that concludes "a deferral already exists on
    this parent", so a reader of the rationale gets the same four steps whether
    the round was detected by staleness or by the round counter — and so the
    tracker NUMBER cannot be named on one path and omitted on another.

    *restamp_issues* is :attr:`DeferralScan.restamp_issues` -- every tracker a
    cross-link not naming this head cites, SHA-less ones included -- and is
    oldest-first, so the LAST entry is the live tracker. Empty means no
    cross-link carried a parseable issue number; the text then says so rather
    than inventing one, because filing a fresh tracker is a legitimate outcome
    and a wrong number is not.
    """

    issue_ref = f"#{restamp_issues[-1]}" if restamp_issues else ""
    target = (
        f"the existing tracker {issue_ref}"
        if issue_ref
        else (
            "the existing tracker (no cross-link carried a parseable issue "
            "number — find it with the tracking-issue idempotency gate: search "
            "ALL issue states for the exact title `Deferred MEDIUM findings "
            "from #<parent>`, and file a fresh tracker only if none is open)"
        )
    )
    crosslink = (
        f"`MEDIUMs deferred to issue {issue_ref}`"
        if issue_ref
        else "a `MEDIUMs deferred to issue #<N>`"
    )
    return (
        f"RE-STAMP {target} to this head (update its "
        "**Source SHA:** line, append this round's findings under a "
        f"`## Round {defer_round + 1} — {head_sha[:12]}` section), post a fresh "
        f"{crosslink} cross-link whose Source SHA is THIS head, then merge. "
        "`scripts/deferral_restamp.py --pr <parent> --head <full head SHA>` "
        "does the re-stamp and the cross-link, and refuses (non-zero exit, "
        "nothing written) a round it may not take."
    )

