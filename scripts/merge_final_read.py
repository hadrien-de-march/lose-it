#!/usr/bin/env python3
"""Is a pull request still the one the gates accepted? Read once more, right before the merge.

    ... | python3 scripts/merge_final_read.py --pr <n> --head <validated sha> --base <validated base branch>

``guarded-gh-pr-merge.sh`` reads the pull request once, then its gates and the consumer hooks run for minutes. In that
time someone can add ``do-not-merge``, close it, turn it into a draft, retarget it or push a conflict. GitHub's merge
call knows nothing of the label or of the base the gates accepted, and names the others only by a failed call. Standard
input is a ``gh pr view --json`` answer with :data:`FIELDS`.

Exit: 0 nothing that refuses a merge has changed; 9 a ``do-not-merge`` label holds it (the gate's own code for that);
1 it changed otherwise, or the answer is unusable. ``mergeable: UNKNOWN`` refuses nothing: GitHub computes it again
after any push to the base, and the gates already read a settled value.
"""

from __future__ import annotations

import argparse
import json
import sys

UNCHANGED, CHANGED, HELD = 0, 1, 9
HOLD_LABEL = "do-not-merge"
#: What the shell asks ``gh pr view --json`` for; an answer without one of them is unusable.
FIELDS = ("state", "isDraft", "mergeable", "mergeStateStatus", "headRefOid", "baseRefName", "labels")


class Unusable(Exception):
    """The answer cannot say whether the pull request changed."""


def parse(text: str) -> dict[str, object]:
    """The answer as an object holding every field of :data:`FIELDS`; raises naming what is wrong."""
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise Unusable(f"not JSON ({exc.msg}): {text.strip()[:120]!r}") from exc
    if not isinstance(value, dict):
        raise Unusable(f"a JSON {type(value).__name__}, not an object")
    missing = [field for field in FIELDS if field not in value]
    if missing:
        raise Unusable(f"no {', '.join(missing)} in the answer")
    if not isinstance(value["labels"], list):
        raise Unusable("labels is not a list")
    return value


def is_held(pull: dict[str, object]) -> bool:
    labels = pull["labels"]
    assert isinstance(labels, list)
    return any((label.get("name") if isinstance(label, dict) else label) == HOLD_LABEL for label in labels)


def change(pull: dict[str, object], head: str, base: str) -> str | None:
    """What makes this pull request another one than the gates accepted, or ``None``."""
    if pull["state"] != "OPEN":
        return f"is {pull['state'] or 'in no state'}, not OPEN"
    if pull["isDraft"] is not False:
        return "is a draft now"
    if pull["headRefOid"] != head:
        return f"moved to head {pull['headRefOid']}; the gates accepted {head}"
    if pull["baseRefName"] != base:
        return f"now targets {pull['baseRefName']}; the gates accepted it for {base}"
    if pull["mergeable"] == "CONFLICTING" or pull["mergeStateStatus"] == "DIRTY":
        return "conflicts with its base branch now"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refuse a merge when the pull request changed under the gates")
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--head", required=True, help="the head commit the gates accepted")
    parser.add_argument("--base", required=True, help="the base branch the gates accepted")
    args = parser.parse_args(argv)
    try:
        pull = parse(sys.stdin.read())
    except Unusable as exc:
        print(f"REFUSED: PR #{args.pr} could not be read again right before the merge: {exc}", file=sys.stderr)
        return CHANGED
    if is_held(pull):
        print(f"REFUSED: PR #{args.pr} got the {HOLD_LABEL} label while the gates ran; it waits until the label is "
              "removed", file=sys.stderr)
        return HELD
    why = change(pull, args.head, args.base)
    if why is None:
        return UNCHANGED
    print(f"REFUSED: PR #{args.pr} {why}. It changed while the gates ran: run the merge again", file=sys.stderr)
    return CHANGED


if __name__ == "__main__":
    sys.exit(main())
