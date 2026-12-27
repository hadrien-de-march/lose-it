#!/usr/bin/env python3
"""Does this push bring a file or a function over its size limit? Then it does not leave the machine.

    python3 scripts/size_push_gate.py --repo-root <path> < <the lines git gives a pre-push hook>

Founders' decision, 24 December 2026: the author learns it at the push, not from a red job minutes later. The git
pre-push hook runs it for every push of a branch, a plain ``git push`` included.

WHAT IS JUDGED. For each pushed branch, what it brings since its merge base with ``origin``'s default branch: the same
range the merge is judged on (``size_merge_gate.py``), by the same check, ``check_function_size_cap.py`` beside this
file. Old oversized code the branch does not touch never blocks. A deleted branch and a tag bring nothing. The check
itself obeys the line ``Size deferred: <why now>`` (``size_deferral.py``), here in a commit message, and its refusal
names it.

A BROKEN CHECK NEVER BLOCKS A PUSH: no answer (a crash, a git error, ``--seconds`` used up by all branches together)
lets the push go on with a WARNING. The merge is refused there, so nothing slips through. A branch that is refused
stops the push, whatever happens to the others.

Exit: 0 the push may go on; 17 refused, with one line per file or function.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from types import FrameType
from typing import NamedTuple

sys.path.insert(0, str(Path(os.path.abspath(__file__)).parent))

from size_check_answer import CHECK, Answer, NoAnswer, answer_for, git  # noqa: E402

GOES_ON, REFUSED = 0, 17
#: A slow machine makes nobody wait longer than this for one push.
SECONDS = 60.0
HOW = "Split it, or defer it where the check above says how, commit, and push again."


class OutOfTime(NoAnswer):
    """The whole push has used its time: no branch after this one is judged either."""


class Found(NamedTuple):
    said: list[Answer]
    unknown: list[str]


def pushed_branches(lines: Iterable[str]) -> dict[str, str]:
    """Branch name -> pushed commit, from git's ``<local ref> <local sha> <remote ref> <remote sha>`` lines."""
    found: dict[str, str] = {}
    for line in lines:
        fields = line.split()
        if len(fields) == 4 and fields[2].startswith("refs/heads/") and fields[1].strip("0"):
            found[fields[2].removeprefix("refs/heads/")] = fields[1]
    return found


def default_branch(root: Path) -> str:
    """``origin``'s default branch as this clone knows it, ``origin/main`` where it was never recorded."""
    ref = "refs/remotes/origin/HEAD"
    row = git(root, "for-each-ref", "--format=%(refname) %(symref)", ref)
    if not row:
        print(f"size limits: NOTE this clone has no {ref}, comparing with origin/main", file=sys.stderr)
        return "refs/remotes/origin/main"
    target = row.removeprefix(ref).strip()
    if not target:
        raise NoAnswer(f"{ref} names no branch")
    return target


@contextlib.contextmanager
def _deadline(seconds: float) -> Iterator[None]:
    """One limit for everything inside, git and the check alike: past it, :class:`OutOfTime` stops what runs."""
    def stop(_signal: int, _frame: FrameType | None) -> None:
        raise OutOfTime(f"no answer within {seconds:g} s")

    before = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def _judge(root: Path, main: str, commit: str, seconds: float, found: Found) -> None:
    try:
        base = git(root, "merge-base", main, commit)
        if base != commit:
            found.said.append(answer_for(root, base, commit, "", seconds=seconds))
    except OutOfTime:
        raise
    except NoAnswer as error:
        found.unknown.append(f"{commit[:12]}: {error}")


def answers(root: Path, branches: dict[str, str], seconds: float) -> Found:
    """What the check says of each branch that brings a commit. One branch without an answer hides no other's."""
    found = Found([], [])
    try:
        with _deadline(seconds):
            main = default_branch(root)
            for commit in dict.fromkeys(branches.values()):
                _judge(root, main, commit, seconds, found)
    except NoAnswer as error:
        found.unknown.append(str(error))
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--seconds", type=float, default=SECONDS, help=f"longest wait for the check ({SECONDS:.0f})")
    args = parser.parse_args(argv)
    branches = pushed_branches(sys.stdin)
    if not branches:
        return GOES_ON
    found = Found([], [f"{CHECK} is missing"])
    if CHECK.is_file():
        found = answers(args.repo_root.resolve(), branches, args.seconds)
    for answer in found.said:
        if not answer.refuses:
            print(f"size limits: {answer.text}", file=sys.stderr)  # the check may have warned
    texts = [answer.text for answer in found.said if answer.refuses]
    for why in found.unknown:
        print(f"size limits: WARNING not checked{'' if texts else ', the push goes on'}; an oversized file or function "
              f"will be refused at the merge. {why}", file=sys.stderr)
    if not texts:
        return GOES_ON
    print("STOP: this push brings code that is too large. Nothing was pushed.\n" + "\n".join(texts) + f"\n{HOW}",
          file=sys.stderr)
    return REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
