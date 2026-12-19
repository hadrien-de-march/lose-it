"""What a current-head verdict and the parent's deferral cross-links establish.

Split out of ``own_pr_review_state.py`` (hstack#1489): the facts the decision
core in ``_own_pr_review_state_classify.py`` routes on, and the ``--json``
counts payload built from them.
"""

from __future__ import annotations

from collections import Counter
from typing import NamedTuple

from _own_pr_review_state_bound import RoundReading
from _own_pr_review_state_citations import _finding_citations
from _own_pr_review_state_deferral import DeferralScan, _scan_deferral_crosslinks
from _own_pr_review_state_fingerprint import _finding_fingerprints, _finding_opener_count
from _own_pr_review_state_followup import FollowupContext, OriginalGrades, parse_original_grades
from _own_pr_review_state_parse import JsonObject, _structured_current_review_counts


class FindingsComparison(NamedTuple):
    """The deferred MEDIUM findings of the LATEST cross-link against this head's."""

    deferred_fingerprints: Counter[str]
    current_fingerprints: Counter[str]
    comparable: bool
    changed: bool


class ReviewFacts(NamedTuple):
    """Everything the route reads off one current-head verdict and its parent."""

    head_sha: str
    high: int
    medium: int
    low: int
    design: int
    is_followup: bool
    scan: DeferralScan
    medium_citations: list[str]
    low_citations: list[str]
    deferral_stale_blocks_merge: bool
    comparison: FindingsComparison
    #: hstack#4702: the verdict's ``### Deferred originals`` grades, and what
    #: the readers resolved for a follow-up (depth, current inventory, trackers
    #: without an originals manifest).
    originals: OriginalGrades
    followup: FollowupContext = FollowupContext()
    #: hstack#4891: 1 + the distinct earlier heads with a trusted verdict
    #: (``_own_pr_review_state_bound.read_review_round``); its number is ``None``
    #: when a trusted verdict does not read (hstack#4915, the runner's ``unknown``).
    round_reading: RoundReading = RoundReading(1)

    @property
    def review_round(self) -> int | None:
        return self.round_reading.number

    @property
    def review_round_unprovable(self) -> str:
        """What stopped an unprovable round, naming the comment; empty when the round is proven."""
        return self.round_reading.unprovable


def review_facts(
    body: str,
    comments: list[JsonObject],
    head_sha: str,
    deferral_anchor: str,
    *,
    is_followup: bool,
    medium_blocks_merge: bool,
    followup: FollowupContext = FollowupContext(),
    review_round: RoundReading = RoundReading(1),
) -> ReviewFacts:
    """Parse *body* (raising ``ValueError`` on a malformed verdict) and read the cross-links."""
    parsed_counts = _structured_current_review_counts(body, head_sha)
    scan = _scan_deferral_crosslinks(comments, head_sha, deferral_anchor)
    return ReviewFacts(
        head_sha=head_sha,
        high=parsed_counts["high"],
        medium=parsed_counts["medium"],
        low=parsed_counts["low"],
        design=parsed_counts["design_conflict"],
        is_followup=is_followup,
        scan=scan,
        # The cited file:line of each MEDIUM (and LOW) finding. The caller diffs
        # these against ``git diff origin/main...HEAD`` to classify a deferred
        # finding as parent-own-code (defer via deferred-medium issue, merge parent first,
        # fix produced off post-merge main) vs main-resident (hstack#1141).
        medium_citations=_finding_citations(body, "MEDIUM"),
        low_citations=_finding_citations(body, "LOW"),
        deferral_stale_blocks_merge=_stale_blocks_merge(medium_blocks_merge, parsed_counts, scan),
        comparison=compare_deferred_findings(scan.latest_body, body, parsed_counts["medium"]),
        originals=parse_original_grades(body, pr_body=followup.pr_body),
        followup=followup,
        round_reading=review_round,
    )


def _stale_blocks_merge(medium_blocks_merge: bool, parsed_counts: dict[str, int], scan: DeferralScan) -> bool:
    """Whether a stale deferral cross-link BLOCKS the merge (see ``deferral_stale_blocks_merge``)."""
    # Bound ONCE, here, because two surfaces consume it — the ``--json`` field
    # and the bare-CLI rationale below. Computing it twice is how the rationale
    # came to contradict the JSON in the first place (review round 5 HIGH).
    return (
        medium_blocks_merge
        and parsed_counts["medium"] > 0
        and parsed_counts["high"] == 0
        and parsed_counts["design_conflict"] == 0
        and scan.present > 0
        and not scan.latest_names_current_head
    )


