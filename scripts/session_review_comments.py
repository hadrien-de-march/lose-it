"""What the review job's own comments and statuses say of a pull request, and what a lent review may not close.

The review job reads it for check 17, and ``prepare --lent`` before a review is paid for: both ask ``open_for_lender``.
Python 3.8 and the standard library only.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

import session_review_records as records
from session_review_answer import BLOCKING, SEVERE
from session_review_brief import Earlier

VERDICT_STATUS = "agent-review/verdict"
#: How the note starts that a repository's own review job may leave when it uses a verdict once more. hstack's job posts
#: that verdict again instead, with its own run.
REUSED = "<!-- agent-review-verdict-reuse v1 -->"
#: The status of a head follows its commit to a new pull request, and its comment does not.
MOVED = ("If that review ran on another pull request, make a new commit first (git commit --amend --no-edit "
         "--date=now), then a new branch and a new pull request; if it ran here, a founder decides")


@dataclass(frozen=True)
class Told:
    """What GitHub holds about the reviews of one change."""

    pr: int
    head: str
    comments: tuple[Mapping[str, object], ...]
    #: The records of the change's whole life.
    whole: records.Records
    #: The statuses of every head the branch ever had, by its first 12 characters.
    all_statuses: Mapping[str, Sequence[Mapping[str, object]]] = field(default_factory=dict)


def _field(body: str, name: str) -> str:
    match = re.search(rf"^\*\*{re.escape(name)}:\*\*\s*`?([^`\n]*)`?", body, re.M)
    return match.group(1).strip() if match else ""


def _of_job(told: Told, start: str = "## Agent Review") -> list[Mapping[str, object]]:
    """The job's own comments on this pull request that begin with *start*, its verdicts by default, oldest first."""
    found = []
    for comment in told.comments:
        user = comment.get("user")
        by_job = isinstance(user, Mapping) and user.get("login") == records.BOT
        if by_job and str(comment.get("body") or "").lstrip().startswith(start):
            found.append(comment)
    return found


def verdict_comments(told: Told) -> list[str]:
    """The bodies of the job's own verdict comments on this pull request, oldest first."""
    return [str(comment["body"]) for comment in _of_job(told)]


def _unexplained(failed: Sequence[Mapping[str, object]], comments: Sequence[str]) -> int:
    """How many of the failed statuses have no comment. Each comment explains one of its attempt or its run, and the
    narrow ones choose first: a review that waited for GitHub names its run and job, no attempt. One that names no run
    explains nothing beside one that does. Where none does, each explains any one failure."""
    left = [(run[1], run[2]) if run else ("", "") for run in (
        re.search(r"\brun=([0-9]+) attempt=([0-9]+)\b", str(item.get("description") or "")) for item in failed)]
    named = [re.search(r"/actions/runs/([0-9]+)(?:/job/[0-9]+)?(?: \(attempt ([0-9]+)\))?", _field(body, "Run"))
             for body in comments]
    ends = [(one[1], one[2] or "") for one in named if one] or [("", "")] * len(named)
    for run, attempt in sorted(ends, key=lambda one: not one[1]):
        hit = next((one for one in left if run in ("", one[0]) and attempt in ("", one[1])), None)
        if hit:
            left.remove(hit)
    return len(left)


def _reused(told: Told, head: str) -> int:
    """The job's notes that it used a blocking verdict on *head* once more, where that verdict's comment still stands:
    such a second failure has no comment of its own."""
    ids = {str(comment.get("id")) for comment in _of_job(told)}
    notes = [str(comment["body"]).lstrip() for comment in _of_job(told, REUSED)]
    return sum(_field(note, "Reuse head").startswith(head) and _field(note, "Reuse verdict") == "FAIL"
               and _field(note, "Reused comment") in ids for note in notes)


def verdict_is_gone(told: Told, head: str, statuses: Sequence[Mapping[str, object]], comments: Sequence[str]) -> bool:
    """Whether a failed review of *head* (12 characters or more) has no comment that explains it.

    A job that DID NOT RUN, or that ended INFRASTRUCTURE, reviewed nothing. Every other failure needs a comment of its
    own.
    """
    failed = [item for item in statuses if item.get("context") == VERDICT_STATUS and item.get("state") == "failure"
              and not str(item.get("description") or "").startswith("Agent Review DID NOT RUN")]
    here = [body for body in comments if _field(body, "SHA").startswith(head)]
    ends = [body for body in here if re.match(r"\s*## Agent Review \S+ INFRASTRUCTURE\s*$", body.split("\n", 1)[0])
            or "FAIL" in body.split("\n", 1)[0]]
    return _unexplained(failed, ends) > _reused(told, head)


