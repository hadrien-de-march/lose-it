#!/usr/bin/env python3
"""Hold the merges of a repository during a release: set, show, end, and the check both merge paths run.

    python3 scripts/merge_hold.py show
    python3 scripts/merge_hold.py set tested-only --owner <session> --reason "<why>" --minutes <1..360>
    python3 scripts/merge_hold.py set closed --owner <session> --reason "<why>" --minutes <1..60> [--except-pr <N>]
    python3 scripts/merge_hold.py end --owner <session>

What a hold is, where it lives and how it ends: ``merge_hold_state.py``. A new hold of the same owner replaces the old
one (a longer end, another level); over another owner's live hold it is refused, naming that owner. ``--except-pr``
names the pull requests that need only the gate while the hold is live, such as the release's own.

``check --pr N [--head SHA]`` is what ``guarded-gh-pr-merge.sh`` runs right before the merge and the merge janitor
before it starts on a pull request. It prints the live level (``none``, ``tested-only``, ``closed``) on stdout and the
reason of a refusal on stderr. Without ``--head`` only ``closed`` refuses.

Exit: 0 done, or the merge may go on; 16 the merge waits; 3 another owner's hold is live; 2 a refused argument;
1 GitHub did not do what was asked.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple  # noqa: UP035 -- the merge gate may run Python 3.8

#: Not resolved through a symlink: the scripts beside THIS path are the checkout's own.
SCRIPTS = Path(os.path.abspath(__file__)).parent
sys.path.insert(0, str(SCRIPTS))

import gh_backoff  # noqa: E402
import merge_hold_state as state  # noqa: E402
from _gh_rest_etag_cache import GH_TIMEOUT_SECONDS, RestUnavailable, get_page  # noqa: E402

OK, FAILED, BAD_ARGUMENT, OTHER_OWNER = 0, 1, 2, 3
#: The proof ``tested-only`` asks for. A repository without this script cannot set that level.
TESTS_SCRIPT = SCRIPTS / "merge_hold_tests.py"
#: The listing may lag the issue just created by a moment.
LISTING_TRIES, LISTING_WAIT_SECONDS = 5, 2.0
MAX_TEXT = 200
_REMOTE_RE = re.compile(r"^(?:https://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
                        r"([^/\s]+/[^/\s]+?)(?:\.git)?/?$")


class Refused(Exception):
    """The command was refused or failed; the exit status and the words for the caller."""

    def __init__(self, status: int, text: str) -> None:
        super().__init__(text)
        self.status = status


def gh(argv: List[str], what: str) -> str:
    """One ``gh`` call under the shared time limit and retries; a failure is :class:`Refused` naming ``what``."""
    try:
        done = gh_backoff.run_gh(["gh", *argv], timeout=GH_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(FAILED, f"could not {what}: {exc}") from exc
    if done.returncode != 0:
        raise Refused(FAILED, f"could not {what} (gh exited {done.returncode}): {gh_backoff.failure_text(done)}")
    return done.stdout


def origin_repo() -> str:
    """``owner/name`` of this checkout's origin. The URL is never printed: it may carry a credential."""
    done = subprocess.run(["git", "-C", str(SCRIPTS), "remote", "get-url", "origin"], capture_output=True, text=True,
                          check=False)
    found = _REMOTE_RE.match(done.stdout.strip())
    if done.returncode != 0 or found is None:
        raise Refused(BAD_ARGUMENT, "origin of this checkout is no github.com repository; pass --repo <owner>/<name>")
    return found.group(1)


def listing(repo: str) -> List[state.Hold]:
    """Every open hold issue. A command that writes needs a true answer, so a failed read is a failure here."""
    try:
        return state.every_hold(get_page(state.endpoint(repo))[0])
    except (RestUnavailable, ValueError) as exc:
        raise Refused(FAILED, f"could not read the holds of {repo}: {exc}") from exc


def refuse_other_owner(holds: Sequence[state.Hold], owner: str) -> None:
    others = [hold.text() for hold in holds if hold.owner != owner]
    if others:
        told = "; ".join(others)
        raise Refused(OTHER_OWNER, f"another hold is live: {told}. Write to its owner, or wait for its end.")


def refuse_replaced(holds: List[state.Hold], number: int, owner: str) -> None:
    """Refuse when a newer command of the same owner replaced hold ``number``, whether or not it is closed already."""
    newer = [hold.text() for hold in state.live(holds, state.utc_now()) if hold.number > number and hold.owner == owner]
    if newer:
        raise Refused(FAILED, f"another command of {owner} replaced this hold at the same moment: {'; '.join(newer)}")


