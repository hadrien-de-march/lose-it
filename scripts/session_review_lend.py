"""A review lent to another session's pull request (docs/session-review.md): what it reads, and who may lend it."""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from session_review_brief import Earlier
from session_review_comments import Told, open_for_lender, statuses_of
from session_review_git import PinnedDiff, merge_base, neutral_repo, pinned_diff
from session_review_github import ReadList, read_once
from session_review_kept import kept_pages
from session_review_lent import Subject, lent_problem, read_change
from session_review_merge import added_line_hashes
from session_review_pushes import commits_in_log, pushes_in_log, recorded_here
from session_review_records import Api, Records, pages, session8, short
from session_review_worktree import (
    MAIN,
    Here,
    Refused,
    checkout_root,
    fetch_main,
    repo_name,
    this_session,
)


@dataclass(frozen=True)
class Pull:
    """The title, body and earlier comments the reviewer is told about."""

    title: str
    body: str
    comments: tuple[dict[str, object], ...] = ()


@dataclass(frozen=True)
class Theirs:
    """A pull request of another session, as ``prepare --lent`` reads it."""

    here: Here
    number: int
    facts: Mapping[str, object]


def _part(facts: object, *keys: str) -> object:
    for key in keys:
        facts = facts.get(key) if isinstance(facts, Mapping) else None
    return facts


def their_pull(api: Api, number: int, start: Path | None = None) -> Theirs:
    """The live pull request, its commits fetched into this checkout: no branch is created or switched."""
    root, session = checkout_root(start), this_session()
    repo = repo_name(root)
    facts = api("GET", f"repos/{repo}/pulls/{number}", None)
    if not isinstance(facts, Mapping) or facts.get("state") != "open":
        raise Refused(f"#{number} is not an open pull request of {repo}")
    head, branch = str(_part(facts, "head", "sha")), str(_part(facts, "head", "ref"))
    if _part(facts, "base", "ref") != MAIN or _part(facts, "head", "repo", "full_name") != repo:
        raise Refused(f"#{number} does not go from a branch of {repo} to {MAIN}: only the server reviews it")
    main_sha = fetch_main(root, f"refs/heads/{branch}")
    here = Here(root, repo, branch, head, main_sha, merge_base(root, main_sha, head), head, session)
    return Theirs(here, number, facts)


@dataclass(frozen=True)
class Known:
    """Another session's change and the records of its whole life, as the review job reads them too; *read* holds the
    lists behind them for the rest of this command."""

    change: Subject
    whole: Records
    read: ReadList


def refuse_own(theirs: Theirs, api: Api, now: float) -> Known:
    """Raise unless this session is a stranger to the change, by GitHub's records and by this machine's: its own log
    and the records of its pushes, whatever their age."""
    here = theirs.here
    with neutral_repo(here.root) as repo:
        patch = pinned_diff(repo, here.base, here.head).patch_id
    read = read_once(kept_pages)
    change, whole = read_change(api, here.repo, theirs.number, theirs.facts, patch, now, read)
    if pushes_in_log(here.session_id, here.branch) or recorded_here(
            here, {change.head12, *change.commits, *change.heads}):
        raise Refused(f"this session pushed #{theirs.number}: another session has to lend its review")
    made = tuple(commits_in_log(here.session_id))
    if any(sha.startswith(made) for sha in (*change.commits, change.head12)):
        raise Refused(f"this session wrote a commit of #{theirs.number}: another session has to lend its review")
    problem = lent_problem(whole, change, session8(here.session_id))
    if problem:
        raise Refused(f"#{theirs.number}: {problem}")
    return Known(change, whole, read)


def read_theirs(api: Api, theirs: Theirs) -> tuple[Pull, Known]:
    """What a lent review is told of the pull request, and its change, once this session may lend one."""
    known = refuse_own(theirs, api, time.time())
    comments = tuple(pages(api, f"repos/{theirs.here.repo}/issues/{theirs.number}/comments"))
    return Pull(str(theirs.facts.get("title") or ""), str(theirs.facts.get("body") or ""), comments), known


def refuse_open(api: Api, theirs: Theirs, pull: Pull, known: Known, diff: PinnedDiff,
                earlier: Iterable[Earlier]) -> None:
    """Raise when check 17 of the review job would refuse the lent review, before one is paid for."""
    here = theirs.here
    told = Told(theirs.number, here.head, pull.comments, known.whole, statuses_of(api, here.repo, known.change.heads))
    problem = open_for_lender(told, short(diff.patch_id), added_line_hashes(diff.changes), earlier)
    if problem:
        raise Refused(f"#{theirs.number}: {problem}")


def after_lent(number: int, run_id: str, first: bool = True) -> str:
    """What the lender does once its reviewer has ended; *first*: the tests come before the merge."""
    when = "once its tests are green" if first else "at once, for its tests run after the merge"
    return (f"Its evidence is sent by itself when it ends. Then tell the session of #{number} what it found. The "
            f"review job reads it at its next run: {when}, that session reruns the job Agent PR Review of this "
            "head (gh run rerun RUN --job JOB).\n"
            "If the launch answers that the agent type is not found, give the review up; a session started later "
            f"can lend one:\n  python3 scripts/session_review.py abandon {run_id} --reason type-missing")
