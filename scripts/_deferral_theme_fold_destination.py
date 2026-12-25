"""Whether the trackers a fold ledger PR moves sections into still take them when the source closes.

A ledger PR closes theme tracker #S because each open section of it was reposted on tracker #D. The close check proves
the repost from #D's COMMENTS (``_deferral_theme_fold_lines.fold_problems``: same parent, Source SHA and findings, no
seal), and comments say neither whether #D is still open nor which theme it is of. A destination closed by hand
carries no seal, so its sections verified while nobody would work them again; one of another theme verified although
the theme's follow-ups never read it. :func:`destination_problems` asks GitHub for both, once per tracker, and only for
a PR that carries a fold line.

Stdlib only: the CI check (``check_followup_closes_tracker``) loads it from ``scripts/``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import NamedTuple

from _deferral_theme_close import body_prose
from _deferral_theme_fold_lines import fold_lines
from _deferral_theme_sections import ThemeSectionError, tracker_theme

#: One tracker's state, title and body; a pull request answers none of them, so it is refused.
PLACE_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
    "{issueOrPullRequest(number:$number){__typename ... on Issue{state title body}}}}"
)


class Place(NamedTuple):
    """A tracker's issue: whether it is open, and its theme (``None``: not a theme tracker)."""

    is_open: bool
    theme: str | None


def parse_place(text: str, number: int) -> Place:
    """One :data:`PLACE_QUERY` answer; anything but an issue with a known state, a title and a body refuses."""
    try:
        node = json.loads(text)["data"]["repository"]["issueOrPullRequest"]
        kind, state, title, body = (node.get(key) for key in ("__typename", "state", "title", "body"))
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ThemeSectionError(f"unreadable answer for tracker #{number} ({error!r}): {text[:300]!r}") from error
    if kind != "Issue" or state not in ("OPEN", "CLOSED") or not isinstance(title, str) or not isinstance(body, str):
        raise ThemeSectionError(f"tracker #{number} did not read as an issue with a state, a title and a body: "
                                f"{text[:300]!r}")
    return Place(state == "OPEN", tracker_theme(title, body))


def destination_problems(pr_body: str, closing: frozenset[int], place_for: Callable[[int], Place]) -> list[str]:
    """Why the fold lines of *pr_body* whose source is in *closing* send a section where it is lost: into a tracker
    that is not open, that is no theme tracker, or that is of another theme than its source (a legacy per-parent source
    has none, so any theme takes it). Each tracker is asked once; ``[]`` without a fold line, and nothing is asked."""
    places: dict[int, Place] = {}
    problems: list[str] = []
    for source, destination in dict.fromkeys((f.source, f.destination) for f in fold_lines(body_prose(pr_body))):
        if source not in closing:
            continue  # `_deferral_theme_fold_lines.unclosed` refuses it
        for number in (source, destination):
            if number not in places:
                places[number] = place_for(number)
        wanted, found = places[source].theme, places[destination]
        what = f"this ledger PR closes #{source} on sections moved into #{destination}, which"
        if not found.is_open:
            problems.append(f"{what} is closed: nobody would work them again; fold into an open tracker of the theme "
                            f"(or reopen #{destination})")
        if found.theme is None or (wanted is not None and found.theme != wanted):
            problems.append(f"{what} is {f'of theme {found.theme}' if found.theme else 'no theme tracker'}, not of "
                            f"{f'theme {wanted}' if wanted else 'a theme'}; fold into an open tracker of the theme")
    return problems
