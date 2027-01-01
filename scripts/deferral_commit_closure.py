#!/usr/bin/env python3
"""A COMMIT closer, and whether a merged pull request carried it.

Split out of ``deferral_closure_probe`` when that module reached the 400-line
budget (hstack#1576). The seam is the one the closure
categories already draw: a tracker is closed either by a pull request or by a
commit, and the commit path has its own question -- did a merged pull request
carry this commit onto the default branch -- with its own paging and its own
failure modes.

One commit closer is a pull-request closure under another name: the MERGE
COMMIT of a merged pull request into the default branch (hstack#2389). It is
handed to ``deferral_pull_request_closure`` and judged exactly as that pull
request would be.

``deferral_closure_probe`` imports from here and nothing here imports back, so
the shared field validators keep one definition.
"""

from __future__ import annotations

import json
from functools import partial
from typing import NamedTuple

import deferral_tracker_probe as _probe
from deferral_audit_fields import AuditError, _bool_field, _int_field, _nullable_field, _unreadable
from deferral_pull_request_closure import _pull_request_closure
from deferral_tracker_probe import (
    ASSOCIATED_PR_PAGE_SIZE,
    CLOSER_COMMIT_PAGE_SIZE,
    Closure,
)


class MergedPull(NamedTuple):
    """One merged pull request associated with a closing commit."""

    number: int
    base: str
    #: ``mergeCommit.oid``, or ``None`` when GitHub reports no merge commit.
    merge_oid: str | None


#: One pull request in exactly the shape a ``PullRequest`` closer is requested
#: in by ``deferral_closure_fetch``, so the commit path reaches the SAME judgement.
#: What is asked about one pull request. A fragment, so that a question about one and a question about many
#: (``deferral_closure_batch``) cannot ask for different things.
PULL_FRAGMENT = """
fragment PullAsCloser on PullRequest {
  __typename
  number merged
  mergeCommit { oid }
  commits(last: $commits) {
    totalCount
    nodes { commit { oid } }
  }
}
"""

_PULL_AS_CLOSER_QUERY = """
query($owner:String!, $name:String!, $pull:Int!, $commits:Int!) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$pull) { ...PullAsCloser }
  }
}
""" + PULL_FRAGMENT

#: Where a batch puts the pull requests it asked for already, in the node of the commit that closed the tracker:
#: each one's answer by its number as text.
GIVEN_PULLS = "givenPullRequests"


def _commit_closure(
    repo: str,
    number: int,
    closer: dict[str, object],
    actor: str,
    default_branch: str,
    closed_at: str,
    event_id: str,
) -> Closure:
    """A commit closer, split by whether a merged pull request carried it.

    A closing keyword in a commit message closes the issue when that commit lands
    on the default branch, and the commit may well have landed THROUGH REVIEW —
    hstack#1224 was closed by a commit that merged PR #1226 carried. Inferring an
    unreviewed direct push from the closer type alone was an accusation the
    response does not support, so the mechanism is looked up instead.
    """
    raw_oid = closer.get("oid")
    if not isinstance(raw_oid, str) or not raw_oid:
        # The report names the commit, and "commit direct-pushed by X" is the
        # strongest claim this probe makes. Printing a coerced ``None`` for the
        # one identifier a human would use to check it made the finding both
        # definitive and unverifiable, at exit 1 -- the code that means
        # findings rather than the one that means "I could not read the
        # response" (hstack#1576).
        raise _unreadable(repo, number, f"a Commit closer reports oid={raw_oid!r}")
    merged = _merged_associated_prs(repo, number, closer, default_branch)
    carrier = _merge_commit_owner(merged, raw_oid, default_branch)
    if carrier is not None:
        # Which closer GitHub records for a squash merge whose message says
        # ``Closes #N`` is a race: the same guarded-merge path recorded
        # ``PullRequest #158`` for one tracker and the merge commit of #169 for
        # the next (hstack#2389). So the closure is judged exactly as that pull
        # request's own would be, direct-push and ref-history checks included.
        pull = _fetch_pull_as_closer(repo, number, carrier.number, raw_oid, closer.get(GIVEN_PULLS))
        return _pull_request_closure(repo, number, pull, actor, default_branch, closed_at, event_id)
    return Closure("commit-closer", actor, _commit_reference(raw_oid[:12], merged), closed_at, event_id)