def count(body: str, *levels: str) -> int:
    return sum(int(number) for number in re.findall(rf"^### (?:{'|'.join(levels)}) \((\d+)\)", body, re.M))


def by_server(body: str) -> bool:
    return _field(body, "Used reviewer") != "session"


def server_severe(comments: Iterable[str]) -> bool:
    """Whether a server reviewer's verdict among these comments has a HIGH or a design conflict."""
    return any(count(body, *SEVERE) and by_server(body) for body in comments)


def statuses_of(api: records.Api, repo: str, heads: Iterable[str]) -> dict[str, list[dict[str, object]]]:
    """The statuses of each of these commits: nobody can delete one, so a failed review of an old head stays known."""
    return {head: records.pages(api, f"repos/{repo}/commits/{head}/statuses") for head in dict.fromkeys(heads)}


def _patches(told: Told) -> dict[str, str]:
    """The change that each recorded push of a head held."""
    return {one.head12: one.patch12 for one in told.whole.pushes if one.patch12}


def _a_block_is_unsaid(told: Told, failed: list[str]) -> bool:
    """Whether the records hold more blocked patches of this pull request than its comments speak of. The push records
    say which heads had the same patch: two comments about one patch never stand for two blocks."""
    patch_of = _patches(told)
    ours = [block for block in told.whole.blocks if block.pr == told.pr]
    from_server = [block for block in ours if block.by == "server" and block.severity == "H"]
    severe = [body for body in failed if by_server(body) and count(body, *SEVERE)]
    for blocks, bodies in ((ours, failed), (from_server, severe)):
        heads = {_field(body, "SHA")[:12] for body in bodies}
        if len({block.patch12 for block in blocks}) > len({patch_of.get(head, head) for head in heads}):
            return True
    return False


def _on_this_patch(told: Told, patch12: str, failed: Iterable[str]) -> str | None:
    """A verdict that found something in exactly this change, by the push records: a verdict from before session
    reviews, or from a job that stopped early, left no block record."""
    patch_of = _patches(told)
    for head in (_field(body, "SHA")[:12] for body in failed):
        if head == told.head[:12] or patch_of.get(head) == patch12:
            return f"a review of head {head} found something in this same patch: it has to change first"
        if head not in patch_of:
            return f"no push record names the change of head {head}, so nobody can say that its finding was repaired"
    return None


def open_for_lender(told: Told, patch12: str, added: Collection[str], earlier: Iterable[Earlier]) -> str | None:
    """A lent review may close what was found on another patch of this pull request, for its brief holds those findings
    and check 11 wants each one graded; one that it calls open makes its verdict a FAIL. It closes nothing on the same
    patch or of another pull request, no design conflict, whoever found it, and nothing whose comment is gone or was
    edited: its brief would not hold what was found."""
    comments = verdict_comments(told)
    failed = [body for body in comments if count(body, *BLOCKING)]
    for block in told.whole.blocks:
        if block.patch12 == patch12:
            return f"this same patch was blocked (recorded on #{block.pr}): it has to change first"
        if block.pr != told.pr and set(block.lines) & set(added):
            return f"a line flagged on #{block.pr} is still added here"
    if any(count(body, "DESIGN_CONFLICT") for body in failed) or any(
            item.severity == "DESIGN_CONFLICT" for item in earlier):
        return "an earlier review found a design conflict: a founder decides it"
    if any(item.get("updated_at") != item.get("created_at") for item in _of_job(told)):
        return "a verdict comment was edited after the review job wrote it"
    if same := _on_this_patch(told, patch12, failed):
        return same
    if _a_block_is_unsaid(told, failed):
        return "a verdict that blocked an earlier head has no comment any more"
    gone = [head for head, statuses in told.all_statuses.items() if verdict_is_gone(told, head, statuses, comments)]
    return f"head {gone[0]} has a failed review whose comment is gone from this pull request. {MOVED}" if gone else None
