#!/usr/bin/env python3
"""The fragment store of the Main CI coverage map: per-writer files beside the base.

WHY. The base map (``main_ci.coverage_impact.map``) is ONE committed file. Every
refresh edited it, so two refreshes on two branches collided textually even when
they touched disjoint rows (the donor measured 11 keys added on one side, 54 on
the other, an overlap of 0), and a hand-resolved conflict can drop measured
edges, which is a missed test. This is the ``changelog.d/`` shape applied to the
map: each writer owns ONE fragment file, so there is no shared edit point.

LAYOUT. Fragments live in ``<map without .json>.d/`` beside the base
(``tests/impact_coverage.json`` -> ``tests/impact_coverage.d/``). The directory is
DERIVED from the declared map, so a scratch map never reads another map's
fragments. They are enumerated from the git index (the tracked tree, the map
reader's own rule), as direct ``*.json`` children in sorted path order;
``README.md`` is allowed and ignored, and any other tracked entry is refused
by name rather than skipped, because a skipped fragment is a missed test.

SHAPE. A fragment is the base's shape without the required ``__always_on__``:
a JSON object mapping a source row to a list of test paths, with optional
``__always_on__`` and ``__unharvested__`` lists. ``ci_coverage_impact_map.load_map``
normalizes and merges them ADDITIVELY into the effective map; a fragment cannot
remove anything.

REMOVAL RECORDS share the directory under the second admitted suffix
:data:`REMOVAL_SUFFIX` (``<name>.removed.json``) and are told apart by NAME
only: :func:`fragment_name` never emits a dot, so no writer's fragment can be
named like one. :func:`fragment_paths` lists the additive fragments and
:func:`removal_paths` the records; ``ci_coverage_impact_removals`` reads them.

THE WRITE LOCK (:func:`write_lock`) serialises every WRITER of one map (this
module's :func:`write_fragment`, ``ci_coverage_impact_removals.write_removal``
and ``ci_coverage_impact_fold.fold``) on one host. Readers never take it.

NAMES. :func:`fragment_name` is ``<readable slug>-<16 hex of sha256(writer)>``.
The slug alone is not injective (``feat/foo`` and ``feat-foo`` both read
``feat-foo``); the digest over the RAW writer id is what keeps two writers apart.

Guard test: tests/test_ci_coverage_impact_fragments.py
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

SUFFIX = ".json"
REMOVAL_SUFFIX = ".removed.json"
README_NAME = "README.md"
#: Moves the lock file out of the temp directory (a test proving contention, a host whose temp is shared).
LOCK_DIR_ENV = "HSTACK_COVERAGE_MAP_LOCK_DIR"
_DIGEST_CHARS = 16
_SLUG_UNSAFE = re.compile(r"[^a-z0-9]+")


class FragmentRefused(Exception):
    """A fragment cannot be read or written; the message names the file."""


def fragment_dir(map_rel: str) -> str:
    """The repo-relative fragment directory that belongs to the map ``map_rel``."""

    if not map_rel.endswith(SUFFIX) or len(map_rel) == len(SUFFIX):
        raise FragmentRefused(f"coverage map '{map_rel}' must be a .json path to own a fragment directory")
    return map_rel[: -len(SUFFIX)] + ".d"


def fragment_paths(map_rel: str, tracked: Iterable[str]) -> list[str]:
    """Every tracked ADDITIVE fragment of ``map_rel``, sorted; a foreign tracked entry is refused by name."""

    return [path for path in _store_paths(map_rel, tracked) if not path.endswith(REMOVAL_SUFFIX)]


def removal_paths(map_rel: str, tracked: Iterable[str]) -> list[str]:
    """Every tracked removal record of ``map_rel`` (``*.removed.json``), sorted; foreign entries refused."""

    return [path for path in _store_paths(map_rel, tracked) if path.endswith(REMOVAL_SUFFIX)]


def _store_paths(map_rel: str, tracked: Iterable[str]) -> list[str]:
    prefix = fragment_dir(map_rel) + "/"
    found: list[str] = []
    for path in sorted(p for p in tracked if p.startswith(prefix)):
        name = path[len(prefix):]
        if name == README_NAME:
            continue
        if "/" in name or not name.endswith(SUFFIX) or name.startswith("."):
            raise FragmentRefused(
                f"'{path}' sits in the fragment directory '{prefix}' but is not a fragment "
                f"(a direct '<name>{SUFFIX}' child) — move it out or rename it"
            )
        found.append(path)
    return found


def _unique_object(where: str) -> Callable[[list[tuple[str, object]]], dict[str, object]]:
    def build(pairs: list[tuple[str, object]]) -> dict[str, object]:
        out: dict[str, object] = {}
        for key, value in pairs:
            if key in out:
                raise FragmentRefused(f"{where} repeats the key '{key}' — which row is meant is ambiguous")
            out[key] = value
        return out

    return build


def read_fragment(path: Path, rel: str) -> dict[str, list[str]]:
    """Parse one fragment file, or raise :class:`FragmentRefused` naming ``rel``."""

    where = f"coverage map fragment '{rel}'"
    return _validated(load_json(path, where), where)


def load_json(path: Path, where: str) -> object:
    """One store file as JSON, refusing a repeated key; any failure is :class:`FragmentRefused` naming ``where``."""

    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object(where))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FragmentRefused(f"{where} is unreadable: {exc}") from exc


def _validated(data: object, where: str) -> dict[str, list[str]]:
    if not isinstance(data, dict):
        raise FragmentRefused(f"{where} must be a JSON object; got {type(data).__name__}")
    out: dict[str, list[str]] = {}
    for key, value in data.items():
        if not isinstance(key, str) or not key:
            raise FragmentRefused(f"{where} has an empty key")
        if not isinstance(value, list) or not all(isinstance(test, str) and test for test in value):
            raise FragmentRefused(f"{where} row '{key}' must be a list of non-empty path strings")
        out[key] = list(value)
    return out


def _declared_rows(rows: Mapping[str, Sequence[str]]) -> dict[str, object]:
    """``rows`` in JSON shape: any declared sequence row (a tuple too) becomes a list.

    A bare string is a ``Sequence[str]`` as well, but never a row of paths: it stays
    a string, so :func:`_validated` refuses it instead of splitting it into letters.
    """

    return {
        key: list(tests) if isinstance(tests, Sequence) and not isinstance(tests, (str, bytes)) else tests
        for key, tests in rows.items()
    }


def fragment_name(writer: str) -> str:
    """The one file name ``writer`` owns: stable per writer, distinct across writers."""

    raw = writer.strip()
    slug = _SLUG_UNSAFE.sub("-", raw.lower()).strip("-")[:48].strip("-")
    if not slug:
        raise FragmentRefused(f"cannot name a fragment for writer {writer!r}: it has no letter or digit")
    return f"{slug}-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:_DIGEST_CHARS]}{SUFFIX}"


def removal_name(writer: str) -> str:
    """The one removal record ``writer`` owns: its fragment name with :data:`REMOVAL_SUFFIX`."""

    return fragment_name(writer)[: -len(SUFFIX)] + REMOVAL_SUFFIX


def dumps(rows: Mapping[str, Sequence[str]]) -> str:
    """The one spelling of a fragment: sorted keys, each row a sorted set."""

    return json.dumps({key: sorted(set(tests)) for key, tests in rows.items()}, indent=1, sort_keys=True) + "\n"


def lock_path(repo_root: Path, map_rel: str) -> Path:
    """The lock file of ONE map: keyed on the resolved base path, outside the repository.

    Outside, because the fragment directory is tracked: a lock file there would be a
    foreign entry every listing refuses. Keyed on the resolved path, so a scratch map
    never contends with (or is admitted beside) another checkout's fold.
    """

    key = hashlib.sha256(str((repo_root / map_rel).resolve()).encode("utf-8")).hexdigest()[:_DIGEST_CHARS]
    return Path(os.environ.get(LOCK_DIR_ENV) or tempfile.gettempdir()) / f"hstack-coverage-map-{key}.lock"


@contextmanager
def write_lock(repo_root: Path, map_rel: str) -> Iterator[Path]:
    """Hold EXCLUSIVE write access to one map's base and fragment directory (``fcntl.flock``).

    Advisory and per open file, so it serialises processes AND threads on one host.
    Not re-entrant: nothing here nests. Released on every exit path.
    """

    path = lock_path(repo_root, map_rel)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        raise FragmentRefused(f"cannot open the coverage-map write lock '{path}': {exc}") from exc
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
        except OSError as exc:
            raise FragmentRefused(f"cannot take the coverage-map write lock '{path}': {exc}") from exc
        try:
            yield path
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        os.close(handle)


def write_fragment(repo_root: Path, map_rel: str, writer: str, rows: Mapping[str, Sequence[str]]) -> Path:
    """Create or EXTEND ``writer``'s own fragment with ``rows``; returns its path.

    Extends rather than replaces, so a second run of one writer never drops what
    the first recorded. The file is replaced atomically, so a reader never sees a
    half-written fragment. It never opens another writer's file. Under
    :func:`write_lock`, so it never lands inside a fold that deletes what it read.
    """

    path = repo_root / fragment_dir(map_rel) / fragment_name(writer)
    rel = path.relative_to(repo_root).as_posix()
    merged = _validated(_declared_rows(rows), f"rows for '{rel}'")
    with write_lock(repo_root, map_rel):
        if path.is_file():
            for key, tests in read_fragment(path, rel).items():
                merged[key] = [*tests, *merged.get(key, [])]
        atomic_write(path, dumps(merged))
    return path


def atomic_write(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` through a temporary sibling and ``os.replace``: no reader sees half a file."""

    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