def _commit_reference(oid: str, merged: list[MergedPull]) -> str:
    """The evidence a human reads for a commit closer this probe cannot clear."""
    if not merged:
        return f"commit {oid}, no associated merged pull request"
    joined = ", ".join(f"#{pull.number} (into {pull.base})" for pull in merged)
    return f"commit {oid}, associated merged {joined}"


def _merge_commit_owner(merged: list[MergedPull], oid: str, default_branch: str) -> MergedPull | None:
    """The merged pull request into the default branch whose MERGE COMMIT is ``oid``.

    Only equality counts. A commit merely CONTAINED in a merged pull request --
    one pushed straight to the default branch that a later pull request also
    carries -- is not that pull request's merge, and stays a reported
    ``commit-closer``.
    """
    for pull in merged:
        if pull.merge_oid == oid and pull.base == default_branch:
            return pull
    return None


def _fetch_pull_as_closer(repo: str, number: int, pull: int, oid: str, given: object = None) -> dict[str, object]:
    """Pull request ``pull`` as a ``PullRequest`` closer node, re-checked against ``oid``.

    Asked separately, and only for the one pull request that matched, rather
    than inlined in the timeline query: a commit list per associated pull
    request per closed event would multiply that query's cost for every
    tracker in the scan. ``given``: the answers a batch has already
    (``GIVEN_PULLS``). One of them is checked like an answer to this question.
    """
    node = given.get(str(pull)) if isinstance(given, dict) else None
    if node is None:
        node = _ask_pull(repo, number, pull)
    if not isinstance(node, dict) or node.get("number") != pull:
        raise _unreadable(repo, number, f"pull request #{pull} came back as {node!r:.120}")
    merge_commit = node.get("mergeCommit")
    if not isinstance(merge_commit, dict) or merge_commit.get("oid") != oid:
        # The association said this pull request's merge commit IS the closer;
        # a pull request that now says otherwise is a contradiction, not an answer.
        raise _unreadable(
            repo, number,
            f"pull request #{pull} reports mergeCommit={merge_commit!r}, but its association "
            f"with the closing commit reported {oid}",
        )
    return node


def _ask_pull(repo: str, number: int, pull: int) -> object:
    """GitHub's answer about pull request ``pull`` alone, not checked yet."""
    owner, _, name = repo.partition("/")
    raw = _probe._gh([
        "api", "graphql", "-f", f"query={_PULL_AS_CLOSER_QUERY}", "-F", f"owner={owner}",
        "-F", f"name={name}", "-F", f"pull={pull}", "-F", f"commits={CLOSER_COMMIT_PAGE_SIZE}",
    ])
    try:
        node: object = json.loads(raw)["data"]["repository"]["pullRequest"]
    except (ValueError, KeyError, TypeError) as exc:
        raise _unreadable(repo, number, f"pull request #{pull} could not be read: {exc!r}") from exc
    return node


