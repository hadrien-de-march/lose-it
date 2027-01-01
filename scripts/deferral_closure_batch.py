"""What the daily audit asks GitHub about many deferral trackers, in few questions.

The daily audit judges every tracker the repository ever had. Asked one by one, that is one GitHub call and about one
second each, on a machine that other jobs wait for. Here ``BATCH`` trackers share a call, and so do ``BATCH`` of the
pull requests whose merge commit closed a tracker. The first question also lists the folder of the disposition records,
so a tracker without a record is not asked about again. Only the asking changes: each tracker's part of the answer is
handed on in the shape of an answer to a question about it alone, so ``deferral_closure_fetch`` and
``deferral_commit_closure`` check and read it with the same code, and a longer timeline is followed by its cursor.

A batch that GitHub does not answer is named on stderr, and what it asked for is asked one by one, where a tracker that
cannot be read fails the audit under its own number.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Sequence

from deferral_audit_fields import AuditError
from deferral_closure_fetch import _TRACKER_FRAGMENT, _gh
from deferral_commit_closure import GIVEN_PULLS, PULL_FRAGMENT
from deferral_tracker_probe import ASSOCIATED_PR_PAGE_SIZE, CLOSER_COMMIT_PAGE_SIZE
from disposition_evidence import RECORDS_FIELD, DispositionError, _object, _rows, has_record

#: Trackers, or pull requests, per question.
BATCH = 25
#: With fewer trackers than this, asking one by one takes seconds.
WORTH_A_BATCH = 10
#: Close and reopen events per tracker in a batch. GitHub counts what a question COULD return against its limits, and
#: nearly every tracker was closed once; one with more events is read on by its cursor.
EVENTS = 10
#: In a tracker's part of a batch: whether the default branch holds a disposition record named after it.
_RECORDED = "recorded"

Node = dict[str, object]


def _question(repo: str, fields: Sequence[str], declared: str, fragment: str, **values: int) -> list[str]:
    owner, _, name = repo.partition("/")
    asked = "\n".join(f"    {field}" for field in fields)
    query = (f"query($owner:String!, $name:String!, {declared}) {{\n"
             f"  repository(owner:$owner, name:$name) {{\n{asked}\n  }}\n}}\n{fragment}")
    return ["api", "graphql", "-f", f"query={query}", "-F", f"owner={owner}", "-F", f"name={name}",
            *(part for key, value in values.items() for part in ("-F", f"{key}={value}"))]


def _answered(raw: str) -> Node:
    try:
        return _object(json.loads(raw)["data"]["repository"])
    except (ValueError, KeyError, TypeError, DispositionError) as exc:
        raise AuditError(f"the answer has not the shape that was asked for: {exc!r}") from exc


def _trackers(repo: str, numbers: Sequence[int]) -> dict[int, Node]:
    """Each tracker's part of one answer, worded as the answer about it alone."""
    asked = [f"t{n}: issue(number: {n}) {{ ...Tracker }}" for n in numbers]
    answer = _answered(_gh(_question(
        repo, ["defaultBranchRef { name }", RECORDS_FIELD, *asked],
        "$size:Int!, $assoc:Int!, $commits:Int!, $cursor:String", _TRACKER_FRAGMENT,
        size=EVENTS, assoc=ASSOCIATED_PR_PAGE_SIZE, commits=CLOSER_COMMIT_PAGE_SIZE)))
    try:
        return {n: {"defaultBranchRef": answer["defaultBranchRef"], "issue": answer[f"t{n}"],
                    _RECORDED: has_record(answer, n)} for n in numbers}
    except (KeyError, DispositionError) as exc:
        raise AuditError(f"the answer has not the shape that was asked for: {exc!r}") from exc


def _pulls(repo: str, numbers: Sequence[int]) -> dict[int, Node]:
    """Each pull request of one answer; one that is missing there is named on stderr, and asked alone later."""
    asked = [f"p{n}: pullRequest(number: {n}) {{ ...PullAsCloser }}" for n in numbers]
    answer = _answered(_gh(_question(repo, asked, "$commits:Int!", PULL_FRAGMENT, commits=CLOSER_COMMIT_PAGE_SIZE)))
    nodes = {n: answer.get(f"p{n}") for n in numbers}
    found = {n: node for n, node in nodes.items() if isinstance(node, dict)}
    if left_out := [f"#{n}" for n in numbers if n not in found]:
        print(f"deferral-tracker audit: {repo}: the answer for {len(numbers)} pull requests left out "
              f"{', '.join(left_out)}; what is left out is asked one by one", file=sys.stderr)
    return found


def _in_batches(what: str, numbers: Sequence[int], ask: Callable[[Sequence[int]], dict[int, Node]]) -> dict[int, Node]:
    found: dict[int, Node] = {}
    for start in range(0, len(numbers), BATCH):
        batch = numbers[start:start + BATCH]
        try:
            found.update(ask(batch))
        except AuditError as exc:
            print(f"deferral-tracker audit: {what} #{batch[0]} to #{batch[-1]} are asked one by one, because their "
                  f"batch was not answered: {str(exc)[-300:]}", file=sys.stderr)
    return found


def _merge_commits(part: Node) -> list[tuple[int, Node]]:
    """Each commit that closed this tracker and is a pull request's merge commit: that pull request, and the commit."""
    found: list[tuple[int, Node]] = []
    try:
        for event in _rows(_object(_object(part["issue"])["timelineItems"])["nodes"]):
            closer = event.get("closer")
            if not isinstance(closer, dict) or closer.get("__typename") != "Commit":
                continue
            for pull in _rows(_object(closer["associatedPullRequests"])["nodes"]):
                number = pull["number"]
                if isinstance(number, int) and pull["mergeCommit"] == {"oid": closer["oid"]}:
                    found.append((number, closer))
    except (KeyError, DispositionError):  # why: the judge refuses this shape under the tracker's own number
        return found
    return found


def first_pages(repo: str, numbers: Sequence[int]) -> dict[int, str]:
    """GitHub's answer on the first timeline page, by tracker; a tracker that is missing here is asked alone."""
    if len(numbers) < WORTH_A_BATCH:
        return {}
    parts = _in_batches("trackers", numbers, lambda batch: _trackers(repo, batch))
    closers = [found for part in parts.values() for found in _merge_commits(part)]
    pulls = _in_batches("pull requests", sorted({pull for pull, _ in closers}), lambda batch: _pulls(repo, batch))
    for pull, closer in closers:
        _object(closer.setdefault(GIVEN_PULLS, {}))[str(pull)] = pulls.get(pull)
    return {number: json.dumps({"data": {"repository": part}}) for number, part in parts.items()}


def may_have_record(first_page: str | None) -> bool:
    """Whether the default branch may hold a disposition record of this tracker: no only when its batch saw none."""
    return first_page is None or _answered(first_page).get(_RECORDED) is not False
