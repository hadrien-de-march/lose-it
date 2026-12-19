#!/usr/bin/env python3
"""Read, validate and staleness-check the coverage map behind Main CI delta mode.

The MAP-READ third of the coverage selector (QTP port Prompt 7; the donor's
``ci_coverage_impact.py`` is split into this reader, the edge query in
``ci_coverage_impact.py`` and the unmapped-test ratchet). It runs inside a
consumer's CI job without the ``hstack`` package, so it re-reads the one knob it
needs, ``main_ci.coverage_impact``; ``hstack.main_ci_coverage_knobs`` owns the
schema and ``tests/test_ci_coverage_impact_map.py`` pins the two equal.

THE MAP is a JSON object the consumer harvests and commits::

    {
      "__always_on__":  ["tests/test_registry.py"],   # required; joined to every source delta
      "__unharvested__": ["src/pkg/new.py"],          # optional; rows that were INVENTED, not measured
      "src/pkg/a.py":   ["tests/test_a.py", ...]      # one row per source file
    }

Each row is the union of the tests whose EXECUTION touched the file and the
tests that directly import it (coverage cannot see an import-time-only module).

THE EFFECTIVE MAP is that base plus the tracked fragments of
``ci_coverage_impact_fragments`` (``<map without .json>.d/*.json``), combined in
sorted path order, additively, through the same row validation and path
normalization. Then every tracked REMOVAL RECORD (``*.removed.json``, see
``ci_coverage_impact_removals``) takes out the deleted sources and tests it names,
each only while its file is absent from the git index. With no fragment and no
record the effective map IS the base map. A malformed fragment or record, or a
removal naming a tracked file, is :class:`MapRefused` naming it, never skipped.

A STALE MAP IS REFUSED, loudly and named — never trusted (the donor's #8866: one
stale map on ``main`` turned six PRs red). Stale means any of: a tracked source
file with no row, a row for a file that is no longer tracked, or a row naming a
test file that is not tracked. Each answers :class:`MapRefused`, which the
selector turns into a FULL run; it can never shrink a selection.

The tracked tree comes from ``git ls-files -z`` (never a directory walk: the
donor measured 171 untracked entries on a shared checkout reading as live code,
#6951).

Guard test: tests/test_ci_coverage_impact_map.py
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import ci_coverage_impact_fragments as fragments  # noqa: E402
import ci_coverage_impact_removals as removals  # noqa: E402
import ci_coverage_impact_roots as roots  # noqa: E402
import main_ci_policy  # noqa: E402

ALWAYS_ON_KEY = "__always_on__"
UNHARVESTED_KEY = "__unharvested__"
#: Equal to ``hstack.main_ci_coverage_knobs.DEFAULT_TEST_PATHS``.
DEFAULT_TEST_PATHS: tuple[str, ...] = ("**/test_*.py", "**/*_test.py")
_KEY = "main_ci.coverage_impact"


class MapRefused(Exception):
    """The map cannot bound a delta; the message names the file and the cause."""


@dataclass(frozen=True)
class CoveragePolicy:
    """``main_ci.coverage_impact`` as the run-time selector needs it."""

    map: str
    source_paths: tuple[str, ...]
    test_paths: tuple[str, ...]
    hub_paths: tuple[str, ...]
    unmapped_baseline: str | None = None
    unmapped_baseline_sha256: str | None = None
    map_root: str = "."
    map_source_roots: tuple[tuple[str, str], ...] = ()
    db_candidate_impact: roots.DBCandidatePolicy | None = None


@dataclass(frozen=True)
class CoverageMap:
    """A validated map: source rows, the always-on set and the invented-row sidecar."""

    rows: dict[str, tuple[str, ...]]
    always_on: tuple[str, ...]
    unharvested: frozenset[str]


def load_coverage_policy(config_path: Path) -> CoveragePolicy | None:
    """The knob, or ``None`` when it is absent; a malformed one raises ``PolicyError``."""

    block = main_ci_policy._main_ci_block(config_path, main_ci_policy._read_mapping(config_path))
    if "coverage_impact" not in block:
        return None
    sub = block["coverage_impact"]
    if not isinstance(sub, dict) or not isinstance(sub.get("map"), str) or "source_paths" not in sub:
        raise main_ci_policy.PolicyError(
            f"{config_path}: `{_KEY}` must be a mapping with a string `map` and `source_paths`; got {sub!r}."
        )
    baseline, digest = _baseline(config_path, sub)
    return CoveragePolicy(
        map=sub["map"].strip(),
        source_paths=_patterns(config_path, sub, "source_paths", None, allow_empty=False),
        test_paths=_patterns(config_path, sub, "test_paths", list(DEFAULT_TEST_PATHS), allow_empty=False),
        hub_paths=_patterns(config_path, sub, "hub_paths", [], allow_empty=True),
        unmapped_baseline=baseline, unmapped_baseline_sha256=digest,
        map_root=roots.map_root(config_path, sub), map_source_roots=roots.map_source_roots(config_path, sub),
        db_candidate_impact=roots.db_candidate_impact(config_path, sub),
    )


def _patterns(
    config_path: Path, sub: dict[object, object], name: str, default: object, *, allow_empty: bool
) -> tuple[str, ...]:
    value = sub.get(name, default)
    return main_ci_policy._patterns(config_path, f"{_KEY}.{name}", value, allow_empty=allow_empty)


def _string_list(value: object, where: str, root: str = ".") -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(entry, str) and entry for entry in value):
        raise MapRefused(f"{where} must be a list of non-empty path strings; got {type(value).__name__}")
    try:
        return tuple(roots.repo_path(root, entry) for entry in value)
    except ValueError as exc:
        raise MapRefused(f"{where}: {exc}") from exc


def _unique_keys(map_rel: str) -> Callable[[list[tuple[str, object]]], dict[str, object]]:
    """A JSON object hook refusing a repeated key: ``json`` would keep the LAST and drop a row's tests."""

    def build(pairs: list[tuple[str, object]]) -> dict[str, object]:
        out: dict[str, object] = {}
        for key, value in pairs:
            if key in out:
                raise MapRefused(f"coverage map '{map_rel}' repeats the key '{key}' — which row is meant is ambiguous")
            out[key] = value
        return out

    return build


