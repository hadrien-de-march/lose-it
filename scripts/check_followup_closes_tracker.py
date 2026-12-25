#!/usr/bin/env python3
"""A deferral follow-up PR must close its tracker, or declare that it is only a partial (hstack#4371).

A deferral follow-up is titled ``Fix #<N>: ...`` (the real fix of a tracker) or ``Follow-up <severity> from #<parent>``.
One whose body forgets ``Fixes #<N>`` would merge and leave the tracker open although the fix has landed.

THE SIGNAL. GitHub's own parse of the closing keywords (and sidebar links), the GraphQL field
``PullRequest.closingIssuesReferences``, never a Markdown parser written here (hstack#4373).

* ``Fix #<N>: ...``: passes when ``N`` is among the closed issues.
* ``Follow-up <severity> from #<parent>``: the parent is a PR, so the PR must close SOME issue other than the parent.
* A declared partial passes: a line ``Partial: <what remains>`` plus ``Refs #<tracker>``, an ADVISORY line match on the
  body's prose (``body_prose``, not GitHub's reading); it leaves the tracker open on purpose.

THEME TRACKERS (theme-medium-trackers PR 3, ``review.medium_trackers.mode: theme`` at the BASE). A theme tracker holds
one section per parent PR and closes ONCE, when the follow-up naming it with ``Fixes #N`` merges (hstack#5572). In
theme mode, for ANY PR, every theme tracker GitHub says it closes is read: it must be sealed and its ``Sections:
#<parent>, ...`` line must name parents with counted sections there; sections it does not name never hold it. A theme
tracker is known by its title OR its ``**Theme:**`` body marker (``is_theme_tracker``). A follow-up titled after the
TRACKER (``Follow-up MEDIUMs from #<tracker>``) reads that number as the tracker, never as a parent. A theme tracker
named WITHOUT being closed (the title's number, or a ``Refs #N`` of a follow-up or of a PR with a ``Sections:`` line)
is a partial: ``Refs #N`` plus ``Partial:`` when the title names it, a ``Sections:`` line covered by the named trackers
together, and a seal (``_deferral_theme_close.follow_up_refusal``); a ``Sections:`` line naming no tracker is refused.
A fold ledger PR closing legacy per-parent trackers must fold each (``_deferral_theme_fold_lines``, #5474) into an OPEN
tracker of the source's theme (``_deferral_theme_fold_destination``). The theme's other trackers are never read: they
close in any order (founders' decision, 2026-12-22, hstack#5728).
In ``per_parent`` mode (the default) none of this runs. A plain PR passes untouched, and so does one whose title only
mentions a follow-up past its START (ONE MATCHER: ``own_pr_review_state._FOLLOWUP_TITLE_RE``).

WHERE IT READS FROM. per_parent mode reads the title and body from the ``pull_request`` event (``--title-env`` /
``--body-env``, never interpolated into a shell); theme mode reads title, body and closing references from ONE fetched
snapshot, so a retitle after the event cannot skip a lookup. No PR number (a push event) is a no-op that says so; an API
error or an unreadable answer (a null field included) exits 2 naming it, never a pass. The knob
``quality.followup_closes_tracker`` is read from the BASE; needing the event, it is not in ``pr_push.static_preflight``.

Exit codes: 0 satisfied / not a follow-up / disabled / no PR, 1 refused, 2 usage / git / config / API error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gh_backoff  # noqa: E402 — the shared bounded retry (hstack#6720)
from _deferral_theme_close import (  # noqa: E402 — same bootstrap
    PARTIAL_LINE_RE,
    REFS_RE,
    PermissionFor,
    body_prose,
    follow_up_refusal,
    has_sections_line,
    titled_partial_declared,
)
from _deferral_theme_fold_destination import PLACE_QUERY, Place, destination_problems, parse_place  # noqa: E402
from _deferral_theme_fold_lines import per_parent_number  # noqa: E402 — same bootstrap
from _deferral_theme_map import ThemeMapError, read_policy  # noqa: E402 — same bootstrap
from _deferral_theme_sections import ThemeSectionError, is_theme_tracker, repo_permission  # noqa: E402
from _theme_inventory_scope import declared_partials, partial_tracker_numbers  # noqa: E402 — the classifier's grammar
from _theme_void_bodies import gh_cli, void_trusted_bodies  # noqa: E402 — a partial's seal is void
from function_size_cap_config import (  # noqa: E402 — sys.path bootstrap must precede the import
    CONFIG_PATH,
    KnobError,
    followup_enabled_from_config_text,
)
from function_size_cap_git import GitError, read_revision_if_present  # noqa: E402 — same bootstrap
from own_pr_review_state import _FOLLOWUP_TITLE_RE as FOLLOWUP_TITLE_RE  # noqa: E402 — the one shared matcher

_FIX_TITLE = re.compile(r"^Fix #(\d+):", re.IGNORECASE)
_TITLE_NUMBER = re.compile(r"#(\d+)")

_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
    "{pullRequest(number:$number){title body closingIssuesReferences(first:50)"
    "{pageInfo{hasNextPage} nodes{number title body repository{nameWithOwner}}}}}}"
)
_KIND_QUERY = (  # a theme tracker is an ISSUE whose title or body marks it (``is_theme_tracker``)
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
    "{issueOrPullRequest(number:$number){__typename ... on Issue{title body}}}}"
)
_KINDS = ("Issue", "PullRequest")  # the only ``__typename`` values ``_KIND_QUERY`` may answer
#: A theme tracker's comments: sections, seal, done ticks. ``url`` ends with the comment id (``comment_body``).
_COMMENTS_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
    "{issue(number:$number){comments(first:100){totalCount nodes{url body createdAt author{login}}}}}}"
)


@dataclass(frozen=True)
class PullRequest:
    """What one GraphQL call returns: the PR text and the numbers of THIS repository's issues it closes."""
    title: str
    body: str
    closed: frozenset[int]
    theme_closed: frozenset[int] = frozenset()  # the closed theme trackers of THIS repository (``is_theme_tracker``)
    #: The closed legacy per-parent trackers, ``number -> (title, body)``: a fold ledger PR must fold each (#5474).
    per_parent_closed: Mapping[int, tuple[str, str]] = field(default_factory=dict)