def close(repo: str, hold: state.Hold) -> None:
    gh(["api", "-X", "PATCH", f"repos/{repo}/issues/{hold.number}", "-f", "state=closed"],
       f"close hold issue #{hold.number}")


def checked_text(name: str, value: str) -> str:
    """One short line without ``@``: GitHub notifies every ``@name`` an issue spells."""
    text = value.strip()
    if not text or len(text) > MAX_TEXT or not text.isprintable() or "@" in text:
        raise Refused(BAD_ARGUMENT, f"--{name} must be one line of 1 to {MAX_TEXT} characters without '@'")
    return text


def issue_text(hold: state.Hold) -> Tuple[str, str]:
    """Title and body of the hold's issue."""
    rule = ("A pull request the gate accepts merges once the tests naming its changed files ran green on its head."
            if hold.level == state.TESTED_ONLY else "Nothing merges.")
    but = f" These need only the gate: {', '.join(f'#{number}' for number in hold.allow)}." if hold.allow else ""
    record = state.record_line(hold.level, hold.owner, hold.reason, hold.ends_at, hold.allow)
    body = (f"Merges of this repository are held at level `{hold.level}`. {rule}{but}\n\n"
            f"- Owner: {hold.owner}\n- Reason: {hold.reason}\n- Ends: {state.paris(hold.ends_at)}, by itself\n\n"
            f"The owner ends it earlier with `python3 scripts/merge_hold.py end --owner {hold.owner}`; closing this "
            f"issue does the same. Do not edit the line below.\n\n{record}\n")
    return f"Merges are held ({hold.level}) until {state.paris(hold.ends_at)}: {hold.owner}", body


def create(repo: str, hold: state.Hold) -> int:
    """Open the hold's issue; its number."""
    gh(["label", "create", state.LABEL, "--repo", repo, "--force", "--color", "B60205", "--description",
        "An open issue with this label holds the merges (scripts/merge_hold.py)"], f"create label {state.LABEL}")
    title, body = issue_text(hold)
    answer = gh(["api", "-X", "POST", f"repos/{repo}/issues", "-f", f"title={title}", "-f", f"body={body}",
                 "-f", f"labels[]={state.LABEL}"], "open the hold issue")
    try:
        return int(json.loads(answer)["number"])
    except (ValueError, KeyError, TypeError) as exc:
        raise Refused(FAILED, f"GitHub's answer names no issue: {answer[:200]!r}") from exc


def confirm(repo: str, number: int, owner: str, sleep: Callable[[float], None]) -> List[state.Hold]:
    """The listing once it shows our issue. Two owners who set at the same moment both see the older issue: the
    younger one closes its own and is refused."""
    for attempt in range(LISTING_TRIES):
        if attempt:
            sleep(LISTING_WAIT_SECONDS)
        holds = listing(repo)
        refuse_replaced(holds, number, owner)
        ours = next((hold for hold in holds if hold.number == number), None)
        if ours is None:
            continue
        older = [hold for hold in state.live(holds, state.utc_now()) if hold.owner != owner and hold.number < number]
        if older:
            close(repo, ours)
        refuse_other_owner(older, owner)
        return holds
    raise Refused(FAILED, f"issue #{number} is open, and the listing does not show it as a hold: it holds nothing. "
                          f"Look at its label {state.LABEL}, or close it")


def set_hold(repo: str, args: argparse.Namespace, sleep: Callable[[float], None] = time.sleep) -> int:
    """Open the new hold first and close the owner's earlier one after, so there is no moment without one. Only an
    OLDER issue is closed: of two replacements at the same moment the newer stays, and the older says so."""
    owner, reason = checked_text("owner", args.owner), checked_text("reason", args.reason)
    longest = state.MAX_MINUTES[args.level]
    if not 1 <= args.minutes <= longest:
        raise Refused(BAD_ARGUMENT, f"--minutes for {args.level} is 1 to {longest}, not {args.minutes}")
    if args.level == state.TESTED_ONLY and not TESTS_SCRIPT.is_file():
        raise Refused(BAD_ARGUMENT, f"this repository has no {TESTS_SCRIPT.name}, which proves the tests of a pull "
                                    f"request; only {state.CLOSED} can be set here")
    refuse_other_owner(state.live(listing(repo), state.utc_now()), owner)
    ends_at = state.utc_now().replace(microsecond=0) + timedelta(minutes=args.minutes)
    hold = state.Hold(0, args.level, owner, reason, ends_at, tuple(sorted(set(args.except_pr))))
    number = create(repo, hold)
    done = confirm(repo, number, owner, sleep)
    now = state.utc_now()
    for old in done:
        if old.number < number and (old.owner == owner or old.ends_at <= now):
            close(repo, old)
    print(f"merge-hold: {repo} is held: {next(one for one in done if one.number == number).text()}")
    return OK


