"""Whether the change shows that an earlier finding is repaired (docs/session-review.md).

A reviewer calls an earlier finding ``resolved`` and names the place. Here the place is looked up in the change itself:
a finding whose place the change does not show stays open, whatever its grade. Python 3.8 and the standard library only.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence

from session_review_answer import RESOLVED, grade_of
from session_review_brief import Earlier, body_sha256, sha256_text
from session_review_git import Change

#: The places that are no line: the finding's own file is gone, or is again as the merge base has it; the pull
#: request's own text.
DELETED, RESTORED, BODY = "Deleted:", "restored:", "PR body"
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
_PLACE = re.compile(r"`?(?P<path>[^\s:,`]+):L?(?P<first>\d+)(?:-L?(?P<last>\d+))?`?")
#: A finding that OPENS with what the pull request's text claims, as ``description_claim_re`` of agent-review.sh reads
#: it. "The description" alone may be a field of the program: it counts only in a finding that also names the change.
_CLAIMS = (r"\s+(?:(?:still|incorrectly|wrongly|currently|now|also|no longer)\s+)*(?:claims?|states?|says?|describes?|"
           r"misstates?|omits?|promises?|asserts?|lists?|mentions?|names?|cites?)\b")
_ON_THE_TEXT = re.compile(
    r"\A[\s`*_]*(?:(?:(?:the|this)\s+)?(?:PR|pull request)(?:['\u2019]s)?\s+(?:description|body)" + _CLAIMS
    + r"|the\s+description" + _CLAIMS + r"(?=.*\b(?:diff|PR|pull request)\b))", re.IGNORECASE | re.DOTALL)


def _shown(change: Change) -> list[range]:
    """The lines of the head that the diff of one file shows."""
    return [range(int(hunk[1]), int(hunk[1]) + int(hunk[2] or 1)) for hunk in _HUNK.finditer(change.diff)]


def _text_problem(finding: Earlier, lent: bool, body: str) -> str:
    """Why the pull request's own text does not prove the repair of *finding*; empty when it does."""
    if lent:
        return "only its own session may close a finding on the text"
    if not finding.path:
        return ""
    if not _ON_THE_TEXT.match(finding.text):
        return f"the finding is about {finding.path}, not about what the text claims"
    # The server records the sha256 of the text as it is, a session that of the normalised one.
    known = re.fullmatch(r"[0-9a-f]{64}", finding.judged_text)
    changed = known and finding.judged_text not in (sha256_text(body), body_sha256(body))
    return "" if changed else "the text is not known to have changed since that review"


def problem(finding: Earlier, citation: str, changes: Sequence[Change], lent: bool, body: str = "") -> str:
    """Why the change does not show that *finding* is repaired at the cited place; empty when it does."""
    if citation == BODY:
        return _text_problem(finding, lent, body)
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
             lent: bool = False, body: str = "") -> dict[str, str]:
    """The earlier findings that an answer calls repaired and the change does not show so, each with the reason.

    *body* is the pull request's text as it is now.
    """
    graded = ((item, *grade_of(answer, item)) for item in earlier)
    told = {item.id: problem(item, cited, changes, lent, body)
            for item, state, cited in graded if state == RESOLVED}
    return {name: why for name, why in told.items() if why}