def load_map(repo_root: Path, policy: CoveragePolicy, tracked: frozenset[str] | None = None) -> CoverageMap:
    """The EFFECTIVE map (base plus fragments), or raise :class:`MapRefused` naming what is wrong.

    ``tracked`` is the git index listing; ``None`` lists it here.
    """

    cmap = _load_base(repo_root, policy)
    listing = tracked_files(repo_root) if tracked is None else tracked
    try:
        for rel in fragments.fragment_paths(policy.map, listing):
            cmap = _with_fragment(cmap, _load_fragment(repo_root, policy, rel))
        gone = removals.resolve(
            repo_root, fragments.removal_paths(policy.map, listing), listing, map_root=policy.map_root,
            source_roots=policy.map_source_roots, test_paths=policy.test_paths,
        )
    except fragments.FragmentRefused as exc:
        raise MapRefused(str(exc)) from exc
    return _without(cmap, gone)


def _load_base(repo_root: Path, policy: CoveragePolicy) -> CoverageMap:
    path = repo_root / policy.map
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys(policy.map))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MapRefused(f"coverage map '{policy.map}' is unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise MapRefused(f"coverage map '{policy.map}' must be a JSON object; got {type(data).__name__}")
    if ALWAYS_ON_KEY not in data:
        raise MapRefused(f"coverage map '{policy.map}' is malformed: it has no '{ALWAYS_ON_KEY}' key")
    rows = _source_rows(data, policy)
    return CoverageMap(
        rows=rows,
        always_on=_string_list(data[ALWAYS_ON_KEY], f"coverage map '{policy.map}' '{ALWAYS_ON_KEY}'", policy.map_root),
        unharvested=frozenset(
            _unharvested(data.get(UNHARVESTED_KEY, []), policy)
        ),
    )


def _load_fragment(repo_root: Path, policy: CoveragePolicy, rel: str) -> CoverageMap:
    """One fragment, read by the store and normalized by the base's own row parsers."""

    data = fragments.read_fragment(repo_root / rel, rel)
    label = f"coverage map fragment '{rel}'"
    return CoverageMap(
        rows=_source_rows(data, policy, label),
        always_on=_string_list(data.get(ALWAYS_ON_KEY, []), f"{label} '{ALWAYS_ON_KEY}'", policy.map_root),
        unharvested=frozenset(_unharvested(data.get(UNHARVESTED_KEY, []), policy, label)),
    )


def _union(first: tuple[str, ...], second: tuple[str, ...]) -> tuple[str, ...]:
    """``first`` then the paths of ``second`` it lacks, each once, in order."""

    return tuple(dict.fromkeys((*first, *second)))


def _with_fragment(cmap: CoverageMap, fragment: CoverageMap) -> CoverageMap:
    """``cmap`` plus one fragment, additively; a row the fragment does not name is untouched."""

    rows = dict(cmap.rows)
    for key, tests in fragment.rows.items():
        rows[key] = _union(rows.get(key, ()), tests)
    return CoverageMap(
        rows=rows,
        always_on=_union(cmap.always_on, fragment.always_on) if fragment.always_on else cmap.always_on,
        unharvested=cmap.unharvested | fragment.unharvested,
    )


def _without(cmap: CoverageMap, gone: removals.Removals) -> CoverageMap:
    """``cmap`` minus the deleted sources (row and unharvested entry) and tests (every row, always-on)."""

    if not (gone.sources or gone.tests):
        return cmap
    return CoverageMap(
        rows={key: tuple(t for t in tests if t not in gone.tests) for key, tests in cmap.rows.items()
              if key not in gone.sources},
        always_on=tuple(test for test in cmap.always_on if test not in gone.tests),
        unharvested=cmap.unharvested - gone.sources,
    )


def _source_rows(data: dict[str, object], policy: CoveragePolicy, label: str = "") -> dict[str, tuple[str, ...]]:
    label = label or f"coverage map '{policy.map}'"
    rows: dict[str, tuple[str, ...]] = {}
    for key, value in data.items():
        if key in (ALWAYS_ON_KEY, UNHARVESTED_KEY):
            continue
        try:
            normalized = roots.source_path(policy.map_root, policy.map_source_roots, key)
        except ValueError as exc:
            raise MapRefused(f"{label} row '{key}': {exc}") from exc
        if normalized in rows:
            raise MapRefused(f"{label} repeats normalized source '{normalized}'")
        rows[normalized] = _string_list(value, f"{label} row '{key}'", policy.map_root)
    return rows


def tracked_files(repo_root: Path) -> frozenset[str]:
    """Every tracked path, from the git index; an unreadable index raises :class:`MapRefused`."""

    try:
        done = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "-z"], capture_output=True, check=False, timeout=120
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MapRefused(f"cannot list the tracked tree under '{repo_root}': {exc!r}") from exc
    if done.returncode != 0:
        stderr = done.stderr.decode("utf-8", "replace").strip()
        raise MapRefused(f"`git ls-files` exited {done.returncode} under '{repo_root}': {stderr}")
    return frozenset(main_ci_policy.read_paths(done.stdout, nul=True))


