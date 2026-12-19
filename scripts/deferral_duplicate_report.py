#!/usr/bin/env python3
"""What ``check_deferral_duplicate.py`` SAYS for each verdict, and its exit code.

Split out of the CLI by RESPONSIBILITY: every function here renders one verdict
to the caller and returns the exit code that verdict carries (0 file, 2 stand
down, 3 re-stamp). The decision is made in ``check_deferral_duplicate.py``; the
matching lives in ``deferral_tracker_match.py``.

Ported from the reference consumer repository; ``#NNNN`` numbers in these
comments are that repository's issues and PRs.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deferral_tracker_match import (  # noqa: E402 — sys.path bootstrap must precede the import
    _TRACKER_LABEL,
    TrackerIssue,
    parse_source_shas,
)

#: The dedicated re-stamp tool. Canonical ships it, but a consumer can exclude
#: it from sync, and printing a command for a script that does not exist is the
#: defect hstack#1813 removed from ``own-pr.md``. So it is looked up at CALL time
#: beside this file (one stat), and without it the manual ``gh`` steps own-pr.md
#: documents are printed instead.
RESTAMP_TOOL = Path(__file__).resolve().with_name("deferral_restamp.py")


def _names(issues: list[TrackerIssue]) -> str:
    return ", ".join(f"#{issue.number} ({issue.title})" for issue in issues)


def report_unlabelled(issues: list[TrackerIssue], *, consequence: str, remedy: str) -> None:
    """Name the matched trackers MISSING the label the merge gate validates on.

    A tracker found only because the candidate query is a UNION is a real match
    AND a broken deferral: the merge gate validates on the ``deferred-medium``
    label, so without it the parent cannot merge on that tracker. ONE producer
    for both verdicts that need it; only the consequence and remedy differ.
    """
    unlabelled = [i for i in issues if _TRACKER_LABEL not in i.labels]
    if not unlabelled:
        return
    print(
        "check_deferral_duplicate: MALFORMED — "
        + ", ".join(f"#{i.number}" for i in unlabelled)
        + f" lack(s) the `{_TRACKER_LABEL}` label the merge gate validates "
        f"on, so the parent CANNOT merge against them {consequence}. {remedy}",
        file=sys.stderr,
    )


def report_duplicates(duplicates: list[TrackerIssue], parent_pr: int, head: str) -> int:
    print(
        f"check_deferral_duplicate: DUPLICATE — the deferral of PR #{parent_pr} "
        f"at {head} is ALREADY tracked by {_names(duplicates)}. Do not file a second issue: "
        "another session is likely live on it. Comment on the existing tracker, "
        "or stand down.",
        file=sys.stderr,
    )
    report_unlabelled(
        duplicates,
        consequence="as they stand",
        remedy="Add the label to the existing tracker rather than filing a new one.",
    )
    return 2


def report_closed_duplicates(duplicates: list[TrackerIssue], parent_pr: int, head: str) -> int:
    """Refuse on a tracker that was already filed AND already resolved.

    Exit 2, same as the open-duplicate path, because the ACTION is the same —
    do not file. The MESSAGE differs because the two refusals mean opposite
    things about the work: an OPEN duplicate says someone is probably doing it,
    a CLOSED one says it is already DONE and on ``main``. It also says where to
    look, because an agent that can still SEE the finding otherwise concludes
    the guard is stale and files anyway.
    """
    print(
        f"check_deferral_duplicate: DUPLICATE (RESOLVED) — the deferral of PR "
        f"#{parent_pr} at {head} was ALREADY filed AND already resolved: "
        f"{_names(duplicates)} cite(s) this exact (parent, Source SHA) and is/are CLOSED. "
        "Do NOT file a second tracker: the fix for these findings is already "
        "on `main` — read the closed tracker and the PR that resolved it "
        "first. If a finding genuinely survives that fix, it is a NEW finding "
        "and it needs a NEW review round on a NEW head; a second tracker on "
        "the SAME Source SHA can only ever be a duplicate, because the Source "
        "SHA is what identifies the verdict.",
        file=sys.stderr,
    )
    return 2


def restamp_instructions(issue: TrackerIssue, parent_pr: int, head: str, repo: str) -> str:
    """How to re-stamp ``issue`` onto ``head`` in ``repo``: the tool if present, else the ``gh`` steps.

    Every command names ``--repo`` explicitly: the check may have been run with
    ``--repo`` from a different checkout, and a bare ``gh issue edit <N>`` would
    then edit the CURRENT checkout's issue of the same number.
    """
    target = shlex.quote(repo)
    if RESTAMP_TOOL.is_file():
        return (
            f"    python3 scripts/deferral_restamp.py --repo {target} --pr {parent_pr} "
            f"--head {head} --issue {issue.number}"
        )
    return (
        f"    gh issue view {issue.number} --repo {target} --json state,labels,body   "
        "# must be OPEN and deferred-medium-labelled\n"
        f"    gh issue edit {issue.number} --repo {target} --body-file <file>   "
        f"# **Source SHA:** `{head}`, plus this round's findings appended under "
        f"`## Round <k> — {head}`\n"
        f"    gh pr comment {parent_pr} --repo {target} --body-file <file>   "
        f"# fresh `MEDIUMs deferred to issue #{issue.number}` cross-link carrying "
        f"**Source SHA:** `{head}`"
    )


def _print_restamp_commands(candidates: list[TrackerIssue], parent_pr: int, head: str, repo: str) -> None:
    """One ready-to-run re-stamp recipe per candidate, naming the SHA it cites now."""
    for issue in candidates:
        cited = ", ".join(parse_source_shas(issue.body))
        print(
            f"  #{issue.number} ({issue.title}) cites Source SHA {cited}; "
            f"the head asked about is {head}. Re-stamp it with:\n"
            + restamp_instructions(issue, parent_pr, head, repo),
            file=sys.stderr,
        )


def report_restamp_candidates(candidates: list[TrackerIssue], parent_pr: int, head: str, repo: str) -> int:
    print(
        f"check_deferral_duplicate: RE-STAMP CANDIDATE — PR #{parent_pr} "
        f"already has an OPEN deferral tracker citing an EARLIER round's "
        f"Source SHA, so the deferral at {head} is a REPEAT round. Do NOT file "
        "a second tracker and do NOT stand down: the existing tracker must be "
        "RE-STAMPED to this head, with this round's findings appended under a "
        "`## Round <k>` heading.",
        file=sys.stderr,
    )
    _print_restamp_commands(candidates, parent_pr, head, repo)
    # An unlabelled tracker cannot let the parent merge even once re-stamped,
    # so the label goes on as part of the re-stamp.
    report_unlabelled(
        candidates,
        consequence="even after a re-stamp",
        remedy="Add the label to the existing tracker as part of the re-stamp rather than filing a new one.",
    )
    return 3


def report_mention_only(candidates: list[TrackerIssue], parent_pr: int) -> None:
    """Name mention-only trackers on the FILING path, without blocking it."""
    if not candidates:
        return
    print(
        f"check_deferral_duplicate: NOTE — {len(candidates)} OPEN deferral "
        f"tracker(s) mention #{parent_pr} in prose but do NOT declare it as "
        "their parent (no producer title and no `Parent PR:` line), so none is a re-stamp candidate "
        "and filing is correct. Listed so a genuinely mis-phrased tracker is "
        "visible rather than silently skipped:",
        file=sys.stderr,
    )
    for issue in candidates:
        print(f"  #{issue.number} ({issue.title})", file=sys.stderr)


def report_claimed(parent_pr: int, head: str, detail: str) -> int:
    print(
        f"check_deferral_duplicate: CLAIMED — another session on this host is "
        f"already filing the deferral of PR #{parent_pr} at {head} ({detail}). "
        "Stand down, or wait for it to publish the tracker.",
        file=sys.stderr,
    )
    return 2


def report_ok(repo: str, parent_pr: int, head: str, token: str) -> int:
    """The green, naming the SAME repository the claim was acquired under.

    Dropping ``--repo`` from the release hint meant that, run verbatim from
    outside that repo, the release resolved a DIFFERENT current repo, missed,
    and left the claim held for its full TTL (#6059). The earlier-round clause
    names the OPEN population only, because the re-stamp question is never
    asked of a closed tracker.

    READ THIS SENTENCE RENDERED, NEVER AS FRAGMENTS: it is built from
    concatenated f-strings, and deleting one leaves a sentence that still reads
    grammatically while saying something else (#10201). The test asserts the
    whole rendered sentence for that reason.
    """
    print(
        f"check_deferral_duplicate: OK — no {_TRACKER_LABEL} tracker, OPEN or "
        f"CLOSED, cites PR #{parent_pr} at {head}, no OPEN one names it at an "
        f"earlier round, and this session now holds the pickup claim "
        f"(token {token}). Release it once the tracker exists with: "
        f"--repo {repo} --pr {parent_pr} --head {head} --release "
        f"--claim-token {token}"
    )
    return 0
