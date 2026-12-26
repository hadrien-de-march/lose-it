"""The branches that say somebody works on a tracker or a parent now, before a pull request can say it.

A repository keeps thousands of merged branches, so they are never listed with their commits: ``git ls-remote`` gives
every pushed name in one call, and GitHub is asked only about the names that hold a number the drain looks for. The
branches in this host's worktrees are read from git, pushed or not.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from deferral_tracker_match import references
from issue_flow import gh_read
from issue_flow.gh_read import GraphQL, JsonObject, as_list, as_object
from issue_flow.model import IssueReadError

from .model import DrainError

#: UNVALIDATED: both git reads take seconds; this bounds one that hangs on a loaded host.
GIT_TIMEOUT_S: Final = 120
#: Branches asked about in one query, two lookups each.
BRANCHES_PER_QUERY: Final = 40
_HEADS: Final = "refs/heads/"
_PUSHED: Final = "refs/remotes/origin/"
#: A commit or batch id in a name: its digits are no issue number.
_ID: Final = re.compile(r"(?<![0-9A-Za-z])(?=[0-9]*[a-f])[0-9a-f]{8,40}(?![0-9A-Za-z])")
#: The title GitHub gives a squash merge: such a commit is main's own, not work in progress on what it names.
_MERGED: Final = re.compile(r"\(#\d+\)\s*$")


@dataclass(frozen=True)
class Branch:
    name: str
    #: ``pushed`` or the path of the worktree that holds it.
    where: str
    committed: datetime
    #: The title of its last commit; empty for a pushed branch, whose name alone is read.
    title: str = ""


def numbers_in(name: str) -> frozenset[int]:
    """The whole numbers a branch name holds: ``fix/7351-voice`` holds 7351, ``fix/17351`` does not."""
    return frozenset(int(digits) for digits in re.findall(r"\d+", _ID.sub("", name)))


def names_any(branch: Branch, numbers: Collection[int], repo: str) -> bool:
    """Whether the branch's name, or the title of its last commit, names one of *numbers*."""
    return not numbers_in(branch.name).isdisjoint(numbers) or (
        _MERGED.search(branch.title) is None and any(references(branch.title, number, repo) for number in numbers))


def _git(root: Path, args: Sequence[str], what: str) -> str:
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False,
                              timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DrainError(f"{what} of {root} cannot be listed: {exc}") from exc
    if done.returncode != 0:
        raise DrainError(f"{what} of {root} cannot be listed: git exited {done.returncode}: "
                         f"{done.stderr.strip()[-300:]}")
    return done.stdout


def pushed_names(root: Path) -> list[str]:
    """Every branch name on the remote ``origin`` of *root*."""
    rows = _git(root, ["ls-remote", "--heads", "origin"], "the pushed branches").splitlines()
    return [ref.removeprefix(_HEADS) for _sha, _tab, ref in (row.partition("\t") for row in rows) if ref]


def worktree_branches(root: Path) -> list[Branch]:
    """The branches checked out in this host's worktrees of *root*'s repository, pushed or not."""
    fields = "%(refname:short)%09%(committerdate:unix)%09%(worktreepath)%09%(contents:subject)"
    listed = _git(root, ["for-each-ref", f"--format={fields}", _HEADS.rstrip("/")], "the worktrees")
    rows = [line.split("\t", 3) for line in listed.splitlines()]
    return [Branch(name, where, datetime.fromtimestamp(int(at), UTC), title)
            for name, at, where, title in rows if where]


def known_here(root: Path) -> list[Branch]:
    """Every branch this checkout holds, its own and the pushed ones of its last fetch, without asking the remote."""
    fields = "%(refname)%09%(committerdate:unix)%09%(contents:subject)"
    listed = _git(root, ["for-each-ref", f"--format={fields}", _HEADS, _PUSHED], "the known branches")
    rows = [line.split("\t", 2) for line in listed.splitlines()]
    return [Branch(ref.removeprefix(_HEADS).removeprefix(_PUSHED), "known here", datetime.fromtimestamp(int(at), UTC),
                   title) for ref, at, title in rows]


def _asked(names: Sequence[str]) -> str:
    fields = " ".join(
        f"b{n}:ref(qualifiedName:{json.dumps(_HEADS + name)}){{target{{... on Commit{{committedDate}}}}}} "
        f"p{n}:pullRequests(headRefName:{json.dumps(name)},first:1){{nodes{{number}}}}" for n, name in enumerate(names))
    return ("query($owner:String!,$name:String!){rateLimit{cost} repository(owner:$owner,name:$name){"
            f"{fields}}}}}")


def _without_pull(answer: JsonObject, names: Sequence[str]) -> dict[str, datetime | None]:
    """Of *names*, those no pull request was ever opened from, each with its last pushed commit's date."""
    found: dict[str, datetime | None] = {}
    for n, name in enumerate(names):
        if as_list(answer.get(f"p{n}"), f"branch {name} pull requests"):
            continue
        ref = answer.get(f"b{n}")
        target = ref.get("target") if isinstance(ref, dict) else None
        at = target.get("committedDate") if isinstance(target, dict) else None
        found[name] = gh_read.as_instant(at, f"branch {name} committedDate") if at else None
    return found


def live(repo: str, graphql: GraphQL, pushed: Sequence[str], local: Sequence[Branch], numbers: Collection[int],
         now: datetime, idle: timedelta) -> list[Branch]:
    """The branches somebody works on now for one of *numbers*: committed to within *idle*, and never the head of a
    pull request. An open pull request speaks for its branch; a merged or closed one ended it, also when the branch
    was deleted and only a worktree still holds it."""
    here = [branch for branch in local if now - branch.committed <= idle and names_any(branch, numbers, repo)]
    names = list(dict.fromkeys([*(name for name in pushed if not numbers_in(name).isdisjoint(numbers)),
                                *(branch.name for branch in here)]))
    free: dict[str, datetime | None] = {}
    try:
        for start in range(0, len(names), BRANCHES_PER_QUERY):
            asked = names[start:start + BRANCHES_PER_QUERY]
            answer = as_object(graphql(_asked(asked), gh_read.repo_vars(repo)).get("repository"), "branches")
            free |= _without_pull(answer, asked)
    except IssueReadError as exc:
        raise DrainError(f"{repo}: its branches cannot be read, so who builds what is unknown: {exc}") from exc
    found = [Branch(name, "pushed", at) for name, at in free.items() if at is not None and now - at <= idle]
    return [*found, *(branch for branch in here if branch.name in free)]
