#!/usr/bin/env python3
"""A PULL REQUEST closer, and whether GitHub performed the merge it records.

Split out of ``deferral_closure_probe`` when that module crossed the 400-line
budget again (round-18 review of hstack#1576). The seam is the one the closure
categories already draw and the one the commit half was split on: a tracker is
closed either by a pull request or by a commit, and the pull-request path has
its own question -- is the recorded merge commit one GitHub created, or one the
branch already had -- with its own paging and its own failure modes.

``deferral_closure_probe`` imports from here and nothing here imports back, so
the shared field validators keep one definition.
"""

from __future__ import annotations

from functools import partial

from deferral_audit_fields import AuditError, _int_field, _nullable_field, _unreadable
from deferral_ref_history import merge_ref_update_gap
from deferral_tracker_probe import CLOSER_COMMIT_PAGE_SIZE, Closure


def _pull_request_closure(
    repo: str,
    number: int,
    closer: dict[str, object],
    actor: str,
    default_branch: str,
    closed_at: str,
    event_id: str,
) -> Closure:
    """A pull-request closer, split by whether it actually merged."""

    pull = _int_field(repo, number, closer, "number")
    merged = _require_merged_flag(repo, number, closer, pull)
    if not merged:
        return Closure(
            "other-closer", actor, f"an UNMERGED pull request #{pull}", closed_at, event_id
        )
    unexplained = _merge_github_did_not_perform(
        repo, number, closer, default_branch, closed_at
    )
    if unexplained is not None:
        # The merged FLAG is not the merge MECHANISM, and the probe already
        # says so one category down: the note on CLOSURE_CATEGORIES records
        # that GitHub marks a pull request merged when its commits reach the
        # default branch INCLUDING BY A DIRECT PUSH, which is why
        # "commit-in-merged-pr" stopped counting as accounted for. The
        # pull-request closer path kept trusting the same flag, so the same
        # direct push cleared the tracker through the other door -- reported
        # as reviewed code, exit 0, deferral dropped.
        return Closure(
            "other-closer",
            actor,
            f"pull request #{pull}, which GitHub marks merged but {unexplained}",
            closed_at,
            event_id,
        )
    return Closure("pull-request", actor, f"#{pull}", closed_at, event_id)


def _require_merged_flag(repo: str, number: int, closer: dict[str, object], pull: int) -> bool:
    """The closer's ``merged`` flag, refusing any value that is not a boolean."""

    merged = closer.get("merged")
    if not isinstance(merged, bool):
        # A missing or non-boolean flag is an UNREADABLE response, and reading
        # it as "not merged" turned a probe failure into a FINDING -- this
        # audit reporting that a tracker was closed by an unmerged PR when the
        # truth is that it could not tell (review of hstack#1576).
        raise AuditError(
            f"{repo}#{number}: the closing pull request #{pull} reports "
            f"merged={merged!r}, which is not a boolean; the audit cannot say "
            "whether it was merged and will not guess"
        )
    return merged