#: ``(owner, name, number) -> PullRequest``; raises ``ApiError``.
PullRequestFetcher = Callable[[str, str, int], PullRequest]
#: ``(owner, name, issue number) -> the issue's comment bodies in posting order``; raises ``ApiError``.
CommentsFetcher = Callable[[str, str, int], list[str]]
#: ``(owner, name, number) -> whether that number is a theme tracker``, or its state and theme; raise ``ApiError``.
KindFetcher = Callable[[str, str, int], bool]
PlaceFetcher = Callable[[str, str, int], Place]


class ApiError(Exception):
    """The GitHub answer could not be obtained or read."""


def gh_pull_request(owner: str, name: str, number: int) -> PullRequest:
    """Ask GitHub, through ``gh api graphql``, for PR ``number``: its text and the issues it closes on merge."""
    return parse_pull_request(_graphql(_QUERY, owner, name, number), f"{owner}/{name}")


def gh_issue_comments(owner: str, name: str, number: int) -> list[str]:
    """Issue ``number``'s comment bodies in posting order, writer-checked on ``owner/name``; one page at most."""
    text, repo = _graphql(_COMMENTS_QUERY, owner, name, number), f"{owner}/{name}"
    return parse_issue_comments(text, number, repo_permission(repo), repo)


def gh_is_theme_tracker(owner: str, name: str, number: int) -> bool:
    """Whether ``number`` of ``owner/name`` is a theme tracker (an issue, by title or body marker)."""
    return parse_issue_kind(_graphql(_KIND_QUERY, owner, name, number), number)


def gh_place(owner: str, name: str, number: int) -> Place:
    """The state and theme of tracker ``number`` of ``owner/name``: a fold line's source or destination."""
    try:
        return parse_place(_graphql(PLACE_QUERY, owner, name, number), number)
    except ThemeSectionError as error:
        raise ApiError(str(error)) from error


def parse_issue_kind(text: str, number: int) -> bool:
    """One ``_KIND_QUERY`` answer; a PR is no tracker; neither, or a null/unknown ``__typename``, is an ``ApiError``."""
    try:
        node = json.loads(text)["data"]["repository"]["issueOrPullRequest"]
        kind = None if node is None else node["__typename"]
        if node is not None and kind not in _KINDS:
            raise ApiError(f"unreadable kind for #{number}: expected Issue or PullRequest, got {kind!r}")
        theme = kind == "Issue" and is_theme_tracker(_required_text(node, "title"), _required_text(node, "body"))
    except (ValueError, KeyError, TypeError) as error:
        raise ApiError(f"unreadable answer for #{number} ({error!r}): {text[:300]!r}") from error
    if kind is None:
        raise ApiError(f"#{number} is neither an issue nor a pull request of this repository: {text[:300]!r}")
    return theme


