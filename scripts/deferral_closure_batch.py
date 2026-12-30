"""The first timeline page of many deferral trackers in one question.

The daily audit judges every tracker the repository ever had. Asked one by one, that is one GitHub call and about one
second each, on a machine that other jobs wait for. Here ``BATCH`` trackers share a call. Only the asking changes: each
tracker's part of the answer is handed on in the shape of an answer to a question about it alone, so
``deferral_closure_fetch`` checks and reads it with the same code, and follows a longer timeline by its cursor.

A batch that GitHub does not answer is named on stderr, and its trackers are asked one by one, where a tracker that
cannot be read fails the audit under its own number.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence

from deferral_audit_fields import AuditError
from deferral_closure_fetch import _TRACKER_FRAGMENT, _gh
from deferral_tracker_probe import ASSOCIATED_PR_PAGE_SIZE, CLOSER_COMMIT_PAGE_SIZE

#: Trackers per question.
BATCH = 25
#: With fewer trackers than this, asking one by one takes seconds.
WORTH_A_BATCH = 10
#: Close and reopen events per tracker in a batch. GitHub counts what a question COULD return against its limits, and
#: nearly every tracker was closed once; one with more events is read on by its cursor.
EVENTS = 10


def _question(repo: str, numbers: Sequence[int]) -> list[str]:
    owner, _, name = repo.partition("/")
    asked = "\n".join(f"    t{number}: issue(number: {number}) {{ ...Tracker }}" for number in numbers)
    query = (
        "query($owner:String!, $name:String!, $size:Int!, $assoc:Int!, $commits:Int!, $cursor:String) {\n"
        f"  repository(owner:$owner, name:$name) {{\n    defaultBranchRef {{ name }}\n{asked}\n  }}\n}}\n"
        + _TRACKER_FRAGMENT
    )
    return ["api", "graphql", "-f", f"query={query}", "-F", f"owner={owner}", "-F", f"name={name}",
            "-F", f"size={EVENTS}", "-F", f"assoc={ASSOCIATED_PR_PAGE_SIZE}",
            "-F", f"commits={CLOSER_COMMIT_PAGE_SIZE}"]


def _split(raw: str, numbers: Sequence[int]) -> dict[int, str]:
    """Each tracker's part of the answer, worded as the answer about it alone."""
    try:
        repository = json.loads(raw)["data"]["repository"]
        branch = repository["defaultBranchRef"]
        alone = {number: {"defaultBranchRef": branch, "issue": repository[f"t{number}"]} for number in numbers}
    except (ValueError, KeyError, TypeError) as exc:
        raise AuditError(f"the answer has not the shape that was asked for: {exc!r}") from exc
    return {number: json.dumps({"data": {"repository": part}}) for number, part in alone.items()}


def first_pages(repo: str, numbers: Sequence[int]) -> dict[int, str]:
    """GitHub's answer on the first timeline page, by tracker; a tracker that is missing here is asked alone."""
    pages: dict[int, str] = {}
    if len(numbers) < WORTH_A_BATCH:
        return pages
    for start in range(0, len(numbers), BATCH):
        batch = numbers[start:start + BATCH]
        try:
            pages.update(_split(_gh(_question(repo, batch)), batch))
        except AuditError as exc:
            print(f"deferral-tracker audit: trackers #{batch[0]} to #{batch[-1]} are asked one by one, because their "
                  f"batch was not answered: {str(exc)[-300:]}", file=sys.stderr)
    return pages