def is_source(policy: CoveragePolicy, path: str) -> bool:
    return main_ci_policy.selects(policy.source_paths, path)


def stale_problems(policy: CoveragePolicy, cmap: CoverageMap, tracked: frozenset[str]) -> list[str]:
    """Every way the map disagrees with the tracked tree; empty means fresh."""

    sources = {path for path in tracked if is_source(policy, path)}
    problems = [f"source '{path}' has no row" for path in sorted(sources - cmap.rows.keys())]
    ghosts = sorted(cmap.rows.keys() - sources)
    problems += [f"row '{path}' names a file that is not a tracked source" for path in ghosts]
    named = {test for tests in cmap.rows.values() for test in tests} | set(cmap.always_on)
    problems += [f"test '{test}' is named by the map but not tracked" for test in sorted(named - tracked)]
    return problems


def refuse_if_stale(policy: CoveragePolicy, cmap: CoverageMap, tracked: frozenset[str], limit: int = 5) -> None:
    """Raise :class:`MapRefused` listing the first ``limit`` problems of a stale map."""

    problems = stale_problems(policy, cmap, tracked)
    if problems:
        shown = "; ".join(problems[:limit]) + (f"; ... {len(problems) - limit} more" if len(problems) > limit else "")
        raise MapRefused(
            f"STALE coverage map '{policy.map}' REFUSED ({len(problems)} problem(s): {shown}) — re-harvest "
            "the map and commit it in the PR that adds, renames or deletes the file"
        )


