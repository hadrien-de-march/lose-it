"""Split out of medium_defer_watchdog to keep both under the size cap (#1489); medium_defer_watchdog
re-exports these names.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from _tracker_commit_close import CommitCloseError, commit_closing_prs

from codex_own_pr._closing_refs_row import view_with_closing_refs
from codex_own_pr._daemon_orchestrate_defer import (
    OrchestrateDeferError,
)
from codex_own_pr._mdw_config import (
    _ATX_HEADING_RE,
    _FINDING_RECORD_RE,
    _TRACKER_SEVERITY_HEADING_LEVEL,
    _TRACKER_SEVERITY_HEADING_RE,
    _TRACKING_FINDINGS_HEADING_LEVEL,
    _TRACKING_FINDINGS_HEADING_RE,
    GhRunner,
    _fence_mask,
    _gh_json,
)
from codex_own_pr._mdw_policy import (
    _markdown_sections,
)

if TYPE_CHECKING:
    pass


def _closed_tracker_has_merged_fix(
    run_gh: GhRunner,
    *,
    repo: str,
    issue_number: int,
    current_review_published_at: str,
) -> bool:
    """Prove that GitHub closed a tracker through a merged fix PR.

    A manual issue close has the same ``CLOSED`` state as an automatically
    resolved tracker but does not mean any code landed. Two closure paths
    count as proof, and each candidate PR is re-read so only a genuinely
    MERGED PR opened after the current review discharges the tracker:

    * GitHub's ``closedByPullRequestsReferences`` connection — populated only
      when the closing keyword sits in the PR BODY.
    * The ``closed`` timeline event's ``commit_id`` — a closing keyword in the
      squash COMMIT MESSAGE closes the issue through a commit and leaves the
      connection empty. Without this path every such resolution read as
      unproven and the next sweep re-filed a duplicate tracker (hstack#1677).

    A close with neither (a manual close) or missing/malformed closure
    metadata is not proof.
    """

    issue = _gh_json(run_gh, ["issue", "view", str(issue_number), "--repo", repo, "--json", "state"])
    if not isinstance(issue, dict) or str(issue.get("state") or "").upper() != "CLOSED":
        return False
    issue = view_with_closing_refs(run_gh, issue, repo=repo, number=issue_number)  # GraphQL: hstack#6193

    def discharges(candidate: tuple[str, int]) -> bool:
        return _closing_pr_discharges(
            run_gh,
            closing_repo=candidate[0],
            number=candidate[1],
            issue_number=issue_number,
            current_review_published_at=current_review_published_at,
        )

    if any(map(discharges, _connection_closing_prs(issue, repo=repo))):
        return True
    # The commit path is consulted only when the connection proved nothing,
    # so a body-keyword close costs no extra requests.
    return any(
        map(discharges, _commit_closing_prs(run_gh, repo=repo, issue_number=issue_number))
    )


def _connection_closing_prs(
    issue: dict[str, object], *, repo: str
) -> list[tuple[str, int]]:
    """``(repo, number)`` of each PR in ``closedByPullRequestsReferences``."""

    closing_refs = issue.get("closedByPullRequestsReferences")
    if not isinstance(closing_refs, list):
        return []
    found: list[tuple[str, int]] = []
    for ref in closing_refs:
        if not isinstance(ref, dict):
            continue
        number = ref.get("number")
        if isinstance(number, bool) or not isinstance(number, int):
            continue
        closing_repo = repo
        repository = ref.get("repository")
        if isinstance(repository, dict):
            repo_name = str(repository.get("name") or "").strip()
            owner = repository.get("owner")
            owner_login = (
                str(owner.get("login") or "").strip()
                if isinstance(owner, dict)
                else ""
            )
            if repo_name and owner_login:
                closing_repo = f"{owner_login}/{repo_name}"
        found.append((closing_repo, number))
    return found


def _commit_closing_prs(
    run_gh: GhRunner, *, repo: str, issue_number: int
) -> list[tuple[str, int]]:
    """``(repo, number)`` of each merged PR whose commit closed the issue.

    The one shared reading (``_tracker_commit_close.commit_closing_prs``, the
    guarded merge reads it too): empty for a manual close; a failed read refuses.
    """

    try:
        found = commit_closing_prs(run_gh, repo=repo, issue_number=issue_number)
    except CommitCloseError as exc:
        raise OrchestrateDeferError(
            f"cannot verify CLOSED tracker #{issue_number}: {exc}; refusing to "
            "create a replacement tracker without authoritative closure state"
        ) from exc
    return [(close.repo, close.number) for close in found]


def _closing_pr_state(
    run_gh: GhRunner, *, closing_repo: str, number: int, issue_number: int
) -> object:
    """Fetch ``closing_repo#number``'s state/mergedAt/createdAt, or raise.

    Returned as ``object`` (matching ``_gh_json``'s own declared type) rather
    than ``dict[str, object]`` -- gh's JSON output is not narrowed here, so
    the caller's ``isinstance(closing_pr, dict)`` check remains the actual
    guard against a non-dict response (agent-review MEDIUM on hstack#2071).
    """
    try:
        return _gh_json(
            run_gh,
            [
                "pr", "view", str(number), "--repo", closing_repo,
                "--json", "state,mergedAt,createdAt",
            ],
        )
    except OrchestrateDeferError as exc:
        raise OrchestrateDeferError(
            f"cannot verify CLOSED tracker #{issue_number}: closing PR "
            f"{closing_repo}#{number} lookup failed: {exc}; refusing to "
            "create a replacement tracker without authoritative closure "
            "state"
        ) from exc


def _closing_pr_discharges(
    run_gh: GhRunner,
    *,
    closing_repo: str,
    number: int,
    issue_number: int,
    current_review_published_at: str,
) -> bool:
    """Whether ``closing_repo#number`` is MERGED and opened after the review."""
    closing_pr = _closing_pr_state(
        run_gh, closing_repo=closing_repo, number=number, issue_number=issue_number
    )
    return (
        isinstance(closing_pr, dict)
        and str(closing_pr.get("state") or "").upper() == "MERGED"
        and bool(str(closing_pr.get("mergedAt") or "").strip())
        and bool(str(closing_pr.get("createdAt") or "").strip())
        # GitHub exposes both timestamps at one-second precision. Equality
        # cannot prove the fixer was opened after the effective review
        # publication (especially when an older comment was edited), so
        # fail closed unless the fixer is strictly later.
        and str(closing_pr.get("createdAt") or "").strip()
        > current_review_published_at
    )


def _canonical_findings_block(body: str, *, issue_number: int) -> str | None:
    """The canonical ``## Source <mode> findings`` wrapper, or ``None``.

    Only an H1 or H2 ends it — the wrapper legitimately CONTAINS the
    ``### HIGH``/``### MEDIUM``/``### LOW`` structural headings
    ``_findings_blocks`` emits in multi-severity mode, so ending it at ``###``
    would truncate a mixed-ultramerge tracker to its first severity.
    """
    canonical = [
        section
        for _heading, section in _markdown_sections(
            body,
            opener=_TRACKING_FINDINGS_HEADING_RE,
            opener_level=_TRACKING_FINDINGS_HEADING_LEVEL,
            closing_level=2,
        )
    ]
    if len(canonical) == 1:
        return canonical[0]
    if canonical:
        # Two wrappers is a malformed tracker, not an alternative layout. It is
        # DETECTED here, so it must not leave as an ordinary non-match: that
        # files a duplicate beside an issue which already carries the right
        # parent, SHA and findings, and reports success while doing it.
        #
        # Raising rather than warning is the house rule (CLAUDE.md "Fail more —
        # no hidden failures"): corruption in the artifact this watchdog exists
        # to reconcile needs a human, so the run must exit non-zero and name the
        # issue. ``main`` catches this PER PR, so a sweep still processes the
        # rest and reports the failure count.
        raise OrchestrateDeferError(
            f"issue #{issue_number} is a malformed tracker: it has "
            f"{len(canonical)} '## Source <mode> findings' sections and a "
            f"tracker has exactly one. Refusing to guess which one records the "
            f"deferral — fix the issue body to a single section."
        )
    return None


def _hand_filed_findings_block(body: str, *, issue_number: int) -> str | None:
    """Every hand-filed severity section's contents, concatenated, or ``None``.

    A hand-filed section holds bullets and nothing else, so ANY heading ends it
    — ``#### Evidence`` included. Stopping only at ``#{1,3}`` appended the whole
    evidence section to the last finding record, so identity matching failed and
    a duplicate was filed beside the real tracker (hstack#1526).
    """
    collected: list[str] = []
    for heading, section in _markdown_sections(
        body,
        opener=_TRACKER_SEVERITY_HEADING_RE,
        opener_level=_TRACKER_SEVERITY_HEADING_LEVEL,
        closing_level=6,
    ):
        declared = heading.group("count")
        # Counted line by line: ``_FINDING_RECORD_RE`` is anchored with ``^``/``$``
        # and compiled WITHOUT ``re.M``, so ``findall`` over a multi-line block
        # matches only at the very start and reported 0 for every real section.
        #
        # ``strip`` because Markdown indents a bullet freely — a hand-filed
        # ``### MEDIUM (1)`` whose bullet carries two leading spaces renders as
        # one finding, and counting the RAW line called it zero and aborted the
        # sweep on a well-formed tracker (hstack#1517 review MEDIUM).
        bullets = sum(
            1 for line in section.splitlines() if _FINDING_RECORD_RE.match(line.strip())
        )
        if declared is not None and int(declared) != bullets:
            # Contradictory tracker data. Guessing which side is right is how a
            # ``(0)`` heading with a matching bullet got accepted as a tracker;
            # refuse and name the issue so it can be repaired.
            raise OrchestrateDeferError(
                f"issue #{issue_number} declares {declared} finding(s) in a "
                f"severity heading but records {bullets} bullet(s) under it. "
                "Refusing to guess which is authoritative — fix the issue body so "
                "the count matches its findings"
            )
        collected.append(section)
    return "\n".join(collected) if collected else None


def _bare_bullet_findings_block(body: str) -> str | None:
    """Finding bullets written under no heading at all, or ``None``.

    The layout that makes the set exhaustive. ``own-pr.md`` step 1 requires a
    tracker body to carry the Source SHA, every deferred finding's ``file:line``
    verbatim, and a link to the parent — it does NOT require a heading over
    them, and ``guarded-gh-pr-merge.sh`` accepts the tracker on exactly that
    contract (its ``_extract_finding_records`` scans the whole body,
    citation-anchored, ending each record at the next heading). So a tracker
    written to the documented minimum UNBLOCKED the parent merge and was
    invisible here, and the watchdog filed a duplicate beside it minutes later —
    on every deferral in one consumer (hstack#1865; ToDoVibeManager #9 and #10
    carry byte-identical bullets and differ only in that #10 has the heading).

    Collection starts at the first finding bullet, so the preamble that gate
    also ignores cannot reach ``_finding_records`` as orphaned prose, and ENDS
    at the next heading — it does not resume after one. That is the boundary
    ``_hand_filed_findings_block`` already applies for the same reason: the
    prose a tracker writes below its findings (evidence, the parent link, the
    fix it intends) is not a finding, and folding an ``#### Evidence`` section
    into the last record is precisely what filed duplicates before hstack#1526.
    The merge gate can afford to read on past a heading because it tests a
    SUBSET — extra records there are harmless — while identity here is exact
    multiset equality, so one incidental citation-shaped bullet would reject a
    correct tracker. Fences are honoured for both decisions: a ``#`` inside one
    is code, not a heading, and so is a bullet.

    What is lost is a tracker that resumes its findings after a heading, which
    then reads as not-a-match: a visible duplicate, never a dropped finding.
    """

    collected: list[str] = []
    collecting = False
    for line, in_fence in zip(body.splitlines(), _fence_mask(body), strict=True):
        is_heading = not in_fence and _ATX_HEADING_RE.match(line) is not None
        if collecting:
            if is_heading:
                break
            collected.append(line)
        elif not is_heading and not in_fence:
            collecting = _FINDING_RECORD_RE.match(line.strip()) is not None
            if collecting:
                collected.append(line)
    return "\n".join(collected) if collected else None


def _tracker_findings_block(body: str, *, issue_number: int) -> str | None:
    """The findings a tracker records, whichever layout it was written in.

    Canonical producers wrap them in exactly one ``## Source <mode> findings``
    section, and that stays the preferred read so every existing tracker parses
    byte-identically to before. A HAND-filed tracker has no such wrapper: it
    puts ``### MEDIUM (1)`` and its bullets straight in the body, followed by
    prose sections of its own. Passing that whole body to ``_finding_records``
    fails closed on the prose, so before hstack#1516 such a tracker could never
    match and the watchdog filed a duplicate beside it.

    The fallback therefore collects ONLY the contents of each severity section,
    stopping at the next heading, and concatenates them. Headings are dropped
    rather than kept because ``_finding_records`` recognises the count-less
    ``### MEDIUM`` form only, while a hand-filed section is usually
    ``### MEDIUM (1)``. Over-collection is safe: the records still have to be a
    multiset match against the authoritative verdict, so a stray bullet makes
    the tracker not-a-match — the direction that files a duplicate, never the
    one that drops a finding.

    A tracker with NEITHER heading form falls through to
    ``_bare_bullet_findings_block``, which reads the bullets where they are.
    Until it existed this function returned ``None`` for such a body, and a
    ``None`` block is not "no findings" to the caller — it is "not a tracker",
    so the duplicate got filed (hstack#1865). With that fallback a body carrying
    findings always yields a block to judge, whatever it wrote around them, and
    whether it IS this head's tracker is left to the one question that decides
    it: does its finding multiset match the verdict's. No layout answers that
    question by itself any more, which is the property the two sites have to
    share — a tracker one of them recognises must not be invisible to the other
    (hstack#1516).
    """
    canonical = _canonical_findings_block(body, issue_number=issue_number)
    if canonical is not None:
        return canonical
    hand_filed = _hand_filed_findings_block(body, issue_number=issue_number)
    if hand_filed is not None:
        return hand_filed
    return _bare_bullet_findings_block(body)
