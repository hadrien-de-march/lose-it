"""Who may lend a review: a session that neither pushed the change nor reviewed it as its own (docs/session-review.md).

Used by ``prepare --lent`` on the lender's machine and by check 20 of the review job. Every rule reads the records and
GitHub's own list of a branch's pushes, never what the lender says of itself. A record only ever adds a session to
those of the change, and a push that nobody recorded leaves the author unknown: then no review is lent.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from session_review_github import Api, ApiError, ReadList, branch_heads, pages
from session_review_records import NO_PATCH, Records, branch8, read_records, short

PUSHED = "python3 scripts/session_review.py pushed --head"
DAYS_READ = 8
#: Who pushed is read back to the change's first day, at two or more calls for each day.
MAX_DAYS = 60
#: GitHub lists no more commits of one pull request.
MAX_COMMITS = 250


@dataclass(frozen=True)
class Subject:
    """The reviewed change as the records name it."""

    pr: int
    head12: str
    patch12: str
    branch8: str
    #: Every commit from the merge base to the head, on whatever branch it was pushed first.
    commits: frozenset[str] = frozenset()
    #: Every head GitHub ever had on the branch, oldest first.
    heads: tuple[str, ...] = ()
    #: Why the two above cannot be known; then nobody lends.
    unknown: str = ""


def _epoch(text: object) -> float:
    return datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def days_to_read(times: list[float], now: float) -> int:
    """The days of records that cover the life of a change, from the oldest of *times*."""
    return max(DAYS_READ, int((now - min(times)) // 86400) + 2)


def _made(row: Mapping[str, object]) -> float:
    """When a commit was first written: an amended or rebased one keeps its author's date."""
    commit = row.get("commit")
    both = [commit.get(role) for role in ("author", "committer")] if isinstance(commit, Mapping) else [None]
    return min(_epoch(who.get("date") if isinstance(who, Mapping) else None) for who in both)


def read_change(api: Api, repo: str, number: int, pull: Mapping[str, object], patch_id: str,
                now: float, read: ReadList = pages) -> tuple[Subject, Records]:
    """The change, and the records of its whole life, each day's list through *read*."""
    change, days = read_subject(api, repo, number, pull, patch_id, now)
    return change, read_records(api, repo, now, days, read=read)


def read_subject(api: Api, repo: str, number: int, pull: Mapping[str, object], patch_id: str,
                 now: float) -> tuple[Subject, int]:
    """The change with everything GitHub knows of its pushes, and the days of records that cover its life: since the
    pull request, the branch's first push or the oldest commit, whichever came first."""
    head = pull.get("head")
    if not isinstance(head, Mapping):
        raise ValueError(f"GitHub's answer about #{number} names no head")
    name = str(head["ref"])
    what = (number, short(str(head["sha"])), short(patch_id), branch8(name))
    source = head.get("repo")
    if not isinstance(source, Mapping) or source.get("full_name") != repo:
        return Subject(*what, unknown=f"its branch is not in {repo}"), DAYS_READ
    try:
        pushes = branch_heads(api, repo, name)
        if head["sha"] not in {sha for sha, _at in pushes}:
            return Subject(*what, unknown="GitHub's list of the branch's pushes does not hold its head"), DAYS_READ
        rows = pages(api, f"repos/{repo}/pulls/{number}/commits")
        if len(rows) >= MAX_COMMITS:
            return Subject(*what, unknown=f"GitHub lists only {MAX_COMMITS} commits of it"), DAYS_READ
        days = days_to_read([_epoch(pull["created_at"]), *(at for _sha, at in pushes), *map(_made, rows)], now)
    except (ApiError, ValueError) as error:
        return Subject(*what, unknown=f"GitHub does not say who pushed it: {error}"), DAYS_READ
    if days > MAX_DAYS:
        return Subject(*what, unknown=f"its oldest push or commit is over {MAX_DAYS} days old"), DAYS_READ
    return Subject(*what, frozenset(short(str(row["sha"])) for row in rows),
                   tuple(short(sha) for sha, _at in pushes)), days


def own_sessions(known: Records, what: Subject) -> frozenset[str]:
    """The sessions of the change: each that pushed to its branch, each that pushed one of its commits or the same
    change anywhere, and each that started a review of it, or had one judged, as its owner. The commits and changes
    that an earlier push of the branch held count too. A verdict whose start is not known counts as an owner's."""
    lent = {start.run_id for start in known.starts if start.lent}
    ours = [one for one in known.pushes if one.branch8 == what.branch8]
    commits = {what.head12, *what.commits, *what.heads, *(commit for one in ours for commit in one.commits)}
    patches = {what.patch12, *(one.patch12 for one in ours)} - {"", NO_PATCH}
    pushed = {one.session8 for one in known.pushes if one.branch8 == what.branch8 or one.patch12 in patches
              or not commits.isdisjoint((one.head12, *one.commits))}
    started = {one.session8 for one in known.starts
               if not one.lent and (one.branch8 == what.branch8 or one.patch12 == what.patch12)}
    judged = {one.session8 for one in known.verdicts
              if one.run_id not in lent and (one.pr == what.pr or one.patch12 == what.patch12)}
    return frozenset(pushed | started | judged)


def lent_problem(known: Records, what: Subject, lender8: str, before: float | None = None) -> str | None:
    """Why *lender8* may not lend a review of this change, None when it may.

    Every head the branch ever had needs a record of its push, for each may have had another author. A record counts
    when it is older than the review (*before*, in epoch seconds), since a later one could be made to fit the lender,
    and when the push itself or the pusher's own log stands behind it.
    """
    if what.unknown:
        return f"who wrote this change cannot be known: {what.unknown}"
    if lender8 in own_sessions(known, what):
        return f"session {lender8} pushed or reviewed this change as its own: another one lends"
    if any(one.session8 == lender8 and (one.partial or not one.patch12) for one in known.pushes):
        return (f"session {lender8} pushed a branch whose record does not name its change and every commit, so it may "
                "have pushed one of this change: another one lends")
    recorded = [one for one in known.pushes if one.branch8 == what.branch8 and (before is None or one.at <= before)]
    seen = {one.head12 for one in recorded if not one.unseen}
    for head in dict.fromkeys((*what.heads, what.head12)):
        if head not in seen:
            by_hand = "its record was written by hand, and nothing shows that push; " if any(
                one.head12 == head for one in recorded) else ""
            return (f"no push record of {head}: {by_hand}the session that pushed it runs `{PUSHED} {head}` in a "
                    "checkout of the branch, then lend again")
    return None
