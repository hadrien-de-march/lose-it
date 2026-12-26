#!/usr/bin/env python3
"""What gh said when ``gh pr merge`` failed, and whether the guarded merge may ask GitHub once more.

    python3 scripts/guarded-gh-pr-merge-again.py --pr <n> --said <file> [--never <reason>]

GitHub refuses a merge with "Base branch was modified. Review and try the merge again." when another merge lands in the
same seconds. That answer is about the moment, not about the pull request, so it is the one answer worth a second try.

``guarded-gh-pr-merge.sh`` runs this after a failed merge call; *file* holds what gh wrote on stderr. On that one answer
this waits :data:`WAIT_SECONDS` and exits 0. The script then reads the pull request; only while it is open does it start
itself again, once, with the same ``--match-head-commit``. EVERY gate runs again there, because each one judged the old
base. This file decides nothing about the pull request and never merges.

Prints gh's last line on stdout, with anything shaped like a GitHub token or a login in a URL replaced.
Exit: 0 the base moved and a second try is allowed; 3 no second try (another answer, or *reason* rules it out).
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

AGAIN, NO = 0, 3
#: Between GitHub's answer and the second try: the other merge has landed by then.
WAIT_SECONDS = 5.0
BASE_MOVED = re.compile(r"\bBase branch was modified\. Review and try the merge again\b")
#: One line of a report, not a page.
LINE_CHARS = 300
_CONTROL = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f]")
_SECRETS = ((re.compile(r"\b(?:gh[pousr]_|github_pat_)\w+"), "<redacted>"),
            (re.compile(r"(https?://)[^/\s@]+@"), r"\1<redacted>@"))


def last_line(text: str) -> str:
    """gh's last non-empty line, one printable line without a secret; "" when gh wrote nothing."""
    lines = [line for raw in text.splitlines() if (line := _CONTROL.sub("", raw).strip())]
    said = lines[-1] if lines else ""
    for secret, mark in _SECRETS:
        said = secret.sub(mark, said)
    return said[:LINE_CHARS]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--said", type=Path, required=True, help="the file holding gh's stderr")
    parser.add_argument("--never", default="", help="why this merge gets no second try; empty: it may")
    args = parser.parse_args(argv)
    said = last_line(args.said.read_text(encoding="utf-8", errors="replace"))
    print(said or "(nothing on stderr)", flush=True)
    if not BASE_MOVED.search(said):
        return NO
    moved = f"guarded-gh-pr-merge: PR #{args.pr}: another merge changed the base branch while GitHub merged this one"
    if args.never:
        print(f"{moved}. It is not asked again: {args.never}", file=sys.stderr)
        return NO
    print(f"{moved}. In {WAIT_SECONDS:g} s, if it is still open, every gate runs again on the new base and GitHub is "
          "asked once more for the same head", file=sys.stderr, flush=True)
    time.sleep(WAIT_SECONDS)
    return AGAIN


if __name__ == "__main__":
    sys.exit(main())