def _exonerating_pr(
    repo: str, number: int, pull: object, default_branch: str
) -> MergedPull | None:
    """A merged associated pull request, else ``None``.

    Reported as EVIDENCE; it clears the tracker only when its merge commit IS
    the closing commit (``_merge_commit_owner``). The base is included because
    it is what a human needs to judge quickly -- a merge into the default
    branch reads very differently from one into a release branch.

    Every field is validated rather than coerced, because a "no" inferred
    from an unreadable value is a finding this probe is not entitled to make.
    """

    if not isinstance(pull, dict):
        raise _unreadable(repo, number, f"an associatedPullRequests node is {pull!r}")
    pull_merged = pull.get("merged")
    if not isinstance(pull_merged, bool):
        raise _unreadable(
            repo,
            number,
            f"an associatedPullRequests node reports merged={pull_merged!r}, "
            "which is not a boolean",
        )
    if not pull_merged:
        return None
    base = pull.get("baseRefName")
    if not isinstance(base, str) or not base:
        raise _unreadable(
            repo, number, f"an associatedPullRequests node reports baseRefName={base!r}"
        )
    return MergedPull(_int_field(repo, number, pull, "number"), base, _merge_oid(repo, number, pull))


def _merge_oid(repo: str, number: int, pull: dict[str, object]) -> str | None:
    """An associated pull request's ``mergeCommit.oid``; ``null`` is an answer, absence is not."""
    merge_commit = _nullable_field(pull, "mergeCommit", partial(_unreadable, repo, number))
    if merge_commit is None:
        return None
    oid = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
    if not isinstance(oid, str) or not oid:
        raise _unreadable(
            repo, number, f"an associatedPullRequests node reports mergeCommit={merge_commit!r}"
        )
    return oid


def _merged_associated_prs(
    repo: str, number: int, closer: dict[str, object], default_branch: str
) -> list[MergedPull]:
    """Merged pull requests containing this commit; refuses a saturated window.

    Finding none is what licenses the "directly pushed" report, so a page that
    filled up without one is NOT evidence of a direct push — it is an unfinished
    probe, and the audit refuses rather than making the claim.
    """
    assoc = closer.get("associatedPullRequests")
    if not isinstance(assoc, dict) or not isinstance(assoc.get("nodes"), list):
        raise _unreadable(repo, number, f"a Commit closer's associatedPullRequests is {assoc!r}")
    merged: list[MergedPull] = []
    for pull in assoc["nodes"]:
        number_or_none = _exonerating_pr(repo, number, pull, default_branch)
        if number_or_none is not None:
            merged.append(number_or_none)
    page_info = assoc.get("pageInfo")
    if not isinstance(page_info, dict):
        # A malformed pageInfo silently read as "no more pages", so an
        # unreadable response became evidence of a DIRECT PUSH -- the strongest
        # finding this probe can report, manufactured from a field it could not
        # parse (hstack#1576).
        raise _unreadable(
            repo, number, f"associatedPullRequests pageInfo is {page_info!r}"
        )
    # Validated ALWAYS, not only when nothing merged. Short-circuiting meant a
    # response carrying one merged node plus a null or true hasNextPage was
    # accepted, so malformed or truncated associated-PR evidence passed
    # unexamined -- and that evidence is what the report shows a human
    # (hstack#1576).
    has_more = _bool_field(repo, number, page_info, "hasNextPage")
    # Refused whenever the connection is truncated, not only when the first
    # page happens to contain nothing merged. One merged node on page 1 made
    # this return a KNOWINGLY partial list, so later merged PRs and their
    # branches were dropped from the evidence a human reads -- silently, and
    # exactly when a tracker has the most associated work to account for
    # (hstack#1576).
    if has_more:
        _refuse_truncated_associations(repo, number, merged)
    return merged


def _refuse_truncated_associations(repo: str, number: int, merged: list[MergedPull]) -> None:
    """Raise: a truncated associated-PR page can prove neither a direct push nor a complete list."""
    found = (
        f"the first {ASSOCIATED_PR_PAGE_SIZE} contain {len(merged)} merged"
        if merged
        else f"none of the first {ASSOCIATED_PR_PAGE_SIZE} is merged"
    )
    raise AuditError(
        f"{repo}#{number}: its closing commit is associated with more than "
        f"{ASSOCIATED_PR_PAGE_SIZE} pull requests and {found}, so this probe cannot "
        f"enumerate every merged pull request that carried it to the default branch. "
        f"Reporting either a direct push or a complete list here would be a guess."
    )
