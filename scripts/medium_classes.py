"""The week's top MEDIUM classes, as checks a builder runs on its own diff before its single push.

    python3 scripts/medium_classes.py top --block     # the `Class checks:` block to paste in a builder brief

The counts are the ones of the board's ``review_medium_inflow`` row: one Agent Review verdict per head of the PRs merged
in the last 7 days, by the class each verdict's ``**MEDIUM classes:**`` line gives. The question asked for a class is
``check_platform.medium_inflow.checks``. A MEDIUM without a class is counted apart, never guessed: one whose review
was not asked for a class (no such line in the verdict) apart from one that was asked and carries none.
``brief_lint_classes.py`` warns about a code brief without a fresh block. Exit 2, naming the cause, when the window
cannot be read.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from check_platform import cli
from check_platform.context import Context
from check_platform.gh_callers import declare_board_caller
from check_platform.reviews_listing import LISTING_KEY
from check_platform.reviews_medium import KNOB, class_counts, one_per_head, policy, without_class
from check_platform.reviews_medium_verdict import NOT_ASKED, UNLABELLED
from check_platform.reviews_read import read

#: How many classes the block names.
TOP_N = 5
#: So many MEDIUMs with a class rank the classes, however many more come from reviews nobody asked for one.
ENOUGH_CLASSED = 100
#: ``brief_lint_classes.py`` reads the header's first words and this stamp.
BLOCK_KEY = "Class checks:"
STAMP_FORMAT = "%Y-%m-%dT%H:%MZ"
COMMAND = "python3 scripts/medium_classes.py top --block"


def mostly_not_asked(counts: Counter[str]) -> bool:
    """Whether over half of the MEDIUMs come from reviews nobody asked for a class."""
    return 2 * counts[NOT_ASKED] > sum(counts.values())


def ranks(counts: Counter[str]) -> bool:
    """Whether the MEDIUMs with a class rank the classes: they are the most of the week, or :data:`ENOUGH_CLASSED`.
    A reviewer that starts to name classes is asked in every review from then on, so its first days are no selection."""
    classed = sum(counts.values()) - counts[NOT_ASKED] - counts[UNLABELLED]
    return not mostly_not_asked(counts) or classed >= ENOUGH_CLASSED


def top(counts: Counter[str], checks: Mapping[str, str]) -> list[tuple[str, int]]:
    """The :data:`TOP_N` classes with a check that gave the most MEDIUMs; a tie keeps the declared order, and so does a
    window that does not rank them (:func:`ranks`)."""
    ranked = sorted(checks, key=lambda cid: counts[cid], reverse=True) if ranks(counts) else list(checks)
    return [(cid, counts[cid]) for cid in ranked[:TOP_N]]


def _which(ranked: list[tuple[str, int]], counts: Counter[str]) -> str:
    """What the named checks are: the week's classes, or only the first of the list and why."""
    if not ranks(counts):
        return (f"the first {len(ranked)} checks of the list, NOT the week's classes, as most MEDIUMs were not asked "
                f"for a class and under {ENOUGH_CLASSED} carry one")
    if any(count for _, count in ranked):
        return (f"the {len(ranked)} classes with the most MEDIUMs"
                + (", counted on the reviews that were asked for a class" if mostly_not_asked(counts) else ""))
    return f"the first {len(ranked)} checks, none of their classes was given to a MEDIUM"


def render_block(ranked: list[tuple[str, int]], checks: Mapping[str, str], at: datetime, reviews: int,
                 counts: Counter[str]) -> str:
    """The stamped header, then one line per class; the header alone when no class has a check."""
    source = f"({'; '.join([f'{reviews:,} reviews', *without_class(counts), f'`{COMMAND}`'])})"
    stamp = f"{BLOCK_KEY} as of {at.astimezone(UTC).strftime(STAMP_FORMAT)}"
    if not ranked:
        return f"{stamp}, no class has a check in `{KNOB}.checks`: nothing to answer {source}."
    header = (f"{stamp}, {_which(ranked, counts)} over the last 7 days {source}. Before your single push, answer each "
              "on your own diff and fix what it finds:")
    return "\n".join([header, *(f"- {cid} ({count}): {checks[cid]}" for cid, count in ranked)])


def _read_at(ctx: Context) -> datetime:
    """When the window's PR listing was read: the instant the counts are whole through."""
    at = ctx.gh.answered_at(LISTING_KEY)
    return ctx.now if at is None else datetime.fromtimestamp(at, UTC)


def answer(ctx: Context, *, block: bool) -> str:
    """The block, or the same reading as JSON. Offline, the 7 days end when the listing was read, not today: counted
    from today, an old listing would pass a few days off as a week."""
    if ctx.offline:
        ctx.now = _read_at(ctx)
    rules = policy(ctx.board.medium_inflow)
    if rules is None:
        raise ValueError(f"the rendered board config predates `{KNOB}`; run `hstack sync`")
    reviews = one_per_head(read(ctx))
    counts, at = class_counts(reviews), _read_at(ctx)
    ranked = top(counts, rules.checks)
    if block:
        return render_block(ranked, rules.checks, at, len(reviews), counts)
    return json.dumps({"as_of": at.isoformat(), "reviews": len(reviews), "not_asked": counts[NOT_ASKED],
                       "unlabelled": counts[UNLABELLED], "mostly_not_asked": mostly_not_asked(counts),
                       "ranks": ranks(counts), "top": [
        {"class": cid, "count": count, "check": rules.checks[cid]} for cid, count in ranked]}, indent=2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The week's top MEDIUM classes, with the check of each")
    command = parser.add_subparsers(dest="command", required=True).add_parser(
        "top", help="the classes with the most MEDIUMs over the last 7 days")
    command.add_argument("--block", action="store_true", help="print the block a builder brief carries, not JSON")
    command.add_argument("--offline", action="store_true", help="answer from the board's caches, whatever their age")
    args = parser.parse_args(argv)
    os.environ.setdefault("HSTACK_GH_CLASS", "bulk")  # a bulk reader, as the board: it leaves the merge gate's quota
    declare_board_caller(os.environ)
    try:
        ctx = cli.build_context(argparse.Namespace(repo_root=Path(__file__).resolve().parents[1], live=False,
                                                   offline=args.offline, prs=cli.DEFAULT_PR_SAMPLE), datetime.now(UTC))
        text = answer(ctx, block=args.block)
        ctx.gh.flush()
    except Exception as exc:  # reported with its type and cause, and the run exits 2
        print(f"medium_classes: {args.command} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