def read_fresh_map(repo_root: Path, policy: CoveragePolicy) -> tuple[CoverageMap, frozenset[str]]:
    """Load the map and prove it fresh against the tracked tree, or raise :class:`MapRefused`."""

    tracked = tracked_files(repo_root)
    cmap = load_map(repo_root, policy, tracked)
    refuse_if_stale(policy, cmap, tracked)
    return cmap, tracked


def main(argv: Sequence[str] | None = None) -> int:
    """``--check``: exit 0 when the map is fresh, 1 when refused, 2 on a policy error."""

    import argparse

    parser = argparse.ArgumentParser(description="Check the Main CI coverage map is fresh.")
    parser.add_argument("--repo-root", default=".", help="the checkout root")
    parser.add_argument("--config", default=None, help="the .hstack.yaml (default: <repo-root>/.hstack.yaml)")
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root)
    try:
        policy = load_coverage_policy(Path(args.config) if args.config else repo_root / ".hstack.yaml")
    except main_ci_policy.PolicyError as exc:
        print(f"ci_coverage_impact_map: {exc}", file=sys.stderr)
        return main_ci_policy.EXIT_POLICY_ERROR
    if policy is None:
        print(f"ci_coverage_impact_map: `{_KEY}` is not configured — nothing to check")
        return 0
    try:
        read_fresh_map(repo_root, policy)
    except MapRefused as exc:
        print(f"ci_coverage_impact_map: {exc}", file=sys.stderr)
        return 1
    print(f"ci_coverage_impact_map: '{policy.map}' is fresh")
    return 0



def _baseline(config: Path, sub: dict[object, object]) -> tuple[str | None, str | None]:
    names = ("unmapped_baseline", "unmapped_baseline_sha256")
    if not any(name in sub for name in names):
        return None, None
    baseline, digest = sub.get(names[0]), sub.get(names[1])
    valid_path = isinstance(baseline, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.txt", baseline.strip())
    valid_digest = isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest.strip())
    if not valid_path or not valid_digest or ".." in str(baseline).split("/"):
        raise main_ci_policy.PolicyError(
            f"{config}: main_ci.coverage_impact needs paired repo-relative .txt unmapped_baseline "
            "and lowercase 64-character unmapped_baseline_sha256"
        )
    return str(baseline).strip(), str(digest).strip()


def _unharvested(value: object, policy: CoveragePolicy, label: str = "") -> tuple[str, ...]:
    label = label or f"coverage map '{policy.map}'"
    if not isinstance(value, list) or not all(isinstance(path, str) and path for path in value):
        raise MapRefused(f"{label} '{UNHARVESTED_KEY}' must be a list of path strings")
    try:
        return tuple(roots.source_path(policy.map_root, policy.map_source_roots, path) for path in value)
    except ValueError as exc:
        raise MapRefused(f"{label} '{UNHARVESTED_KEY}': {exc}") from exc


if __name__ == "__main__":
    raise SystemExit(main())
