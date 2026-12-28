"""The commits of main in a row that a change undoes together inside one file, for ``main_put_back.py``."""

from __future__ import annotations

import difflib
import os
from collections.abc import Sequence
from typing import TypeVar

C = TypeVar("C")


def _cut(main: list[bytes], mine: list[bytes]) -> set[bytes]:
    """The lines of main that the change takes out and writes nothing in place of. Only the part between the first and
    last difference is compared."""
    start = len(os.path.commonprefix([main, mine]))
    main, mine = main[start:], mine[start:]
    end = len(os.path.commonprefix([main[::-1], mine[::-1]]))
    main, mine = main[: len(main) - end], mine[: len(mine) - end]
    steps = difflib.SequenceMatcher(None, main, mine, autojunk=False).get_opcodes()
    return {line for step, first, last, _, _ in steps if step == "delete" for line in main[first:last]}


def undone_in_a_row(olders: Sequence[list[bytes]], main: list[bytes], mine: list[bytes]) -> int:
    """How many of the newest commits of one file ``mine`` undoes together, 0 for none.

    ``olders``: the file before each of them, newest first. Where commits in a row write one line anew, main holds the
    last form only, so no single one of them shows that an older tree lost it."""
    furthest = 0
    last_gained, last_given_up, cut = set[bytes](), set[bytes](), None
    for number, older in enumerate(olders, 1):
        gained, given_up = set(main) - set(older), set(older) - set(main)
        # No more lost than at the last match: ``mine`` does not undo the commits in between.
        if (
            (gained <= last_gained and given_up <= last_given_up)
            or not gained
            or gained & set(mine)
            or not given_up <= set(mine)
        ):
            continue
        if given_up or gained & (cut := _cut(main, mine) if cut is None else cut):
            furthest, last_gained, last_given_up = number, gained, given_up
    return furthest


def without_cycles(rows: Sequence[tuple[C, list[str]]]) -> list[tuple[C, list[str]]]:
    """``rows`` without the commits of one file that cancelled each other.

    Each row: a commit, and the content before and after it; newest first. A line that one commit added and the next one
    took out is in no version the change lost, so neither commit is named for it."""
    kept: list[tuple[C, list[str]]] = []
    reached = (
        {rows[0][1][1]: 0} if rows else {}
    )  # a content of the file, and how many commits were kept to go back to it
    for commit, blobs in rows:
        before = blobs[0]
        if before in reached:
            while len(kept) > reached[before]:
                del reached[kept.pop()[1][0]]
        else:
            kept.append((commit, blobs))
            reached[before] = len(kept)
    return kept