def parse_issue_comments(text: str, number: int, permission_for: PermissionFor, repo: str) -> list[str]:
    """One ``_COMMENTS_QUERY`` answer's bodies past void seals (``void_trusted_bodies``); a truncated stream, an
    unreadable sealer PR, or a section or seal by an author who cannot write to ``repo`` is an ``ApiError``."""
    try:
        comments = json.loads(text)["data"]["repository"]["issue"]["comments"]
        nodes, total = comments["nodes"], int(comments["totalCount"])
        bodies = void_trusted_bodies(nodes, permission_for, run_gh=gh_cli, repo=repo, tracker=number)
    except (ValueError, KeyError, TypeError) as error:
        raise ApiError(f"unreadable comments of issue #{number} ({error!r}): {text[:300]!r}") from error
    if total != len(bodies):
        raise ApiError(f"issue #{number} has {total} comments but one page holds {len(bodies)}; refusing to read a "
                       "truncated section list as the whole tracker")
    return bodies


def _graphql(query: str, owner: str, name: str, number: int) -> str:
    """One ``gh api graphql`` call, transport failures retried (hstack#6720); a refusal is an ``ApiError``."""
    command = ["gh", "api", "graphql", "-f", f"query={query}", "-F", f"owner={owner}", "-F", f"name={name}",
               "-F", f"number={number}"]
    try:  # the refusal's stderr ends with gh_backoff's verdict, naming the attempts
        done = gh_backoff.run_gh(command, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ApiError(f"could not run {command[:4]}: {error}") from error
    if done.returncode != 0:
        raise ApiError(f"`gh api graphql` exited {done.returncode}: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout


def _required_text(node: Mapping[str, object], key: str) -> str:
    """``node[key]``; a null is a ``TypeError`` (unreadable), never ``str(None)`` silently dropping a reference."""
    value = node[key]
    if not isinstance(value, str):
        raise TypeError(f"{key} is {value!r}, not a string")
    return value


def parse_pull_request(text: str, repo: str) -> PullRequest:
    """The PR text and the numbers of the issues of ``repo`` (owner/name, any case) the answer says it closes.

    ``closingIssuesReferences`` also lists issues of OTHER repositories (``Fixes other/repo#12``): only this
    repository's nodes are kept, and an answer that does not name each node's repository is an ``ApiError``.
    """
    try:
        pr = json.loads(text)["data"]["repository"]["pullRequest"]
        nodes = pr["closingIssuesReferences"]["nodes"]
        if pr["closingIssuesReferences"]["pageInfo"]["hasNextPage"] is not False:
            raise ApiError(f"the PR closes more than {len(nodes)} issues (one page); refusing to judge a partial list")
        ours = [n for n in nodes if _required_text(n["repository"], "nameWithOwner").lower() == repo.lower()]
        theme = {int(n["number"]) for n in ours
                 if is_theme_tracker(_required_text(n, "title"), _required_text(n, "body"))}
        legacy = {int(n["number"]): (n["title"], n["body"]) for n in ours if per_parent_number(n["title"]) is not None}
        body = "" if pr["body"] is None else _required_text(pr, "body")
        return PullRequest(_required_text(pr, "title"), body,
                           frozenset(int(n["number"]) for n in ours), frozenset(theme), legacy)
    except (ValueError, KeyError, TypeError) as error:
        raise ApiError(f"unreadable pull request answer ({error!r}): {text[:300]!r}") from error


_EMPTY_HINT = "  GitHub listed NO closing issue: if the body has a closing keyword, the token lacks `issues: read`.\n"


def _expectation(title: str, number: int) -> tuple[str, str]:
    """``(what the PR resolves, the line to add)`` for the refusal message."""
    if _FIX_TITLE.match(title):
        return f"tracker issue #{number}", f"Fixes #{number}"
    return f"the tracker of parent #{number}", "Fixes #<tracker issue number>"


def follow_up_number(title: str) -> int | None:
    """The number a deferral follow-up title names (a tracker or a parent); ``None`` for any other title."""
    title = title.strip()
    found = _TITLE_NUMBER.search(title) if FOLLOWUP_TITLE_RE.match(title) else None
    return int(found.group(1)) if found is not None else None


def refusal(title: str, body: str, fetch_closed: Callable[[], set[int]]) -> str | None:
    """The refusal text, or ``None``: no follow-up (``fetch_closed`` never called), a closed tracker or a partial."""
    title = title.strip()
    number = follow_up_number(title)
    if number is None:
        return None
    closed = fetch_closed()
    is_fix = _FIX_TITLE.match(title) is not None
    if (number in closed) if is_fix else bool(closed - {number}):
        return None
    prose = body_prose(body)  # an example or a quote declares nothing
    refs = {int(ref) for ref in REFS_RE.findall(prose)}
    if (number in refs if is_fix else bool(refs - {number})) and PARTIAL_LINE_RE.search(prose):
        return None
    what, line = _expectation(title, number)
    closes = ", ".join(f"#{n}" for n in sorted(closed)) or "nothing"
    return (
        f"title '{title}' is a deferral follow-up, but GitHub says this PR does not close {what} (closes: {closes}).\n"
        f"{_EMPTY_HINT if not closed else ''}"
        f"  Add the line '{line}' to the PR body, or, when only part of the tracker is fixed,\n"
        f"  'Refs #<tracker>' plus a line 'Partial: <what remains>' (an advisory line match). Merging as is leaves\n"
        f"  the deferred-medium tracker open although the fix has landed."
    )


def theme_referenced(title: str, pr: PullRequest, is_theme: Callable[[int], bool]) -> frozenset[int]:
    """The theme trackers the PR names WITHOUT closing them: a follow-up title's number, and the partials of its body
    (``partial_tracker_numbers``), else a follow-up's prose ``Refs #N``."""
    number = follow_up_number(title)
    named = set(partial_tracker_numbers(pr.body)) | (set() if number is None else {number})
    if number is not None and not has_sections_line(pr.body):
        named.update(int(ref) for ref in REFS_RE.findall(body_prose(pr.body)))
    return frozenset(n for n in sorted(named - pr.closed) if is_theme(n))


def _title_partial(title: str, pr: PullRequest, referenced: frozenset[int]) -> str | None:
    """A follow-up titled after a theme tracker it does not close must declare the partial."""
    number = follow_up_number(title)
    if number not in referenced or titled_partial_declared(number, pr.body) or number in declared_partials(pr.body):
        return None
    return (f"title '{title.strip()}' is a follow-up of theme tracker #{number}, but the PR neither closes it "
            f"(`Fixes #{number}`, once its `Sections:` are every open section) nor declares a partial "
            f"(`Refs #{number}` plus a line `Partial: <what remains>`)")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="A deferral follow-up PR must close its tracker or declare a partial.")
    parser.add_argument("--merge-commit", required=True, help="the PR merge commit; its first parent is the base")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="the repository (default: cwd)")
    parser.add_argument("--title-env", default="PR_TITLE", help="environment variable holding the PR title")
    parser.add_argument("--body-env", default="PR_BODY", help="environment variable holding the PR body")
    parser.add_argument("--pr-env", default="PR_NUMBER", help="environment variable holding the PR number")
    parser.add_argument("--repo-env", default="GITHUB_REPOSITORY", help="environment variable holding owner/name")
    return parser


