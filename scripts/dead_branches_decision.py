"""The recorded yes that ``dead_branches.py --apply`` needs: one comment whose first line is the exact line below.

It proves that the decision is RECORDED where decisions are recorded, not who typed it: an agent session may write to
GitHub with its owner's token. A comment by an account without write access to the repository allows nothing.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from check_platform.context import Context
from check_platform.rows import GitHubNotFound, MeasureError

#: The one line that is a yes, as a person writes it and as it is matched: whole, and nothing near it.
YES_LINE: Final = "DECIDED: delete the dead branches, at most <N>"
YES: Final = re.compile(re.escape(YES_LINE).replace("<N>", "([1-9][0-9]*)"))
ADDRESS: Final = re.compile(r"https://github\.com/(?P<repo>[^/\s]+/[^/\s]+)/(?:issues|pull)/(?P<number>[1-9][0-9]*)"
                            r"#issuecomment-(?P<comment>[1-9][0-9]*)")
#: What GitHub calls the author of a comment who belongs to the repository.
WRITERS: Final = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


class NoDecisionError(RuntimeError):
    """The address does not lead to a recorded yes; the message says what it leads to and gives the exact line."""

    def __init__(self, why: str) -> None:
        super().__init__(f"{why}. Nothing was changed: the whole first line of the comment must be `{YES_LINE}`")


@dataclass(frozen=True)
class Decision:
    """The recorded yes: where it is, the greatest number of deletes it covers, and where its tags are."""

    address: str
    at_most: int
    tags: str


def _comment(ctx: Context, address: str) -> tuple[str, Mapping[str, object]]:
    """The comment an address names, with its short name. It must be one of this repository's, on that very thread."""
    found = ADDRESS.fullmatch(address)
    if found is None or found["repo"].lower() != ctx.repo.lower():
        raise NoDecisionError(f"{address!r} is not the address of a comment in {ctx.repo} "
                              f"(https://github.com/{ctx.repo}/issues/<number>#issuecomment-<id>)")
    short = f"#{found['number']} c{found['comment']}"
    try:
        comment = ctx.gh.json_uncached(f"repos/{ctx.repo}/issues/comments/{found['comment']}")
    except GitHubNotFound as exc:
        raise NoDecisionError(f"{short} does not exist, or it is a comment on a line of code") from exc
    if not isinstance(comment, dict):
        raise MeasureError(f"read comment {short}", f"the answer is a JSON {type(comment).__name__}, not an object")
    if not str(comment.get("issue_url")).endswith(f"/issues/{found['number']}"):
        raise NoDecisionError(f"comment {found['comment']} is on {comment.get('issue_url')}, not on #{found['number']}")
    return short, comment


def require_decision(ctx: Context, address: str) -> Decision:
    """The recorded yes at ``address``: by a member of this repository, never edited, its first line ``YES_LINE``."""
    short, comment = _comment(ctx, address)
    if comment.get("author_association") not in WRITERS:
        raise NoDecisionError(f"{short} was written by an account outside {ctx.repo} "
                              f"(author_association {comment.get('author_association')!r})")
    first = str(comment.get("body")).split("\n", 1)[0].removesuffix("\r")
    yes = YES.fullmatch(first)
    if yes is None:
        raise NoDecisionError(f"the first line of {short} is {first[:120]!r}")
    written, changed = comment.get("created_at"), comment.get("updated_at")
    if not written or written != changed:
        raise NoDecisionError(f"{short} was written {written} and changed {changed}; an edited comment allows nothing, "
                              "so a new one is needed")
    return Decision(short, int(yes[1]), f"refs/tags/dead-branches/{short.rpartition(' ')[2]}/")
