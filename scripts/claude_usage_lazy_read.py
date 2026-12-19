"""THE lazy read of an ``inert_json`` record (hstack#4565): a number stays its text (``RawNumber``) until it is READ,
and every way of reading a container (``ReadObject``, ``ReadList``) goes through ONE checked accessor, so no inert
value leaves a container unchecked, while the values nobody reads are never judged."""

from __future__ import annotations

import operator
import sys
from collections.abc import Callable, ItemsView, Iterable, Iterator, KeysView, ValuesView
from typing import NoReturn, SupportsIndex

from claude_usage_burn_fields import MalformedRead
from claude_usage_burn_model import JsonObject, bounded_repr
from claude_usage_json_prefix import DUPLICATE, NonJson, marker_problem, number_problem, safe_text


class Duplicated(NonJson):
    """A key given more than once in one object, with EVERY value it was given, in order (``values``); still a
    ``NonJson`` marker for every other use."""

    __slots__ = ("values",)

    def __init__(self, *values: object) -> None:
        super().__init__(DUPLICATE.name, DUPLICATE.problem)
        self.values: list[object] = list(values)  # the decoder appends each further repeat: linear


class RawNumber:
    """A JSON number of a label source kept as its TEXT: nothing converts it, so no exponent or digit count can raise
    while a file's ``sessionId`` is looked up."""

    __slots__ = ("text",)

    def __init__(self, text: str) -> None:
        self.text = text

    def __repr__(self) -> str:  # the number as JSON wrote it, so a diagnostic reads as for a decoded number
        return self.text


def check_number(number: RawNumber, path: str) -> None:
    """A ValueError naming ``path`` when ``number`` cannot be represented (``number_problem``, the one range check)."""
    problem = number_problem(number.text)
    if problem is not None:
        shown = "" if number.text.lstrip("-").isdigit() else f" {bounded_repr(number)}"
        raise ValueError(f"{path}{shown} {problem}")


def strict_value(value: object, path: str) -> object:
    """ONE part of an ``inert_json`` record decoded strictly: the FIRST ``NonJson`` marker or unrepresentable number
    in document order, whichever its kind, is a ValueError naming its path."""
    return _converted(value, path)


def read_value(value: object, path: str) -> object:
    """``value`` as an extractor READS it at ``path``: a container stays lazy (``ReadObject``, ``ReadList``); anything
    else is ``strict_value``, its refusal a ``MalformedRead``."""
    if isinstance(value, dict):
        return ReadObject(value, path)
    if isinstance(value, list):
        return ReadList(value, path)
    try:
        return strict_value(value, path)
    except ValueError as exc:  # a marker (its message names the path), or an integer over the digit limit
        raise MalformedRead(str(exc) if path in str(exc) else f"{path}: {exc}") from exc


def _converted(value: object, path: str) -> object:
    """``value`` with every marker refused and every ``RawNumber`` range-checked (``check_number``) then converted,
    in ONE walk in document order; the nesting is already bounded by ``inert_json``."""
    if isinstance(value, Duplicated):  # its first value, earlier in the document, is judged first (ea2bcab38)
        _converted(value.values[0], path)
    if isinstance(value, NonJson):
        raise ValueError(marker_problem(value, path))
    if isinstance(value, RawNumber):
        check_number(value, path)
        text = value.text
        return float(text) if any(ch in text for ch in ".eE") else int(text)
    if isinstance(value, dict):
        return {key: _converted(child, f"{path}.{safe_text(key)}") for key, child in value.items()}
    if isinstance(value, list):
        return [_converted(child, f"{path}[{index}]") for index, child in enumerate(value)]
    return value


def _refuse_write(name: str) -> object:
    def refuse(self: ReadObject | ReadList, *args: object, **kwargs: object) -> NoReturn:
        raise TypeError(f"{self.path} is read as written: {name} cannot change it")
    return refuse


def _same(item: object, value: object) -> bool:
    return item is value or item == value


class ReadObject(dict[str, object]):
    """THE accessor every transcript extractor reads through: a value is judged only when READ. Still a ``dict`` for
    every ``isinstance`` check, but read-only, and EVERY dict method that yields or compares a value reads it through
    ``__getitem__`` (``WRITES`` refuse; ``test_every_container_method_is_checked`` walks ``dir(dict)``)."""

    __slots__ = ("path",)
    WRITES = ("__setitem__", "__delitem__", "__ior__", "clear", "pop", "popitem", "setdefault", "update")

    def __init__(self, raw: JsonObject, path: str) -> None:
        super().__init__(raw)  # the shallow copy converts nothing: an unread value is never judged
        self.path = path

    def __getitem__(self, key: str) -> object:
        where = f"{self.path}.{safe_text(key) if isinstance(key, str) else bounded_repr(key)}"
        if key not in self:  # still a KeyError, naming the path
            raise KeyError(f"{where} is absent")
        return read_value(dict.__getitem__(self, key), where)

    def get(self, key: str, default: object = None) -> object:
        return self[key] if key in self else default

    def __iter__(self) -> Iterator[str]:  # an override keeps dict(view) and {**view} off C's raw-copy fast path
        return dict.__iter__(self)

    def keys(self) -> KeysView[str]:  # type: ignore[override]
        return KeysView(self)  # a view over the checked mapping, as values() and items() are

    def values(self) -> ValuesView[object]:  # type: ignore[override]
        return ValuesView(self)

    def items(self) -> ItemsView[str, object]:  # type: ignore[override]
        return ItemsView(self)

    def copy(self) -> dict[str, object]:
        return dict(self.items())

    def __or__(self, other: object) -> dict[str, object]:  # type: ignore[override]
        # Each key reads only its WINNING value, the right operand's when it has the key (review of 7f7ffe8d5).
        if not isinstance(other, dict):
            return NotImplemented
        return {key: other[key] if key in other else self[key] for key in [*self.keys(), *other.keys()]}

    def __ror__(self, other: object) -> dict[str, object]:  # type: ignore[override]
        if not isinstance(other, dict):
            return NotImplemented
        return {key: self[key] if key in self else other[key] for key in [*other.keys(), *self.keys()]}

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, dict):
            return NotImplemented
        return len(self) == len(other) and all(key in other and _same(self[key], other[key]) for key in self)

    def __ne__(self, other: object) -> bool:
        equal = self.__eq__(other)
        return equal if equal is NotImplemented else not equal

    def __reduce__(self) -> tuple[type, tuple[dict[str, object]]]:
        return dict, (self.copy(),)

    def __reduce_ex__(self, protocol: SupportsIndex) -> tuple[type, tuple[dict[str, object]]]:
        return self.__reduce__()


