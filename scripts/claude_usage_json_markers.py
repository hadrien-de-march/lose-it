"""THE markers of a strict JSON read (hstack#4565): ``NonJson`` stands where a constant, a duplicated key or a
refused number was, ``refuse_non_json`` names the first one by its field path, and ``safe_text`` is how a read
text is shown. Split from ``claude_usage_json_prefix`` (which re-exports every name) under the 400-line cap.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable


def safe_text(text: str, limit: int = 80) -> str:
    """THE operator-facing form of a text read from a file: unchanged when printable, else its ``ascii()`` escape
    (a strict UTF-8 stdout never raises); cut to ``limit`` characters, ending in a digest of the whole."""
    shown = text if text.isprintable() else ascii(text)
    return shown if len(shown) <= limit else f"{shown[:limit - 12]}...#{hashlib.sha256(shown.encode()).hexdigest()[:8]}"


class NonJson:
    """A ``NaN``, ``Infinity`` or ``-Infinity`` in the snapshot, or a DUPLICATED key: a MARKER where it occurs, so
    ``refuse_non_json`` refuses only the slot (or record) holding it, by path."""

    __slots__ = ("name", "problem")

    def __init__(self, name: str, problem: str = "is not JSON (NaN and Infinity are refused)") -> None:
        self.name, self.problem = name, problem

    def __repr__(self) -> str:
        return self.name


#: A key given twice in one object (JSON leaves which value wins undefined): its value becomes this marker.
DUPLICATE = NonJson("", "is a duplicate key (JSON leaves which value wins undefined)")


def pairs_hook(found: list[str]) -> Callable[[list[tuple[str, object]]], dict[str, object]]:
    """An ``object_pairs_hook`` that marks a duplicated key's value ``DUPLICATE`` and notes the key in ``found``. The
    marker stands where the key REPEATS, after every key between the two, so the first refusal is the first in
    document order (review of 3f1369b6e: ``{"a":0,"b":NaN,"a":1}`` named ``a`` before ``b``); a first value that holds
    a marker itself keeps its place, its own refusal coming before the repeat."""
    def hook(pairs: list[tuple[str, object]]) -> dict[str, object]:
        built: dict[str, object] = {}
        for key, value in pairs:
            if key in built:
                found.append(key)
                if first_non_json(built[key], "") is not None:
                    continue
                del built[key]
                value = DUPLICATE
            built[key] = value
        return built
    return hook


def marker_problem(marker: NonJson, path: str) -> str:
    """THE diagnostic of a ``NonJson`` marker found at ``path``: the path, the value as written, the problem."""
    return " ".join(part for part in (path, marker.name, marker.problem) if part)


def refuse_non_json(value: object, where: str) -> None:
    """A ValueError naming the first ``NonJson`` marker anywhere in ``value`` by its field path and problem
    (``first_non_json``), so a slot is refused whole, whichever of its fields holds it."""
    if (problem := first_non_json(value, where)) is not None:
        raise ValueError(problem)


def first_non_json(value: object, where: str) -> str | None:
    """The diagnostic of the first ``NonJson`` marker anywhere in ``value`` (iterative: any nesting depth), in
    document order, by its field path and problem; None when it holds none."""
    stack: list[tuple[object, str]] = [(value, where)]
    while stack:
        item, path = stack.pop()
        if isinstance(item, NonJson):
            return marker_problem(item, path)
        if isinstance(item, dict):
            stack.extend((child, f"{path}.{safe_text(key)}") for key, child in reversed(list(item.items())))
        elif isinstance(item, list):
            stack.extend((child, f"{path}[{index}]") for index, child in reversed(list(enumerate(item))))
    return None
