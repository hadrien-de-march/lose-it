"""Removal records of the Main CI coverage map: how a DELETED file leaves the effective map.

WHY. A fragment can only add, so when a source or a test file is deleted, the row
or the edge naming it stayed in the effective map, the stale check refused the
map, and every delta answered ``full`` until somebody hand-edited the base.

THE SHAPE. A record is ``<map without .json>.d/<writer name>.removed.json``, told
apart from a fragment by its NAME (``ci_coverage_impact_fragments.REMOVAL_SUFFIX``),
holding one JSON object with one or both fields, each a list of non-empty paths::

    {"__removed__": ["src/pkg/deleted.py"], "__removed_tests__": ["tests/test_deleted.py"]}

``__removed__`` names SOURCE keys (the donor's field): the whole row goes, and so
does its ``__unharvested__`` entry. ``__removed_tests__`` names TEST paths (the
donor's deleted-test prune, carried by a record because no writer here rewrites
another writer's file): the test leaves every row and ``__always_on__``.

WHAT IT CAN REMOVE: only a path ABSENT FROM THE GIT INDEX, after the same
``map_root`` / ``map_source_roots`` normalization the rows get, and a test entry
only when it is spelled like a test (``test_paths``). A tracked path, a reserved
key, an unsafe path, a test entry not spelled like a test or a malformed record
is REFUSED naming the record, so the selector answers ``full``. It can therefore
never take an edge away from a file that exists. A record naming an absent path
that nothing mentions is a no-op, as in the donor.

WHERE. ``ci_coverage_impact_map.load_map`` applies every record AFTER the base and
every additive fragment, so a removal always applies to what every earlier layer
said, and the result does not depend on the order of the records.

Guard test: tests/test_ci_coverage_impact_removals.py
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import ci_coverage_impact_fragments as fragments
import ci_coverage_impact_roots as roots
import main_ci_policy

REMOVED_KEY = "__removed__"
REMOVED_TESTS_KEY = "__removed_tests__"
FIELDS = (REMOVED_KEY, REMOVED_TESTS_KEY)
_RESERVED = frozenset({"__always_on__", "__unharvested__", *FIELDS})


@dataclass(frozen=True)
class Removals:
    """The normalized repo paths every honoured record removes."""

    sources: frozenset[str] = frozenset()
    tests: frozenset[str] = frozenset()


def read_removal(path: Path, rel: str) -> dict[str, list[str]]:
    """Parse one record, or raise :class:`fragments.FragmentRefused` naming ``rel``."""

    where = f"coverage map removal record '{rel}'"
    return _validated(fragments.load_json(path, where), where)


def _validated(data: object, where: str) -> dict[str, list[str]]:
    if not isinstance(data, dict) or not data or not set(data) <= set(FIELDS):
        raise fragments.FragmentRefused(
            f"{where} must be a JSON object with '{REMOVED_KEY}' and/or '{REMOVED_TESTS_KEY}' and nothing else"
        )
    out: dict[str, list[str]] = {}
    for field, value in data.items():
        if not isinstance(value, list) or not all(isinstance(entry, str) and entry for entry in value):
            raise fragments.FragmentRefused(f"{where} '{field}' must be a list of non-empty path strings")
        reserved = sorted(_RESERVED.intersection(value))
        if reserved:
            raise fragments.FragmentRefused(f"{where} '{field}' names the reserved key '{reserved[0]}'")
        out[field] = list(value)
    return out


def resolve(
    repo_root: Path,
    paths: Iterable[str],
    tracked: frozenset[str],
    *,
    map_root: str,
    source_roots: tuple[tuple[str, str], ...],
    test_paths: tuple[str, ...],
) -> Removals:
    """Every record of ``paths`` decided against the index: what it removes, or a refusal naming it."""

    sources: set[str] = set()
    tests: set[str] = set()
    for rel in paths:
        where = f"coverage map removal record '{rel}'"
        record = read_removal(repo_root / rel, rel)
        for entry in record.get(REMOVED_KEY, []):
            path = _normalized(where, entry, lambda e: roots.source_path(map_root, source_roots, e))
            sources.add(_absent(where, entry, path, tracked))
        for entry in record.get(REMOVED_TESTS_KEY, []):
            path = _normalized(where, entry, lambda e: roots.repo_path(map_root, e))
            if not main_ci_policy.selects(test_paths, path):
                raise fragments.FragmentRefused(f"{where} test entry '{entry}' is not spelled like a test")
            tests.add(_absent(where, entry, path, tracked))
    return Removals(frozenset(sources), frozenset(tests))


def _normalized(where: str, entry: str, normalize: Callable[[str], str]) -> str:
    try:
        return normalize(entry)
    except ValueError as exc:
        raise fragments.FragmentRefused(f"{where} entry '{entry}': {exc}") from exc


def _absent(where: str, entry: str, path: str, tracked: frozenset[str]) -> str:
    if path in tracked:
        raise fragments.FragmentRefused(
            f"{where} removes '{entry}', but '{path}' is TRACKED: a removal may only name a deleted file"
        )
    return path


def dumps_removal(record: dict[str, list[str]]) -> str:
    """The one spelling of a record: each non-empty field a sorted set."""

    return fragments.dumps({field: entries for field, entries in record.items() if entries})


def write_removal(
    repo_root: Path, map_rel: str, writer: str, sources: Sequence[str] = (), tests: Sequence[str] = ()
) -> Path:
    """Create or EXTEND ``writer``'s own removal record, under the write lock; returns its path.

    Whether a removal is honoured is decided on every READ (the file must then be
    absent from the index), never here.
    """

    path = repo_root / fragments.fragment_dir(map_rel) / fragments.removal_name(writer)
    rel = path.relative_to(repo_root).as_posix()
    wanted = {REMOVED_KEY: list(sources), REMOVED_TESTS_KEY: list(tests)}
    merged = _validated({field: entries for field, entries in wanted.items() if entries}, f"removal for '{rel}'")
    with fragments.write_lock(repo_root, map_rel):
        if path.is_file():
            for field, entries in read_removal(path, rel).items():
                merged[field] = [*entries, *merged.get(field, [])]
        fragments.atomic_write(path, dumps_removal(merged))
    return path