def compare_deferred_findings(latest_deferral_body: str, body: str, medium: int) -> FindingsComparison:
    """Did the findings the LATEST cross-link deferred MOVE on this head?"""
    # A SECOND, INDEPENDENT observation, because staleness cannot answer the
    # question its rationale claims to answer. Staleness compares SHAs and
    # comment order only; it is equally true when the pointer went stale under
    # findings that did NOT change (re-stamp and merge) and when a push produced
    # DIFFERENT findings before the new cross-link was posted (a repeat
    # deferral, which must be escalated). Those have opposite correct actions,
    # so rounds 5 and 7 each corrected the PRECEDENCE between two booleans that
    # cannot distinguish the cases — no order satisfies both. The findings
    # themselves are the discriminator, and they are readable: the cross-link
    # body carries the deferred findings verbatim by protocol.
    # Identity is citation PLUS description, not the location alone. Two
    # different findings can sit on the same file:line -- a stale cross-link
    # citing "[a.py:10] old defect" against a current review carrying
    # "[a.py:10] new defect" compares EQUAL on locations, reports
    # deferred_findings_changed=false, and recommends re-stamping a finding
    # nobody deferred. The merge gate already treats citation+description as the
    # identity, so a looser reading here can bypass the repeat-deferral brake
    # (review round 8 HIGH on #1585).
    deferred_fingerprints = _finding_fingerprints(
        latest_deferral_body, "MEDIUM", unsectioned_is_all=True
    )
    current_fingerprints = _finding_fingerprints(body, "MEDIUM")
    # COMPARABILITY is its own answer. A cross-link with no parseable finding
    # at all yields an empty fingerprint set, and reporting that as
    # ``changed=false`` presented "the findings did not oscillate" when the
    # truth was "the artifact could not be read" -- two different states with
    # the same rendering (review round 10 on #1585). The chosen fallback is
    # still re-stamping, because an unreadable cross-link is not evidence of a
    # repeat deferral; what changes is that the caller can SEE which of the two
    # it is.
    # BOTH sides, for the reason the comment above gives for one of them. An
    # empty CURRENT set means one of two different things, and they must not
    # render alike either: the review genuinely carries no MEDIUM finding
    # (comparable -- they went away, which IS a change), or it carries some
    # whose citations could not be parsed (NOT comparable). The MEDIUM count is
    # what separates them, so it is what decides. Without this, an unparseable
    # current verdict reported "the findings changed" and escalated a repeat
    # deferral that never happened (review round 18 on #1585).
    # EVERY medium must have parsed, not merely one of them. A partial parse
    # let a MEDIUM=2 review whose single readable citation matched the
    # cross-link report "unchanged" and route to re-stamping, with the second
    # finding silently absent from the comparison (review round 19 on #1585).
    #
    # The Counter counts co-located identical findings separately (see
    # ``_finding_fingerprints``), so this total is exact rather than deduped,
    # and ``medium == 0`` needs no special case: 0 == 0.
    current_findings_comparable = sum(current_fingerprints.values()) == medium
    # The DEFERRED side needs the same completeness test, for the same reason.
    # ``bool(...)`` accepted any non-empty set, so a cross-link with one
    # parseable record and one citation-less bullet read as fully comparable —
    # and if the current MEDIUM matched the parseable record, the classifier
    # said "unchanged" and recommended RE-STAMP while the unreadable finding
    # was never compared at all (review round 22 on #1585).
    #
    # A cross-link declares no count of its own, so the yardstick is the one
    # the section supplies: bullets opened versus fingerprints produced.
    deferred_opener_count = _finding_opener_count(
        latest_deferral_body, "MEDIUM", unsectioned_is_all=True
    )
    deferred_side_comparable = (
        bool(deferred_fingerprints)
        and sum(deferred_fingerprints.values()) == deferred_opener_count
    )
    deferred_findings_comparable = deferred_side_comparable and current_findings_comparable
    deferred_findings_changed = deferred_findings_comparable and (
        deferred_fingerprints != current_fingerprints
    )
    return FindingsComparison(
        deferred_fingerprints=deferred_fingerprints,
        current_fingerprints=current_fingerprints,
        comparable=deferred_findings_comparable,
        changed=deferred_findings_changed,
    )


def deferral_names_current_head(scan: DeferralScan) -> bool:
    """Whether the newest eligible deferral cross-link names THIS head (hstack#5542)."""
    return scan.present > 0 and scan.latest_names_current_head


