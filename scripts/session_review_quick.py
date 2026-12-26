"""What ``prepare`` can refuse within seconds, before it reads the whole repository, and its progress lines."""

from __future__ import annotations

import sys
import time
from pathlib import Path

from session_review_answer import SEVERE
from session_review_brief import refuse_binary
from session_review_git import PinnedDiff, blob, neutral_repo, pinned_diff
from session_review_reach import always_asked
from session_review_records import Api, read_evidence
from session_review_run import SUBMITTED, Run, every_run
from session_review_unposted import as_json, said
from session_review_worktree import Here, Refused

#: Reviews of one branch that need no reason; the next one does, unless the last one named a HIGH.
FREE_ROUNDS = 2

#: The last step of a review. The document says the same, word for word.
AFTERWARDS = ("Only MEDIUM or LOW? Repair what takes minutes in one commit, open the pull request, defer the rest. A "
              "second session review before the pull request is for a repaired HIGH only.")


def say(step: str) -> None:
    """One line on the error stream, so that a slow step is not taken for a hang."""
    print(f"[{time.strftime('%H:%M:%S')}] {step}", file=sys.stderr, flush=True)


def readable_change(source: Path, base: str, head: str) -> PinnedDiff:
    """The change alone, without a search of the head; a binary file in it is refused here."""
    say("reading the change")
    with neutral_repo(source) as repo:
        diff = pinned_diff(repo, base, head)
    refuse_binary(diff)
    return diff


def refuse_absent_tests(source: Path, diff: PinnedDiff, always: tuple[str, ...], lent: bool) -> None:
    """Refuse a head without one of the tests that main asks of every change (``always_tests``): no run of this commit
    can show it green, so no review of it could ever pass."""
    with neutral_repo(source) as repo:
        absent = [path for path in always_asked(diff, always) if blob(repo, diff.head, path) is None]
    if absent:
        raise Refused(f"{diff.head[:12]} does not hold {', '.join(absent)}, and main needs a green run of it at the "
                      "reviewed commit (review.session_lists.always_tests). "
                      f"{'Its owner has to: ' if lent else ''}merge main in, push, run the named tests, then prepare "
                      "again")


def _named_a_high(api: Api, run: Run) -> bool:
    """Whether a sent review holds a finding above MEDIUM, or one whose severity nobody knows."""
    verdict = said(as_json(read_evidence(api, run.repo, run.run_id) or ""))
    found = verdict.get("findings") if verdict else None
    return any(item["severity"] in SEVERE for item in (found if isinstance(found, list) else []))


def check_rounds(api: Api, here: Here, reason: str) -> str:
    """What to say of the branch's earlier reviews; refuse a third one that has no reason and no HIGH before it.

    Counted are the owner's reviews that this machine sent and still keeps (14 days); one that was given up found
    nothing, and one that another session lent is not the owner's.
    """
    done = [run for run in every_run()
            if not run.lent and (run.repo, run.branch, run.state) == (here.repo, here.branch, SUBMITTED)]
    if len(done) < FREE_ROUNDS:
        return ""
    told = f"This branch already had {len(done)} session reviews"
    if reason.strip():
        return f"{told}; the reason for one more is in the start record.\n"
    if _named_a_high(api, done[-1]):
        return f"{told}; the last one named a HIGH, so one more needs no reason.\n"
    raise Refused(f"{told} and the last one named no HIGH. {AFTERWARDS} To start one all the same, say why: "
                  "--reason \"...\"")
