#!/usr/bin/env python3
"""Coverage-based fine test selection for Main CI DELTA mode (QTP port Prompt 7).

``main_ci_mode_select.py`` hands a provable ``<stamp>..HEAD`` range to
:func:`select` (its ``_delegate_delta``). Before this module existed that import
failed and every delta failed open to ``full``; with ``main_ci.coverage_impact``
ABSENT (the default) :func:`select` still answers ``full`` for every range, so a
consumer that sets nothing sees no change.

WHY COVERAGE (the donor's measurement): the reverse-import closure
(``ci_test_impact.py``) is sound but coarse. In the donor a one-line fix to a
deeply-coupled module was transitively imported by ~635 of 1,269 test files while
~5 tests executed it. A per-file coverage map — for each source file, the tests
whose execution touched it plus its direct importers — selects those few.

SOUNDNESS. This is a DELTA selector; the full run is the backstop. Every doubt
answers ``full``, loudly and named, never a smaller set:

* the map is missing, unreadable, malformed or STALE (``ci_coverage_impact_map``);
* a changed source is a declared hub, has no row (new, renamed or deleted), or
  its row is UNHARVESTED — invented by a tool, not measured, so an empty row
  there means "unknown", not "needs no tests" (the donor's #6820);
* a changed path is neither docs-inert, a test file nor a mapped source
  (the policy file, the map itself, a workflow, a non-Python asset, ...).

A changed test file selects itself and the tests that import it, directly or
through a helper; a deleted one selects the tests that still import it. When a
``conftest.py`` imports it the range is full: pytest loads that file for tests
that import nothing. A source change also selects the map's ``__always_on__`` set. The residual gap is the
donor's: a module-level constant consumed at import by a test that neither runs
a line of the module nor imports it directly. The full run catches it.

OUTPUT (``select``): ``(mode, unit_tests, db_candidate_tests, log)``.
``unit_tests`` uses coverage edges. With ``db_candidate_impact`` declared,
``db_candidate_tests`` adds the sound reverse-import closure, changed tests and
coverage guards. Without that declaration it remains empty.

CLI::

    python3 scripts/ci_coverage_impact.py --repo-root . --changed src/pkg/a.py [...]

stdout: the selected test paths one per line, or the single token ``FULL``.

Guard test: tests/test_ci_coverage_impact.py
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import ci_coverage_impact_db as db_impact  # noqa: E402
import ci_coverage_impact_map as covmap  # noqa: E402
import ci_coverage_impact_ratchet as ratchet  # noqa: E402
import ci_test_importers as importers  # noqa: E402
import main_ci_policy  # noqa: E402

FULL_SENTINEL = "FULL"
#: pytest loads the first for every test below it, Python the second for every module of its package.
RUN_UNNAMED = frozenset({"conftest.py", "__init__.py"})
#: ``(mode, unit_tests, db_candidate_tests, log_lines)``, the mode selector's contract.
Selection = tuple[str, list[str], list[str], list[str]]


class _Full(Exception):
    """One changed path cannot be bounded; the message names it."""


def _config_path(repo_root: Path) -> Path:
    raw = os.environ.get(main_ci_policy.CONFIG_ENV, "")
    return Path(raw).expanduser() if raw else repo_root / ".hstack.yaml"


def _full(log: list[str], why: str) -> Selection:
    return "full", [], [], [*log, f"mode=full: {why} — fail-open to full"]


def _tests_for(
    path: str,
    policy: covmap.CoveragePolicy,
    docs: main_ci_policy.MainCIPolicy,
    cmap: covmap.CoverageMap,
    tracked: frozenset[str],
) -> tuple[str, ...]:
    """The tests one changed path selects, or :class:`_Full` naming why it cannot be bounded."""

    # Hubs FIRST: a declared hub is full even when it is also a test or an inert doc.
    if main_ci_policy.selects(policy.hub_paths, path):
        raise _Full(f"coupling hub '{path}' (main_ci.coverage_impact.hub_paths)")
    if main_ci_policy.is_docs_inert(docs, path):
        return ()
    if main_ci_policy.selects(policy.test_paths, path):
        return (path,) if path in tracked else ()
    if not covmap.is_source(policy, path):
        raise _Full(f"'{path}' is not docs-inert, a test or a mapped source — its blast radius is unknown")
    if path not in cmap.rows:
        raise _Full(f"source '{path}' has no coverage row (deleted or renamed away)")
    if path in cmap.unharvested:
        raise _Full(f"source '{path}' is UNHARVESTED — its row was invented, not measured")
    return cmap.rows[path] + cmap.always_on


def _borrowers(
    root: Path, policy: covmap.CoveragePolicy, changed: Sequence[str], tracked: frozenset[str],
) -> set[str]:
    """The tests that import a changed or deleted test file, or :class:`_Full` when they cannot be named."""

    lent = [path for path in changed if main_ci_policy.selects(policy.test_paths, path)]
    readers = [path for path in tracked if path.endswith(".py") and not covmap.is_source(policy, path)]
    try:
        reached = importers.borrowers_of(root, readers, lent)
    except OSError as exc:
        raise _Full(f"the importers of a changed test file cannot be read ({exc})") from exc
    for path in sorted(reached):
        if PurePosixPath(path).name in RUN_UNNAMED:
            raise _Full(f"'{path}' imports a changed test file, and it runs for tests that do not import it")
    return {path for path in reached if main_ci_policy.selects(policy.test_paths, path)}


def _policies(config_path: Path, root: Path) -> tuple[covmap.CoveragePolicy | None, main_ci_policy.MainCIPolicy]:
    docs = main_ci_policy.with_read_documents(main_ci_policy.load_policy(config_path), root)
    return covmap.load_coverage_policy(config_path), docs


def select(repo_root: Path, changed: Sequence[str], config_path: Path | None = None) -> Selection:
    """Return ``(mode, unit_tests, db_candidate_tests, log)``; ``mode`` is ``delta`` or ``full``. Never raises."""

    log: list[str] = []
    try:
        policy, docs = _policies(config_path or _config_path(repo_root), repo_root)
    except main_ci_policy.PolicyError as exc:
        return _full(log, f"the coverage policy is unreadable ({exc})")
    if policy is None:
        return _full(log, "main_ci.coverage_impact is not configured, so no range can be bounded")
    try:
        cmap, tracked = covmap.read_fresh_map(repo_root, policy)
        ratchet.check_map(policy, cmap, tracked, ratchet.configured_baseline(repo_root, policy))
    except covmap.MapRefused as exc:
        return _full(log, str(exc))
    selected: set[str] = set()
    paths = [raw.removeprefix("./") for raw in changed]
    try:
        for path in paths:
            selected.update(_tests_for(path, policy, docs, cmap, tracked))
        selected.update(_borrowers(repo_root, policy, paths, tracked))
    except _Full as exc:
        return _full(log, str(exc))
    try:
        db = db_impact.candidates(repo_root, policy, changed, selected, tracked)
    except covmap.MapRefused as exc:
        return _full(log, str(exc))
    log.append(f"mode=delta: {len(selected)} coverage-selected unit file(s), {len(db)} sound DB candidate(s)")
    return "delta", sorted(selected), db, log


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Coverage-based Main CI delta test selector.")
    parser.add_argument("--changed", nargs="+", required=True, metavar="FILE", help="repo-relative changed paths")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument(
        "--config", type=Path, default=None, help="the .hstack.yaml (default: <repo-root>/.hstack.yaml)"
    )
    args = parser.parse_args(argv)
    mode, unit, _db, log = select(args.repo_root.resolve(), list(args.changed), args.config)
    for line in log:
        print(line, file=sys.stderr)
    print(FULL_SENTINEL if mode == "full" else "\n".join(unit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