def _merge_github_did_not_perform(
    repo: str, number: int, closer: dict[str, object], default_branch: str, closed_at: str
) -> str | None:
    """Why this merge is not evidence of review, or ``None`` if it is.

    The FIRST question, asked of one field: is the recorded merge commit one of the
    pull request's OWN commits? Every merge method GitHub performs -- squash,
    merge commit, rebase -- creates a commit the pull request never had. A
    direct push puts the branch's own commit on the default branch, GitHub
    marks the pull request merged anyway, and it records that same commit as
    the merge commit. That is the false CLEAN this audit exists to prevent.

    It is asked of the pull request's COMMIT LIST, not of ``headRefOid``: a
    head ref MOVES, so a branch that takes one more commit after its pull
    request merged left the recorded merge commit unequal to the head and the
    direct push read as a merge GitHub performed (round-15 review). Nothing
    here reads a mutable reference.

    ``committedViaWeb`` USED to be read here as a second signal and no longer
    is, in either direction. It describes AUTHORSHIP, never mechanism, and
    three consecutive rounds each found a different closure it decided
    wrongly: read first, it called every rebase merge a direct push (13);
    read as proof, it cleared a web-authored commit pushed straight to the
    default branch (14); read after the membership test, it still cleared one
    whose branch was later rewritten so the pushed commit left the list (16).
    A field that answers a question it was not about produces a new wrong
    answer every time the surrounding test changes, so it is gone rather than
    ordered differently again.

    FOUR outcomes:

    * The merge commit is one of the pull request's own commits -- a direct
      push. Reported.
    * The commit list is TRUNCATED, so that membership could not be decided.
      Reported: a commit absent from a short page is not a commit the pull
      request does not have.
    * Otherwise the merge commit is one the pull request never had. Every
      merge GitHub performs leaves that, but so do two shapes this response
      cannot separate from it: a merge commit built in a checkout and pushed
      by hand, and a direct push whose branch was REWRITTEN afterwards
      (force-pushed, rebased, squashed) so the pushed commit left the list --
      the same response bytes as an ordinary squash (round 16 of hstack#1576).
      So membership is no longer the last word: the default branch's REF
      HISTORY is read (``deferral_ref_history``, hstack#1686), and the closure
      is accounted for only when the update that put the merge commit on the
      branch is one GitHub's merge performed. A push is reported by name.
    * That history holds no update to the merge commit. Reported as
      UNOBSERVED, never assumed to be a merge.
    """
    # ABSENT and MALFORMED are different answers, and only one of them is
    # about the tracker. GitHub omits mergeCommit (null) for a pull request
    # that has none, which is a real thing to report. A mergeCommit that is
    # PRESENT in a shape this probe cannot read -- a string, a list, an oid
    # that is not an object name -- says nothing about the tracker at all: it
    # says the response could not be read, and reporting that as an
    # `other-closer` FINDING had the audit assert something it had not
    # established, at exit 1, where exit 2 is what "I could not tell" means
    # (round-19 review). Same call as the commits list below. And an OMITTED
    # mergeCommit is neither: it is the unreadable case too (hstack#1713).
    merge_commit = _nullable_field(closer, "mergeCommit", partial(_unreadable, repo, number))
    if merge_commit is None:
        return "reports no merge commit at all, so it cannot say what landed"
    if not isinstance(merge_commit, dict):
        raise _unreadable(
            repo, number, f"mergeCommit is {merge_commit!r}, expected an object or null"
        )
    oid = merge_commit.get("oid")
    if not isinstance(oid, str) or not oid:
        raise _unreadable(
            repo, number, f"mergeCommit.oid is {oid!r}, expected an object name"
        )
    # Raises rather than returning a sentinel: an unreadable commit list is a
    # probe FAILURE (exit 2), not a finding about the tracker (exit 1).
    own, complete = _own_commit_oids(repo, number, closer)
    if oid in own:
        return (
            f"the default branch carries a commit the pull request already had, "
            f"{oid[:12]} -- no merge method GitHub performs leaves that, so this "
            f"closure is a direct push and not evidence of reviewed code"
        )
    if not complete:
        return (
            f"has more commits than this probe read, so it cannot say whether its "
            f"merge commit {oid[:12]} is one of them -- and a merge commit that is "
            f"one of them is a direct push"
        )
    return merge_ref_update_gap(repo, number, default_branch, oid, closed_at)