def end_hold(repo: str, args: argparse.Namespace) -> int:
    owner = checked_text("owner", args.owner)
    holds = state.live(listing(repo), state.utc_now())
    mine = [hold for hold in holds if hold.owner == owner]
    if not mine:
        refuse_other_owner(holds, owner)
        print(f"merge-hold: {repo} has no live hold")
        return OK
    for hold in mine:
        close(repo, hold)
        print(f"merge-hold: ended: {hold.text()}")
    return OK


def show(repo: str, _args: argparse.Namespace) -> int:
    holds = state.live(listing(repo), state.utc_now())
    for hold in holds:
        print(f"merge-hold: {repo} is held: {hold.text()}")
    if not holds:
        print(f"merge-hold: {repo} has no live hold")
    return OK


def tests_proof(repo: str, pr: int, head: str) -> Tuple[bool, str, str]:
    """Whether the tests naming the changed files ran green on ``head``, what to do when they did not, and a note."""
    if not TESTS_SCRIPT.is_file():
        return False, f"{TESTS_SCRIPT.name} is missing beside this script, so no test run can be read: sync it", ""
    done = subprocess.run([sys.executable, str(TESTS_SCRIPT), "--repo", repo, "--pr", str(pr), "--head", head],
                          capture_output=True, text=True, check=False)
    told, noted = done.stdout.strip(), done.stderr.strip()
    if done.returncode != 0 and not told:
        return False, f"its test run cannot be read: {noted[-600:]}", ""
    return done.returncode == 0, told, f"\n{noted}" if noted else ""


def verdict(repo: str, pr: int, head: str, reading: state.Reading) -> Tuple[str, Optional[str]]:
    """The live level, and why this merge waits (``None`` when it may go on)."""
    if reading.unanswered:
        return "unknown", (f"{reading.unanswered}. Nothing merged on this try: run it again in a few minutes. No push "
                           "is needed")
    holds = [hold for hold in reading.holds if pr not in hold.allow]
    if not holds:
        return "none", None
    first = holds[0]
    if first.level == state.CLOSED:
        return first.level, (f"merges are held: {first.text()}. Nothing is wrong with this pull request: do not push, "
                             f"and run the same merge again after {state.paris(first.ends_at)}, or once the owner ends "
                             "the hold")
    if not head:
        return first.level, None
    proven, text, note = tests_proof(repo, pr, head)
    if proven:
        print(f"merge-hold: {first.text()}. {text}{note}", file=sys.stderr)
        return first.level, None
    return first.level, f"{text}.\nmerge-hold: merges are held, and need their tests green: {first.text()}{note}"


def check(repo: str, args: argparse.Namespace) -> int:
    reading = state.read(repo)
    if reading.warning:
        print(f"merge-hold: {reading.warning}", file=sys.stderr)
    level, waits = verdict(repo, args.pr, args.head, reading)
    print(level)
    if waits is None:
        return OK
    print(f"REFUSED: PR #{args.pr} waits: {waits}.", file=sys.stderr)
    return state.HELD_EXIT


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", help="owner/name (default: origin of this checkout)")
    verbs = parser.add_subparsers(dest="verb", required=True)
    setter = verbs.add_parser("set", help="hold the merges")
    setter.add_argument("level", choices=sorted(state.MAX_MINUTES))
    setter.add_argument("--reason", required=True)
    setter.add_argument("--minutes", type=int, required=True, help=f"how long at most: {state.MAX_MINUTES}")
    setter.add_argument("--except-pr", type=int, action="append", default=[], help="needs only the gate (repeatable)")
    ender = verbs.add_parser("end", help="end your own hold")
    for verb in (setter, ender):
        verb.add_argument("--owner", required=True, help="the session that owns the hold")
    verbs.add_parser("show", help="print the live hold")
    checker = verbs.add_parser("check", help="may this pull request merge now?")
    checker.add_argument("--pr", type=int, required=True)
    checker.add_argument("--head", default="", help="the validated head commit; needed to judge tested-only")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    verbs = {"set": set_hold, "end": end_hold, "show": show, "check": check}
    try:
        return verbs[args.verb](args.repo or origin_repo(), args)
    except Refused as exc:
        print(f"merge-hold: REFUSED: {exc}", file=sys.stderr)
        return exc.status


if __name__ == "__main__":
    raise SystemExit(main())
