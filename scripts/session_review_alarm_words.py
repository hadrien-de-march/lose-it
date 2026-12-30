"""The words of the room messages about session reviews (``session_review_alarm.py``). They are read on a phone.

No commit id, no path before the last paragraph and never the text of a log: a refusal is told in this file's words for
its check, and the job's log has the rest.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

CHANGED, PUSHER, UNCONFIRMED, REFUSED, STOPPED = "changed", "pusher", "unconfirmed", "refused", "stopped"
KINDS = (CHANGED, PUSHER, UNCONFIRMED, REFUSED, STOPPED)
NAMED = 5
#: Said after the change whose accepted review nobody here can have lent.
NO_LENDER = (" (lent by a session that this machine has no log of: it ran on another machine, its log is gone, or "
             "somebody made it up)")
STILL = "What still works: nothing merges without a review that the server made or checked."


@dataclass(frozen=True)
class Words:
    """One kind of event: its headline, what happened, what is said after ``STILL``, what the member does
    next, and where the reasons are."""

    headline: str
    happened: str
    still: str
    repair: str
    log: str = "the job's log"


WORDS = {
    CHANGED: Words(
        "🔴 A session review does not match its own log",
        "what was recorded contradicts the reviewer's log on this machine, for the session review of:",
        "For 7 days the server reviews the changes of that session itself.",
        "It reads why in the job's log, has a change that is already merged reviewed again, and says here whether it "
        "was cheating or a fault of ours."),
    PUSHER: Words(
        "🔴 A record of who pushed is not true",
        "GitHub has a record that a session pushed, and this machine shows that this session did not. It is the "
        "record of a push to:",
        "For 7 days the server reviews that branch itself.",
        "It reads why in the job's log, finds out which session pushed, and says here whether it was cheating or a "
        "fault of ours."),
    UNCONFIRMED: Words(
        "🟠 An accepted session review could not be confirmed",
        "the server accepted it, and nothing on this machine confirms it. It is the session review of:",
        "Nobody is accused, and the session may go on.",
        "It reads why in the job's log, looks for the log if it is gone, and asks that session what happened to it."),
    REFUSED: Words(
        "🟠 The server refuses one session review after the other",
        "the last 3 session reviews were all refused, within 24 hours. Why, the newest first:",
        "The server's own reviewers review these changes.",
        "It finds what the sessions send wrong, or what the check reads wrong, and repairs that.",
        "the logs of the review jobs"),
    STOPPED: Words(
        "🟠 The comparison of session reviews with their logs does not work",
        "{since}. It should run every 15 minutes. Until it works again, nobody notices a changed review.",
        "The server checks every session review as before.",
        "It reads the last FAILED line of the job's log and repairs what that names."),
}

#: The review job's checks by number (docs/session-review.md), each as what was wrong.
CHECKS = {
    1: "the pull request had changed since the review",
    2: "the reviewer ran with other instructions than main's",
    3: "the server builds another brief for this change",
    4: "the review does not match its recorded start",
    5: "the reviewer got another prompt than the fixed one",
    6: "it was not the fixed reviewer, started by the session itself",
    7: "it ran on another model or effort",
    8: "something else than the brief spoke to the reviewer",
    9: "the reviewer used more than the brief's files",
    10: "the reviewer did not receive the whole brief",
    11: "the reviewer left something out, or cited a place outside the change",
    12: "the rows of the reviewer's log do not follow each other",
    13: "the last answer is not a review",
    14: "a changed file is one that only the server may review",
    15: "the change is too large",
    16: "the session, the branch or the pull request is suspended",
    17: "an earlier finding or a failed review still stands",
    18: "the change is not low risk",
    19: "the tests that must pass first have no green run on this commit",
    20: "the lending session is one of the change's own, or a push names no session",
}


def clock(at: float, zone: str) -> str:
    """A moment for the room, in the board's zone."""
    return f"{datetime.fromtimestamp(at, ZoneInfo(zone)):%d %B, %H:%M %Z}"


def check_words(rows: Sequence[int]) -> list[str]:
    """Each check that refused, once, in the order given."""
    said = []
    for row in dict.fromkeys(rows):
        times = f", {rows.count(row)} times" if rows.count(row) > 1 else ""
        said.append(f"{CHECKS.get(row, 'a check that this message has no words for')} (check {row}{times})")
    return said


def _some(names: Sequence[str]) -> list[str]:
    unique = list(dict.fromkeys(names))
    return [*unique[:NAMED], *([f"{len(unique) - NAMED} more"] if len(unique) > NAMED else [])]


def started(kind: str, names: Sequence[str], runs: Sequence[str], member: str, when: str) -> str:
    """The message when events of one kind start. For ``STOPPED`` the one name is the sentence that says since when."""
    words = WORDS[kind]
    happened = words.happened.format(since=names[0]) if kind == STOPPED else words.happened
    listed = [] if kind == STOPPED else [f"• {name}" for name in _some(names)]
    what = "push record" if kind == PUSHER else "review"
    where = f"{what} {', '.join(_some(runs))} in {words.log}" if runs else words.log
    return "\n\n".join((words.headline, "\n".join([f"What happened: {happened}", *listed]), f"{STILL}\n{words.still}",
                        f"Who repairs it: the session behind {member}.\n{words.repair}",
                        f"Details: {where}; docs/session-review.md, \"The audit\".\n⏱ {when}"))


def ended(sentences: Sequence[str], when: str) -> str:
    """The message when events end, one paragraph each."""
    return "\n\n".join([*(f"✅ Over: {sentence}." for sentence in sentences), f"⏱ {when}"])
