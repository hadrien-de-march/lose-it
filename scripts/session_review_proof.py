"""Whether the change shows that an earlier finding is repaired (docs/session-review.md).

A reviewer calls an earlier finding ``resolved`` and names the place. Here the place is looked up in the change itself:
a finding whose place the change does not show stays open, whatever its grade. Python 3.8 and the standard library only.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence

from session_review_answer import RESOLVED, grade_of
from session_review_brief import Earlier
from session_review_git import Change

#: The places that are no line: the finding's own file is gone, or is again as the merge base has it; the pull
#: request's own text.
DELETED, RESTORED, BODY = "Deleted:", "restored:", "PR body"
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
_PLACE = re.compile(r"`?(?P<path>[^\s:,`]+):L?(?P<first>\d+)(?:-L?(?P<last>\d+))?`?")


def _shown(change: Change) -> list[range]:
    """The lines of the head that the diff of one file shows."""
    return [range(int(hunk[1]), int(hunk[1]) + int(hunk[2] or 1)) for hunk in _HUNK.finditer(change.diff)]


def problem(finding: Earlier, citation: str, changes: Sequence[Change], lent: bool) -> str:
    """Why the change does not show that *finding* is repaired at the cited place; empty when it does."""
    if citation == BODY:  # a server reviewer named no file: a lender closes nothing there
        return "" if not finding.path and not lent else "only its own session may close a finding on the text"
    by_path = {change.path: change for change in changes}
    for word in (DELETED, RESTORED):
        if citation.startswith(word):
            path = citation[len(word):].strip()
            gone = path not in by_path or (word == DELETED and by_path[path].status == "D")
            return "" if path == finding.path and gone else f"{citation} is not what the change shows"
    places = [_PLACE.fullmatch(part.strip()) for part in citation.split(",")]
    for place in places:
        if place is None:
            return f"{citation} is not a list of path:line"
        first, last = int(place["first"]), int(place["last"] or place["first"])
        shown = _shown(by_path[place["path"]]) if place["path"] in by_path else []
        if last < first or not any(first in lines and last in lines for lines in shown):
            return f"the change does not show {place[0]}"
    return ""


def unproven(answer: Mapping[str, object], earlier: Iterable[Earlier], changes: Sequence[Change],
             lent: bool = False) -> dict[str, str]:
    """The earlier findings that an answer calls repaired and the change does not show so, each with the reason."""
    graded = ((item, *grade_of(answer, item)) for item in earlier)
    told = {item.id: problem(item, cited, changes, lent) for item, state, cited in graded if state == RESOLVED}
    return {name: why for name, why in told.items() if why}
