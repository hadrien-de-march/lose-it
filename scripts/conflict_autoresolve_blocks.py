"""The keyed three-way UNION behind ``conflict_autoresolve``: every rule splits a file into blocks, this merges them.

Ported from lose-it ``scripts/conflict_autoresolve_blocks.py`` (origin/main d793aac), unchanged in logic.

A registered append-only file is a head, a run of KEYED blocks (a declaration in a module-level tuple, a plan's
"PR N as built" section, a JSON map key) and a tail. Git merges it line by line, so when both sides append a
block at the same place its hunk splits INSIDE a block (``revision="0529"`` against ``revision="0527"`` inside one
constructor call, seen in the donor on 2026-12-07): keeping "both sides" of that hunk is wrong. Here each key is
merged on its own:

* a key only one side changed (added, edited or deleted) takes that side;
* a key both sides changed identically takes it once;
* a key both sides changed DIFFERENTLY refuses (:class:`MergeRefusedError`): that is a real conflict, the owner's.

Main's blocks keep main's order. A block only the PR added goes before the first block whose order key is
greater (revision or PR-number order), after the last ordered block when none is, and, for a block with no order
key, right after the block that precedes it in the PR's file. The head and the tail merge with ``git merge-file``:
a clean merge is kept, any conflict refuses. Nothing here guesses.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

#: A natural sort key: ``"0399b"`` -> ``((0, 399), (1, "b"))``; ints and strings never compare to each other.
OrderKey = tuple[tuple[int, int | str], ...]

_TOKEN: Final = re.compile(r"\d+|\D+")


class MergeRefusedError(Exception):
    """The merge cannot be decided mechanically; the message names the file, the key and why."""


@dataclass(frozen=True)
class Block:
    key: str
    text: str


@dataclass(frozen=True)
class Split:
    """One version of a file: everything before the blocks, the blocks in file order, everything after."""

    head: str
    blocks: tuple[Block, ...]
    tail: str


def natural_key(value: str) -> OrderKey:
    return tuple((0, int(tok)) if tok.isdigit() else (1, tok) for tok in _TOKEN.findall(value))


def merge_text(path: str, part: str, base: str, ours: str, theirs: str) -> str:
    """``git merge-file`` of one non-block part; a clean merge or :class:`MergeRefusedError`."""
    if ours == theirs or theirs == base:
        return ours
    if ours == base:
        return theirs
    with tempfile.TemporaryDirectory(prefix="conflict-autoresolve-") as scratch:
        files = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            file = Path(scratch) / name
            file.write_text(text, encoding="utf-8")
            files.append(str(file))
        proc = subprocess.run(["git", "merge-file", "-p", *files], capture_output=True, text=True, check=False)
    if proc.returncode < 0 or proc.returncode > 127:
        raise MergeRefusedError(
            f"{path}: `git merge-file` of the {part} failed ({proc.returncode}): {proc.stderr.strip()}")
    if proc.returncode != 0:
        raise MergeRefusedError(
            f"{path}: both sides changed the {part} (outside the keyed blocks) in overlapping lines")
    return proc.stdout


def _by_key(path: str, side: str, split: Split) -> dict[str, Block]:
    found: dict[str, Block] = {}
    for block in split.blocks:
        if block.key in found:
            raise MergeRefusedError(
                f"{path}: the {side} side carries key {block.key!r} twice; a keyed union cannot pick one")
        found[block.key] = block
    return found


def resolve_key(path: str, key: str, base: Block | None, ours: Block | None, theirs: Block | None) -> Block | None:
    """The three-way rule for ONE key; ``None`` means the key is absent from the result."""
    if ours == theirs:
        return ours
    if ours == base:
        return theirs
    if theirs == base:
        return ours
    shape = "added" if base is None else ("deleted" if ours is None or theirs is None else "edited")
    raise MergeRefusedError(
        f"{path}: key {key!r} was {shape} differently on both sides; that is a real conflict, the owner's")


@dataclass(frozen=True)
class Ordering:
    """How a PR-only block finds its place among main's."""

    order_key: Callable[[str], OrderKey | None]
    may_add: Callable[[str], bool]
    what: str


def _anchor_index(result: Sequence[Block], ours_order: Sequence[str], key: str) -> int:
    position = ours_order.index(key)
    for previous in reversed(ours_order[:position]):
        for index, block in enumerate(result):
            if block.key == previous:
                return index + 1
    return 0 if position == 0 and result else len(result)


def insert_index(result: Sequence[Block], ours_order: Sequence[str], key: str, ordering: Ordering) -> int:
    own = ordering.order_key(key)
    if own is None:
        return _anchor_index(result, ours_order, key)
    last_ordered = -1
    for index, block in enumerate(result):
        other = ordering.order_key(block.key)
        if other is None:
            continue
        if other > own:
            return index
        last_ordered = index
    return last_ordered + 1 if last_ordered >= 0 else _anchor_index(result, ours_order, key)


def union_blocks(path: str, base: Split, ours: Split, theirs: Split, ordering: Ordering) -> tuple[Block, ...]:
    """Main's blocks (resolved) in main's order, then each PR-only block at its ordered place."""
    b, o, t = _by_key(path, "base", base), _by_key(path, "PR", ours), _by_key(path, "main", theirs)
    result: list[Block] = []
    for block in theirs.blocks:
        kept = resolve_key(path, block.key, b.get(block.key), o.get(block.key), block)
        if kept is not None:
            result.append(kept)
    ours_order = [block.key for block in ours.blocks]
    for block in ours.blocks:
        if block.key in t:
            continue
        kept = resolve_key(path, block.key, b.get(block.key), block, None)
        if kept is None:
            continue
        if not ordering.may_add(block.key):
            raise MergeRefusedError(
                f"{path}: the PR adds {block.key!r}, which is not a {ordering.what}; the owner merges it")
        result.insert(insert_index(result, ours_order, block.key, ordering), kept)
    return tuple(result)


def expected_keys(base: Split, ours: Split, theirs: Split) -> set[str]:
    """The key set a correct union holds: what either side added, minus what either side deleted."""
    b = {block.key for block in base.blocks}
    o = {block.key for block in ours.blocks}
    t = {block.key for block in theirs.blocks}
    return (o & t) | (o - b) | (t - b)


def check_union(path: str, merged: Split, base: Split, ours: Split, theirs: Split) -> None:
    """The independent post-check every rule runs on its own rendered output, re-split from text."""
    keys = [block.key for block in merged.blocks]
    duplicated = sorted({key for key in keys if keys.count(key) > 1})
    if duplicated:
        raise MergeRefusedError(f"{path}: the merged file carries {duplicated} more than once")
    want = expected_keys(base, ours, theirs)
    missing, extra = sorted(want - set(keys)), sorted(set(keys) - want)
    if missing or extra:
        raise MergeRefusedError(f"{path}: the merged file dropped {missing} and/or invented {extra}; nothing is pushed")
    sides: dict[str, set[str]] = {}
    for block in (*ours.blocks, *theirs.blocks):
        sides.setdefault(block.key, set()).add(block.text.rstrip("\n"))
    for block in merged.blocks:
        if block.text.rstrip("\n") not in sides[block.key]:
            raise MergeRefusedError(f"{path}: block {block.key!r} differs from both sides' text after the merge")