def _knob_off(args: argparse.Namespace) -> bool:
    """Is ``quality.followup_closes_tracker`` false in the BASE (first parent of the merge commit) config?"""
    config = read_revision_if_present(args.repo_root.resolve(), base := f"{args.merge_commit}^1", CONFIG_PATH)
    return not followup_enabled_from_config_text(config, f"{CONFIG_PATH} at {base}")


def _theme_mode(args: argparse.Namespace) -> bool:
    """Is ``review.medium_trackers.mode`` ``theme`` in the BASE config? No config means ``per_parent``."""
    config = read_revision_if_present(args.repo_root.resolve(), base := f"{args.merge_commit}^1", CONFIG_PATH)
    if config is None:
        return False
    return read_policy(base, show_base=lambda _ref: config).mode == "theme"


def _event_problem(args: argparse.Namespace) -> str:
    """What is missing or malformed in the event environment; empty when it is usable."""
    missing = [n for n in (args.title_env, args.body_env, args.repo_env) if n not in os.environ]
    if missing:
        return "environment variables not set: " + ", ".join(f"${n}" for n in missing)
    if "/" not in os.environ[args.repo_env] or not os.environ[args.pr_env].isdigit():
        return f"${args.repo_env} must be owner/name and ${args.pr_env} numeric"
    return ""