def _own_commit_oids(
    repo: str, number: int, closer: dict[str, object]
) -> tuple[set[str], bool]:
    """The pull request's own commit oids, and whether that list is COMPLETE.

    A response that cannot be read as a commit list RAISES, naming the field
    and the value. It used to return ``(None, False)``, which the caller turned
    into an ``other-closer`` FINDING at exit 1 -- the audit asserting the
    tracker was closed by something unreviewed, when the truth is that it could
    not read the response at all. That is the same confusion between "no" and
    "cannot tell" the ``merged`` flag above was fixed for, and it is worse here
    because the discarded field is what a reader would need to see (round-17
    review). Completeness is ``totalCount`` against what came back, because a
    commit absent from a TRUNCATED page is not a commit the pull request does
    not have -- assuming otherwise is how a direct push would read as clean.

    ``totalCount`` is validated as a COUNT and not merely as an ``int``: bool
    is an int subclass, so ``totalCount=true`` compared as 1 and made a
    one-node page look complete, and a negative value made ANY page look
    complete (round-16 review). Both are shapes GitHub cannot send, so they
    are unreadable-response failures rather than values to work around.
    """

    nodes, total = _commit_list_and_count(repo, number, closer)
    oids = {_commit_node_oid(repo, number, node) for node in nodes}
    return oids, _commit_page_complete(repo, number, len(nodes), total)


def _commit_list_and_count(
    repo: str, number: int, closer: dict[str, object]
) -> tuple[list[object], int]:
    """The closer's ``commits.nodes`` and validated ``commits.totalCount``."""

    commits = closer.get("commits")
    if not isinstance(commits, dict):
        raise _unreadable(repo, number, f"commits is {commits!r}, expected an object")
    nodes = commits.get("nodes")
    total = commits.get("totalCount")
    if not isinstance(nodes, list):
        raise _unreadable(repo, number, f"commits.nodes is {nodes!r}, expected a list")
    if isinstance(total, bool) or not isinstance(total, int):
        raise _unreadable(
            repo, number, f"commits.totalCount is {total!r}, expected an integer count"
        )
    if total < 0:
        raise _unreadable(
            repo, number, f"commits.totalCount is {total!r}, and a count is never negative"
        )
    return nodes, total


def _commit_node_oid(repo: str, number: int, node: object) -> str:
    """One commits node's oid, refusing any node that is not that shape."""

    if not isinstance(node, dict):
        raise _unreadable(repo, number, f"a commits node is {node!r}, expected an object")
    commit = node.get("commit")
    if not isinstance(commit, dict):
        raise _unreadable(
            repo, number, f"a commits node commit is {commit!r}, expected an object"
        )
    oid = commit.get("oid")
    if not isinstance(oid, str) or not oid:
        raise _unreadable(repo, number, f"a commit oid is {oid!r}, expected an object name")
    return oid


def _commit_page_complete(repo: str, number: int, carried: int, total: int) -> bool:
    """Whether one page of the pull request's commits is the WHOLE list.

    The count and the page must AGREE before either decides, and a consistent
    page carries exactly ``min(totalCount, CLOSER_COMMIT_PAGE_SIZE)`` nodes.
    Two disagreements are refused as unreadable responses, the same answer the
    bool and negative counts get -- a shape GitHub cannot send:

    * MORE nodes than the count says exist. Read as-is, ``len(oids) >= total``
      called such a page COMPLETE on the strength of the surplus, and a merge
      commit the pull request never had was graded accounted-for (round-19
      review).
    * FEWER nodes than the count when the whole list FITS in one page --
      ``totalCount`` 2 with one node. Read as-is, that was legitimate
      truncation, and the malformed response became an ``other-closer``
      FINDING at exit 1 ("has more commits than this probe read") about a
      tracker the probe had in fact failed to read -- where exit 2 is what "I
      could not look" means (round-20 review). Truncation is legitimate ONLY
      when the count exceeds the page size, and then the page is full.
    """
    expected = min(total, CLOSER_COMMIT_PAGE_SIZE)
    if carried != expected:
        raise _unreadable(
            repo,
            number,
            f"commits.totalCount is {total} but the page carries {carried} commit nodes; a page "
            f"of {CLOSER_COMMIT_PAGE_SIZE} over a list of {total} carries {expected}",
        )
    return total <= CLOSER_COMMIT_PAGE_SIZE