def counts_payload(facts: ReviewFacts) -> JsonObject:
    """The counts every state past ``no_review`` carries, in their ``--json`` order."""
    scan = facts.scan
    return {
        "high": facts.high,
        "medium": facts.medium,
        "low": facts.low,
        "design_conflict": facts.design,
        "is_followup": facts.is_followup,
        "followup_depth": facts.followup.depth,
        "review_round": facts.review_round,
        **({"review_round_unprovable": facts.review_round_unprovable} if facts.review_round_unprovable else {}),
        # hstack#1141 (--json only; bare-token state set is unchanged).
        "prior_deferral_present": scan.prior_round > 0,
        "defer_round": scan.prior_round,
        # The tracker(s) a REPEAT round must RE-STAMP rather than duplicate
        # (operator ruling 2026-09-08), oldest first. Reported even when the
        # issue is CLOSED or deleted: this reader cannot see issue state
        # (``gh pr view`` exports comments, not issues), and pretending an
        # unverified number is absent would send the tooling to file a second
        # tracker on the strength of a check that never ran. The re-stamp
        # step decides — own-pr.md "Round count" requires the issue OPEN and
        # deferred-medium-labelled, and filing fresh is the correct answer
        # when it is not.
        "prior_deferral_issues": list(scan.prior_issues),
        # hstack#1573 (--json only; bare-token state set is unchanged). A
        # deferral exists and none of its cross-links names THIS head, so
        # ``guarded-gh-pr-merge.sh`` refuses the merge — correctly, and with no
        # signal anywhere that says so. ``medium_only_defer`` describes the
        # VERDICT shape, which reads as "deferral applied" while the artifacts
        # point at a head that no longer exists. Any push after the deferral is
        # built causes it, and a MEDIUM-only PR that needs a ``main`` merge to
        # resolve a conflict hits it every time. Gated on PRESENCE, not on
        # ``prior_deferral_count``: a cross-link with no parseable Source SHA is
        # failed CLOSED by the gate and cannot be proven to be a prior round, so
        # the prior counter deliberately ignores it while the PR is just as
        # blocked (review round 1 HIGH on #1585).
        #
        # Decided by the LATEST cross-link, not by whether any of them names the
        # head, because the gate validates only the one it selects. True here
        # PROVES a refusal; false means "not provably stale", never "will
        # merge" — see ``_scan_deferral_crosslinks`` (review round 3 HIGH).
        "deferral_stale": scan.present > 0 and not scan.latest_names_current_head,
        # Whether that staleness actually BLOCKS. ``deferral_stale`` is a fact
        # about the artifacts and is deliberately policy-independent — a
        # cross-link pointing at a dead head is worth reporting under any
        # policy. Whether it refuses the merge is a separate question, and
        # overloading the one boolean with both answers made it instruct the
        # consumer to re-stamp under configurations where the gate never
        # inspects the cross-link at all (review round 4 MEDIUM on #1585).
        #
        # The predicate MIRRORS the gate's own guard verbatim
        # (``guarded-gh-pr-merge.sh``: MEDIUM_BLOCKS_MERGE_ENABLED and
        # medium_n > 0 and high_n == 0 and design_conflict_n == 0) rather than
        # approximating it, so the two cannot drift apart: under
        # ``review.medium_blocks_merge: false`` the strict deferral check is
        # skipped entirely (hstack#1301); under strict with MEDIUM=0 there is
        # no MEDIUM to block; and with a HIGH or a DESIGN_CONFLICT outstanding
        # the deferral scan is skipped because those are never deferrable here.
        # In every one of those cases the cross-link is bookkeeping, so a stale
        # one costs nothing.
        #
        # Same one-directional guarantee as ``deferral_stale``: true PROVES the
        # gate refuses; false means "not provably blocking", never "will merge".
        "deferral_stale_blocks_merge": facts.deferral_stale_blocks_merge,
        # Which head the newest cross-link was built for (see
        # ``DeferralScan.latest_source_sha``): null = no cross-link at all,
        # "" = one with no parseable Source SHA.
        "deferral_latest_source_sha": scan.latest_source_sha,
        # hstack#5542: the ONE field that says "this head is already deferred".
        # ``prior_deferral_present`` counts OLDER rounds only, so a reader saw
        # ``false`` on a head whose cross-link was already posted and read it as
        # "not deferred". True when the newest eligible cross-link (the one the
        # gate selects) carries a Source SHA naming THIS head: the complement of
        # ``deferral_stale`` among present cross-links. The tracker's open state
        # and label are not read here (this reader sees PR comments only); the
        # merge gate still verifies them.
        "deferral_names_current_head": deferral_names_current_head(scan),
        # The trackers a stale deferral re-stamps (``DeferralScan.restamp_issues``,
        # oldest first -- the LAST is the live one), exposed so the open-PR
        # sweep can name the tracker in its remedy line (hstack#1573).
        "deferral_restamp_issues": list(scan.restamp_issues),
        # The discriminator staleness cannot supply: did the findings the
        # LATEST cross-link deferred MOVE? Staleness compares SHAs and comment
        # order only, so it is equally true for a stale pointer over unchanged
        # findings (re-stamp) and for findings that changed before the new
        # cross-link was posted (a repeat deferral, which must escalate). Only
        # a POSITIVE here overrides the re-stamp reading: an unparseable or
        # citation-free cross-link is "cannot tell", and cannot-tell must not
        # silently convert a re-stamp into an escalation (review round 7 HIGH
        # on #1585, which is why this ADDS a signal rather than reversing the
        # precedence round 5 established).
        "deferred_findings_changed": facts.comparison.changed,
        # ``changed`` is only meaningful when the cross-link could be read at
        # all; this says whether it could.
        "deferred_findings_comparable": facts.comparison.comparable,
        "medium_citations": facts.medium_citations,
        "low_citations": facts.low_citations,
    }
