"""No class, literal table or script function goes over its limit, and one already over never grows.

``block_size.py`` measures and decides on plain text; this hands it the two sides of a change. ``regrowth.py`` runs it;
``quality.block_size_cap: false`` turns it off.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import block_size  # noqa: E402
from function_size_cap import is_exempt_path  # noqa: E402
from regrowth_changes import Change  # noqa: E402
from regrowth_config import RegrowthPolicy  # noqa: E402
from size_refusal import Unmeasured, advice, longest_parts  # noqa: E402

WHERE = {"class": "a class of its own", "object": "a table of its own", "function": "a function of its own"}


def judged(path: str, policy: RegrowthPolicy) -> bool:
    """Research folders are those of ``quality.file_growth``."""
    return (policy.block_size_cap and path.endswith(block_size.SUFFIXES)
            and not is_exempt_path(path, policy.file_growth.exempt_paths))


def _worded(refusal: block_size.Refusal, text: str) -> str:
    """The refusal with how many lines are too many and which parts of the block could move."""
    block = refusal.block
    return refusal.render().strip() + advice(
        block.lines - max(refusal.limit, refusal.before), WHERE[block.kind],
        longest_parts(block_size.inside(refusal.path, text, block)), numbered=False)


def refusals(changes: Iterable[Change]) -> list[str]:
    """One line per block the change leaves over its limit and longer than before, and per text that cannot be read."""
    read = list(changes)
    before = {change.path: change.before for change in read if change.before}
    after = {change.path: change.after for change in read if change.after}
    unread: list[str] = []
    while True:
        try:
            return unread + [_worded(refusal, after[refusal.path]) for refusal in block_size.refusals(before, after)]
        except SyntaxError as error:  # refused by name, and the other files are still judged
            unread.append(Unmeasured(f"{error}; its classes, tables and functions are not measured"))
            before.pop(str(error.filename), None)
            del after[str(error.filename)]
