"""Read the current finding block from an append-only deferral restamp.

Earlier rounds stay in the issue and remain owed. Identity compares the latest
round with the current verdict; closure still requires the existing merged-fix
proof for the whole tracker. Legacy layouts keep their existing reader.
"""

from __future__ import annotations

import re

from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError
from codex_own_pr._mdw_closing import _canonical_findings_block
from codex_own_pr._mdw_policy import _markdown_sections

# A heading opens a round section only when it is round-SHAPED: "Round " and a
# digit, or the producer's " — " separator. A legacy hand-written tracker may have
# a prose heading that merely starts with the word ("## Round count, honestly" in
# a consumer's closed tracker failed every watchdog sweep, #3534); that is not
# round metadata, so the legacy reader applies. A producer slip ("Round 3 - <sha>",
# "Round 1", "Round nope — <sha>") still opens a section and fails _ROUND loudly.
_ROUND_PREFIX = re.compile(r"^Round (?:[0-9]|.* — )")
_ROUND = re.compile(r"^Round (?P<number>[1-9][0-9]*) — (?P<head>[0-9a-f]{40})$")


def _round_error(issue_number: int, reason: str) -> OrchestrateDeferError:
    return OrchestrateDeferError(
        f"issue #{issue_number} has invalid restamp round metadata: {reason}; "
        "refusing to select historical findings as the current deferral"
    )


def _validated_rounds(body: str, issue_number: int) -> list[tuple[int, str, str]]:
    sections = _markdown_sections(
        body, opener=_ROUND_PREFIX, opener_level=2, closing_level=2,
    )
    rounds: list[tuple[int, str, str]] = []
    for heading, block in sections:
        match = _ROUND.fullmatch(heading.string.strip())
        if match is None:
            raise _round_error(issue_number, f"malformed heading {heading.string!r}")
        number = int(match.group("number"))
        if number < 2 or (rounds and number <= rounds[-1][0]):
            raise _round_error(issue_number, "round numbers must increase from at least 2")
        rounds.append((number, match.group("head"), block))
    return rounds


def restamped_findings_block(body: str, *, current_head: str, issue_number: int) -> str | None:
    """Latest canonical round, or None when the body has no restamp rounds.

    Do not search backwards for a matching SHA or record set: a stale older
    round cannot stand in for the latest round. Gaps in ordinals are allowed:
    the producer counts heading-shaped lines even inside historical fences,
    whereas identity must ignore those fenced examples as actual sections.
    """
    rounds = _validated_rounds(body, issue_number)
    if not rounds:
        return None
    _canonical_findings_block(body, issue_number=issue_number)
    _number, head, block = rounds[-1]
    if head != current_head:
        raise _round_error(issue_number, "latest round SHA does not match the current Source SHA")
    return block
