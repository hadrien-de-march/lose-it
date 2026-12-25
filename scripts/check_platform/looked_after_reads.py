"""The GitHub reads of the ``looked_after`` section: three counted calls per repository, never more than four.

* one GraphQL query (:func:`snapshot`): the default branch, the open issue count, the open pull requests with their
  mergeability and the check rollup of their exact head, with whether its check listing was cut;
* one REST page of the default branch's finished workflow runs (:func:`finished_runs`);
* one REST contents read of its ``.hstack.yaml`` pin (``consumers.github_pin``), sent by the section itself.

A repository of another owner is read as that owner's account (``owner_reader``). Once the gh quota floor refuses a
REST read, no later REST read of that owner is sent by this section (:class:`RestDoor`): each would be refused too.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Final, TypeVar
from urllib.parse import quote

from check_platform.api_budget import admit
from check_platform.context import TTL_LIVE_SECONDS, Context, GhRunner, as_list
from check_platform.gh_throttle import budget_of, retry_throttled
from check_platform.owner_reader import owner_json, owner_runner
from check_platform.reviews_listing import as_object
from check_platform.rows import MeasureError, raise_for_gh_failure

RUNS_READ: Final = 100
#: The query's own ``first:``; a repository with more open pull requests says how many were not read.
PRS_READ: Final = 50
RUNS_JQ: Final = "[.workflow_runs[] | {path, event, conclusion, created_at, html_url}]"
#: The board keeps the last 300 characters of a refusal: they hold the reset time, and only sometimes the marker.
_FLOOR = re.compile(r"QUOTA FLOOR|The bucket resets at ")
SNAPSHOT: Final = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    issues(states: OPEN) { totalCount }
    pullRequests(states: OPEN, first: 50, orderBy: {field: CREATED_AT, direction: ASC}) {
      totalCount
      nodes { number createdAt mergeable commits(last: 1) { nodes { commit { statusCheckRollup {
        state contexts(first: 100) { pageInfo { hasNextPage } nodes {
          ... on CheckRun { completedAt } ... on StatusContext { createdAt } } } } } } } }
    }
  }
}
"""
T = TypeVar("T")


@dataclass
class RestDoor:
    """The owners whose REST reads the quota floor refused in this section run, each with its refusal."""

    refused: dict[str, str] = field(default_factory=dict)

    def read(self, repo: str, send: Callable[[], T]) -> T:
        """``send()``, unless the floor already refused this owner's account."""
        owner = repo.split("/", 1)[0]
        if owner in self.refused:
            raise MeasureError(f"gh api repos/{repo}", "not sent: the gh quota floor refused an earlier REST read of "
                                                       f"this section. {self.refused[owner]}")
        try:
            return send()
        except MeasureError as exc:
            if _FLOOR.search(exc.detail):
                self.refused[owner] = exc.detail
            raise


@dataclass(frozen=True)
class Snapshot:
    """What the one GraphQL query answered about a repository."""

    branch: str
    issues: int
    prs_total: int
    prs: tuple[Mapping[str, object], ...]


def runner_for(ctx: Context, repo: str) -> GhRunner | None:
    """The other owner's reader, or ``None`` for the board's own."""
    return owner_runner(ctx.repo.split("/", 1)[0], repo)


def _graphql(ctx: Context, repo: str) -> object:
    """The snapshot query through the board's reader, or as the other owner's account, cached and counted alike."""
    owner, name = repo.split("/", 1)
    runner = runner_for(ctx, repo)
    if runner is None:
        return ctx.gh.graphql(SNAPSHOT, {"owner": owner, "name": name})
    owned, argv = runner, ["api", "graphql", "-f", f"query={SNAPSHOT}", "-f", f"name={name}", "-f", f"owner={owner}"]
    what = f"gh api graphql ({repo})"

    def produce() -> object:
        admit(ctx.gh, argv)
        ctx.gh.calls += 1
        proc = retry_throttled(budget_of(ctx.gh), lambda: owned(argv), what)
        if proc.returncode != 0:
            raise_for_gh_failure(what, (proc.stderr or proc.stdout).strip()[-300:])
        return json.loads(proc.stdout)

    return ctx.gh.remember(f"looked-after-snapshot:{repo}|as-owner", TTL_LIVE_SECONDS, produce)


def _count(holder: Mapping[str, object], what: str) -> int:
    total = holder.get("totalCount")
    if isinstance(total, bool) or not isinstance(total, int):
        raise MeasureError("gh api graphql", f"the {what} carry no totalCount: {holder!r}"[:300])
    return total


def snapshot(ctx: Context, repo: str) -> Snapshot:
    """The repository's default branch, open issue count and oldest :data:`PRS_READ` open pull requests."""
    data = as_object(as_object(_graphql(ctx, repo), "answer").get("data"), "data")
    found = as_object(data.get("repository"), f"repository {repo}")
    branch = as_object(found.get("defaultBranchRef"), f"default branch of {repo}").get("name")
    if not isinstance(branch, str) or not branch:
        raise MeasureError(f"gh api graphql ({repo})", f"the default branch has no name: {branch!r}")
    prs = as_object(found.get("pullRequests"), "open pull requests")
    return Snapshot(branch, _count(as_object(found.get("issues"), "open issues"), "open issues"),
                    _count(prs, "open pull requests"),
                    tuple(as_list(prs.get("nodes"), f"open pull requests of {repo}")))


def finished_runs(ctx: Context, door: RestDoor, repo: str, branch: str) -> list[dict[str, object]]:
    """The newest :data:`RUNS_READ` finished runs on ``branch``, newest first. Pull request runs are left out: a
    fork's branch may carry the default branch's name."""
    path = f"repos/{repo}/actions/runs?branch={quote(branch, safe='')}&status=completed&per_page={RUNS_READ}"
    answer = door.read(repo, lambda: owner_json(ctx, path, jq=RUNS_JQ, ttl=TTL_LIVE_SECONDS,
                                                runner=runner_for(ctx, repo)))
    return [run for run in as_list(answer, f"finished runs of {repo}")
            if not str(run.get("event")).startswith("pull_request")]