class ReadList(list[object]):
    """A list of an ``inert_json`` record read as ``ReadObject`` reads: each item judged as it is READ, by any list
    method (indexing, slicing, iteration, search, comparison, copy); ``WRITES`` refuse."""

    __slots__ = ("path",)
    WRITES = ("__setitem__", "__delitem__", "__iadd__", "__imul__", "append", "clear", "extend", "insert", "pop",
              "remove", "reverse", "sort")

    def __init__(self, raw: list[object], path: str) -> None:
        super().__init__(raw)
        self.path = path

    def __getitem__(self, index: SupportsIndex | slice[object, object, object]) -> object:  # type: ignore[override]
        if isinstance(index, slice):
            return [self[at] for at in range(*index.indices(len(self)))]
        at = operator.index(index)  # a TypeError exactly as a list raises it
        if not -len(self) <= at < len(self):  # still an IndexError, naming the path
            raise IndexError(f"{self.path}[{at}] is out of range ({len(self)} items)")
        at += len(self) if at < 0 else 0
        return read_value(list.__getitem__(self, at), f"{self.path}[{at}]")

    def __iter__(self) -> Iterator[object]:
        return (read_value(item, f"{self.path}[{index}]") for index, item in enumerate(list.__iter__(self)))

    def __reversed__(self) -> Iterator[object]:
        return (self[at] for at in reversed(range(len(self))))

    def __contains__(self, value: object) -> bool:
        return any(_same(item, value) for item in self)

    def index(self, value: object, start: SupportsIndex = 0, stop: SupportsIndex = sys.maxsize) -> int:
        for at in range(*slice(start, stop).indices(len(self))):
            if _same(self[at], value):
                return at
        raise ValueError(f"{bounded_repr(value)} is not in {self.path}")

    def count(self, value: object) -> int:
        return sum(1 for item in self if _same(item, value))

    def copy(self) -> list[object]:
        return list(self)

    def __add__(self, other: object) -> list[object]:
        return list(self) + list(other) if isinstance(other, list) else NotImplemented

    def __radd__(self, other: object) -> list[object]:
        return list(other) + list(self) if isinstance(other, list) else NotImplemented

    def __mul__(self, times: SupportsIndex) -> list[object]:
        count = operator.index(times)  # a TypeError exactly as a list raises it
        return [] if count <= 0 else list(self) * count  # an empty repetition reads nothing (review of ea2bcab38)

    __rmul__ = __mul__

    def __reduce__(self) -> tuple[type, tuple[list[object]]]:
        return list, (list(self),)

    def __reduce_ex__(self, protocol: SupportsIndex) -> tuple[type, tuple[list[object]]]:
        return self.__reduce__()


def _compared(op: Callable[[list[object], list[object]], bool]) -> Callable[[ReadList, object], bool]:
    """A comparison of ``ReadList`` against a list, as list compares, judging only the items it reads: equal lengths
    first for == and !=, then item by item through the checked index up to the first unequal pair, which decides;
    else the lengths (review of 3f1369b6e: ``list()`` read both in full, so ``[1, 1e400] < [2, 0]`` raised)."""
    def compare(self: ReadList, other: object) -> bool:
        if not isinstance(other, list):
            return NotImplemented
        if op in (operator.eq, operator.ne) and len(self) != len(other):
            return op is operator.ne
        for at in range(min(len(self), len(other))):
            mine, theirs = self[at], other[at]
            if not _same(mine, theirs):  # == and != are answered by the mismatch itself: no second, deep compare
                return op is operator.ne if op in (operator.eq, operator.ne) else op(mine, theirs)
        return op(len(self), len(other))
    return compare


def _install(cls: type, names: Iterable[str], make: Callable[[str], object]) -> None:
    for name in names:
        setattr(cls, name, make(name))


_install(ReadObject, ReadObject.WRITES, _refuse_write)
_install(ReadList, ReadList.WRITES, _refuse_write)
_COMPARISONS = {"__eq__": operator.eq, "__ne__": operator.ne, "__lt__": operator.lt, "__le__": operator.le,
                "__gt__": operator.gt, "__ge__": operator.ge}
_install(ReadList, _COMPARISONS, lambda name: _compared(_COMPARISONS[name]))
