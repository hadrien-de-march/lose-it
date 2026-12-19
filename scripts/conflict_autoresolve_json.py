"""The ``json-list-map`` rule of ``conflict_autoresolve``: a JSON object of key -> list of strings (a fragment).

Ported from lose-it ``scripts/conflict_autoresolve_json.py`` (origin/main d793aac), where it merges the
test-impact coverage fragments its writer spells ``json.dumps(..., indent=0, sort_keys=True) + "\\n"``. Both sides
may add keys and add items to a key's list. The merge is three-way per key AND per list item: an item either side
added is kept, an item one side removed (and the other left alone) is dropped. A key one side deleted while the
other changed it refuses. The result is written in that spelling with each list sorted: every reader parses JSON,
so the spelling carries no meaning.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from conflict_autoresolve_blocks import MergeRefusedError

Fragment = dict[str, list[str]]


def canonical(fragment: Fragment) -> str:
    return json.dumps(fragment, indent=0, sort_keys=True) + "\n"


def parse_fragment(path: str, side: str, text: str) -> Fragment:
    try:
        payload: object = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MergeRefusedError(f"{path}: the {side} side is not JSON ({exc})") from exc
    if not isinstance(payload, dict):
        raise MergeRefusedError(f"{path}: the {side} side is not a JSON object")
    fragment: Fragment = {}
    for key, value in payload.items():
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise MergeRefusedError(f"{path}: the {side} side maps {key!r} to something other than a list of strings")
        fragment[str(key)] = [str(item) for item in value]
    return fragment


def _merge_list(path: str, key: str, base: list[str], ours: list[str], theirs: list[str]) -> list[str]:
    for side, items in (("PR", ours), ("main", theirs)):
        if len(set(items)) != len(items):
            raise MergeRefusedError(f"{path}: the {side} side lists an item twice under {key!r}")
    b, o, t = set(base), set(ours), set(theirs)
    kept = (o & t) | (o - b) | (t - b)
    return sorted(kept)


def _merge_key(path: str, key: str, base: Fragment, ours: Fragment, theirs: Fragment) -> list[str] | None:
    b, o, t = base.get(key), ours.get(key), theirs.get(key)
    if o is None and t is None:
        return None
    if o is None or t is None:
        present = o if t is None else t
        if b is None or present == b:
            return present if b is None else None
        raise MergeRefusedError(f"{path}: key {key!r} was deleted on one side and changed on the other")
    return _merge_list(path, key, b or [], o, t)


@dataclass(frozen=True)
class JsonFragmentRule:
    name: str = "json-list-map"

    def describe(self) -> str:
        return ("three-way union per key and per list item (adds kept, one-sided removals honoured), lists "
                "sorted, written with indent=0 and sorted keys; validator: it re-reads as a key -> list-of-strings map")

    def resolve(self, path: str, base: str | None, ours: str, theirs: str) -> str:
        b = {} if base is None else parse_fragment(path, "base", base)
        o, t = parse_fragment(path, "PR", ours), parse_fragment(path, "main", theirs)
        merged: Fragment = {}
        for key in sorted(set(b) | set(o) | set(t)):
            value = _merge_key(path, key, b, o, t)
            if value is not None:
                merged[key] = value
        text = canonical(merged)
        if parse_fragment(path, "merged", text) != merged:
            raise MergeRefusedError(f"{path}: the merged fragment does not re-read as written")
        return text