class _Lazy:
    """One GraphQL call at most, made the first time the PR is needed (``get``, cached)."""
    def __init__(self, fetcher: PullRequestFetcher, owner: str, name: str, number: int) -> None:
        self.get: Callable[[], PullRequest] = cache(lambda: fetcher(owner, name, number))


def _early_exit(args: argparse.Namespace) -> int | None:
    """The exit code when there is nothing to judge (knob off, no PR) or the setup is broken; else ``None``."""
    try:
        if _knob_off(args):
            print("check_followup_closes_tracker: off (quality.followup_closes_tracker: false at the base).")
            return 0
    except (GitError, KnobError) as error:
        print(f"check_followup_closes_tracker: {error}", file=sys.stderr)
        return 2
    if not os.environ.get(args.pr_env):
        print(f"check_followup_closes_tracker: no pull request (${args.pr_env} is empty): nothing to check.")
        return 0
    problem = _event_problem(args)
    if problem:
        print(f"check_followup_closes_tracker: {problem}", file=sys.stderr)
    return 2 if problem else None


def _event_text(args: argparse.Namespace, pr: _Lazy) -> tuple[str, str]:
    """The PR title and body: the event's, or, on a dispatched run that carries none, the GraphQL answer's."""
    title, body = os.environ[args.title_env], os.environ[args.body_env]
    return (title, body) if title else (pr.get().title, pr.get().body)


def _judge(
    args: argparse.Namespace, pr: _Lazy, fetch_comments: Callable[[int], list[str]], is_theme: Callable[[int], bool],
    place_for: Callable[[int], Place],
) -> str | None:
    """The per-parent refusal (event text); theme mode judges ONE snapshot by the theme rules (hstack#5521, #5664)."""
    if not _theme_mode(args):
        title, body = _event_text(args, pr)
        return refusal(title, body, lambda: set(pr.get().closed))
    current = pr.get()
    message = refusal(current.title, current.body, lambda: set(current.closed))
    referenced = theme_referenced(current.title, current, is_theme)
    waive = set() if _FIX_TITLE.match(current.title.strip()) else referenced & {*partial_tracker_numbers(current.body)}
    if message and not waive and follow_up_number(current.title) not in current.theme_closed | referenced:
        return message
    problems = (_title_partial(current.title, current, referenced),
                follow_up_refusal(current.body, closed=current.theme_closed, referenced=referenced,
                                  comments_for=fetch_comments, per_parent=current.per_parent_closed),
                *destination_problems(current.body, current.theme_closed | frozenset(current.per_parent_closed),
                                      place_for))
    return "\n  ".join(p for p in problems if p) or None


def main(
    argv: list[str] | None = None, fetcher: PullRequestFetcher = gh_pull_request,
    comments_fetcher: CommentsFetcher = gh_issue_comments, kind_fetcher: KindFetcher = gh_is_theme_tracker,
    place_fetcher: PlaceFetcher = gh_place,
) -> int:
    args = _parser().parse_args(argv)
    early = _early_exit(args)
    if early is not None:
        return early
    owner, name = os.environ[args.repo_env].split("/", 1)
    pr = _Lazy(fetcher, owner, name, int(os.environ[args.pr_env]))
    try:
        message = _judge(args, pr, lambda tracker: comments_fetcher(owner, name, tracker),
                         lambda number: kind_fetcher(owner, name, number),
                         lambda number: place_fetcher(owner, name, number))
    except (GitError, ThemeMapError) as error:
        print(f"check_followup_closes_tracker: cannot read review.medium_trackers at the base: {error}",
              file=sys.stderr)
        return 2
    except ApiError as error:
        print(f"check_followup_closes_tracker: cannot tell what the PR closes, so it is NOT passed: {error}",
              file=sys.stderr)
        return 2
    if message is None:
        print("check_followup_closes_tracker: ok.")
        return 0
    print(f"check_followup_closes_tracker: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
