#!/usr/bin/env python3
"""Measure coverage edges for the test files that reached the base branch unmapped (QTP port row f1c).

WHY. A test file the coverage map cannot see is a test the delta selector can never pick for a
later change to the module it guards. ``ci_coverage_impact_ratchet.py`` refuses it at PR time,
but it is a lane, and a skipped lane (a ``fast_platform`` merge) lets the file reach the base
anyway. This runs after the merge, from the post-merge harvest workflow
(``main_ci.coverage_impact.harvest_on_merge``), and repairs it. The donor is lose-it
``scripts/harvest_new_test_edges.py``.

FROM THE TREE, NEVER A PUSH RANGE. The candidate set is recomputed on every run, so a skipped,
cancelled or capped run loses nothing: the next one measures the same tree again.

ONE DETECTOR. "Unmapped" is :func:`ci_coverage_impact_ratchet.unmapped_tests`, the ratchet's own
answer, minus the ratchet's own frozen baseline. A second opinion here would drift from it.

WHAT IT MEASURES. Each candidate runs ALONE (one pytest per file, so one failing file never
costs the others their edges) under ``coverage run``, from ``map_root``. Every tracked source
file the run executed (a non-empty ``executed_lines`` in coverage's JSON report: a file listed
with none was never imported) becomes an edge to that test, unless the effective map already has it or
the row is an invented ``__unharvested__`` one (an edge there makes nothing reachable). Edges
are written to this writer's own fragment (``ci_coverage_impact_fragments.write_fragment``);
the base map is never written here, the fold does that.

WHAT IT REFUSES.
  * Edges from a FAILED run: a non-zero pytest is a failure, reported, and exits 1 after the
    files that measured cleanly are written.
  * Measuring a file a measurement already proved hopeless. A completed run that reaches no
    harvestable source is recorded in the UNMAPPABLE LEDGER, ``<map without .json>.unmappable.json``,
    keyed by the file's sha256, and skipped while its bytes are unchanged. The donor's #8685: a
    sorted, capped selection whose first entries can never gain an edge spends the whole budget
    on them forever. The ledger ACCEPTS nothing: the ratchet still fails for every entry.
  * Letting a file that keeps FAILING alone hold its slot in the capped selection (hstack#5430). A
    failed run is recorded in the FAILURE RECORD, ``<map without .json>.harvest-failures.json``,
    keyed by sha256 like the ledger; while its bytes are unchanged it sorts after every file never
    tried, so a file that needs a service or a sibling fixture cannot starve the cap. It is still
    measured when the cap has room, still reported, and still exits 1: a failure proves nothing,
    so it never enters the unmappable ledger.

Exit 0: done (also when nothing was unmapped); 1: a measurement failed (an unreadable coverage
report included, hstack#5430); 2: a policy error, a map that cannot be read, or a crash (traceback printed).

Guard test: tests/test_ci_coverage_impact_harvest.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import traceback
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import ci_coverage_impact_fold as foldmod  # noqa: E402
import ci_coverage_impact_fragments as fragments  # noqa: E402
import ci_coverage_impact_map as covmap  # noqa: E402
import ci_coverage_impact_ratchet as ratchet  # noqa: E402
import main_ci_policy  # noqa: E402

#: Test files measured per run. A cap loses nothing: the set is recomputed from the tree next run.
DEFAULT_MAX_FILES = 12
LEDGER_SUFFIX = ".unmappable.json"
FAILURES_SUFFIX = ".harvest-failures.json"
#: The alphabet of ``hashlib.sha256().hexdigest()``, which :func:`file_digest` writes.
_HEX_DIGITS = frozenset("0123456789abcdef")
#: One pytest run under coverage; a hung file must not hold the job to its timeout.
DEFAULT_FILE_TIMEOUT_SECONDS = 900


@dataclass(frozen=True)
class Measurement:
    """One test file's run: the repo paths it executed, or the reason it could not be measured."""

    test: str
    executed: frozenset[str] = frozenset()
    failure: str = ""


Runner = Callable[[Path, covmap.CoveragePolicy, str], Measurement]


def ledger_rel(policy: covmap.CoveragePolicy) -> str:
    """The unmappable ledger beside the base map (outside the fragment directory, which refuses it)."""

    return policy.map[: -len(".json")] + LEDGER_SUFFIX


def failures_rel(policy: covmap.CoveragePolicy) -> str:
    """The failure record beside the ledger: tests whose last measured run failed (hstack#5430)."""

    return policy.map[: -len(".json")] + FAILURES_SUFFIX


def file_digest(repo_root: Path, rel: str) -> str:
    return hashlib.sha256((repo_root / rel).read_bytes()).hexdigest()


def _load_digest_record(repo_root: Path, rel: str, what: str) -> dict[str, str]:
    """``{test path: sha256 of the bytes measured}``; absent is empty, a malformed one is refused."""

    path = repo_root / rel
    if not path.exists():
        return {}
    data = fragments.load_json(path, f"{what} '{rel}'")
    if not isinstance(data, dict) or not all(
        isinstance(key, str) and key and isinstance(value, str) and len(value) == 64
        and all(char in _HEX_DIGITS for char in value) for key, value in data.items()
    ):
        raise covmap.MapRefused(f"{what} '{rel}' must map each test path to a lowercase sha256 hex digest")
    return dict(data)


def load_ledger(repo_root: Path, policy: covmap.CoveragePolicy) -> dict[str, str]:
    """The unmappable ledger; absent is empty, a malformed one is refused."""

    return _load_digest_record(repo_root, ledger_rel(policy), "unmappable ledger")


def load_failures(repo_root: Path, policy: covmap.CoveragePolicy) -> dict[str, str]:
    """The failure record; absent is empty, a malformed one is refused like the ledger."""

    return _load_digest_record(repo_root, failures_rel(policy), "harvest failure record")


def unchanged(repo_root: Path, record: dict[str, str], tracked: frozenset[str]) -> frozenset[str]:
    """Record entries whose file is tracked and still hashes to the bytes that were measured."""

    return frozenset(test for test, digest in record.items()
                     if test in tracked and file_digest(repo_root, test) == digest)


def still_hopeless(repo_root: Path, ledger: dict[str, str], tracked: frozenset[str]) -> frozenset[str]:
    """Ledger entries whose file is tracked and still hashes to the bytes that were measured."""

    return unchanged(repo_root, ledger, tracked)


def candidates(repo_root: Path, policy: covmap.CoveragePolicy, cmap: covmap.CoverageMap,
               tracked: frozenset[str], ledger: dict[str, str]) -> list[str]:
    """Unmapped tests the baseline does not accept and no measurement already proved hopeless, sorted."""

    unmapped = ratchet.unmapped_tests(policy, cmap, tracked)
    accepted = ratchet.configured_baseline(repo_root, policy)
    return sorted(unmapped - accepted - still_hopeless(repo_root, ledger, tracked))


def _repo_rel(repo_root: Path, cwd: Path, reported: str) -> str | None:
    """A path coverage reported, as a repo-relative POSIX path; ``None`` outside the checkout."""

    path = Path(reported)
    absolute = (path if path.is_absolute() else cwd / path).resolve()
    try:
        return PurePosixPath(absolute.relative_to(repo_root.resolve())).as_posix()
    except ValueError:
        return None


def _run(argv: Sequence[str], cwd: Path) -> str:
    """Run one command; ``""`` on success, else the failure naming it."""

    try:
        done = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, check=False,
                              timeout=DEFAULT_FILE_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"`{' '.join(argv)}` could not run: {exc!r}"
    if done.returncode != 0:
        tail = (done.stdout + done.stderr).strip().splitlines()[-5:]
        return f"`{' '.join(argv)}` exited {done.returncode}: {' | '.join(tail)}"
    return ""


def coverage_runner(python: str) -> Runner:
    """Measure one test file with ``<python> -m coverage run -m pytest``, from ``map_root``."""

    def measure(repo_root: Path, policy: covmap.CoveragePolicy, test: str) -> Measurement:
        cwd = repo_root / policy.map_root
        with tempfile.TemporaryDirectory(prefix="hstack-coverage-harvest-") as scratch:
            data, report = f"{scratch}/coverage.data", f"{scratch}/coverage.json"
            failure = _run([python, "-m", "coverage", "run", f"--data-file={data}", "-m", "pytest", "-q",
                            "-p", "no:cacheprovider", foldmod.spell_test(policy, test)], cwd)
            failure = failure or _run([python, "-m", "coverage", "json", f"--data-file={data}", "-o", report], cwd)
            if failure:
                return Measurement(test, failure=failure)
            # A malformed report is a failed measurement, never an uncaught crash that also exits 1 (hstack#5430).
            try:
                parsed = json.loads(Path(report).read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                return Measurement(test, failure=f"coverage report {report} unreadable: {exc!r}")
            # No default: a report without `files` is a failure; an explicitly empty `files` object stays valid.
            files = parsed.get("files") if isinstance(parsed, dict) else None
            if not isinstance(files, dict):
                return Measurement(test, failure=f"coverage report {report} has no `files` object")
            names, failure = _executed_names(report, files)
            if failure:
                return Measurement(test, failure=failure)
        executed = {_repo_rel(repo_root, cwd, name) for name in names}
        return Measurement(test, executed=frozenset(path for path in executed if path))

    return measure


def _executed_names(report: str, files: dict[str, object]) -> tuple[list[str], str]:
    """The reported files that executed at least one line, or the failure naming a malformed entry.

    Membership in ``files`` is not execution: with source discovery on (``[run] source``), coverage
    also lists every module it never imported, with an empty ``executed_lines``. Counting those
    wrote false test edges (DatasightCatalog#399). A missing or non-list ``executed_lines`` is a
    report this cannot read, so it fails the measurement rather than guess.
    """

    names: list[str] = []
    for name, details in files.items():
        lines = details.get("executed_lines") if isinstance(details, dict) else None
        if not isinstance(lines, list) or not all(type(line) is int for line in lines):
            return [], f"coverage report {report}: `executed_lines` of {name!r} is not a list of line numbers"
        if lines:
            names.append(name)
    return names, ""


def new_edges(policy: covmap.CoveragePolicy, cmap: covmap.CoverageMap, tracked: frozenset[str],
              measured: Iterable[Measurement]) -> dict[str, list[str]]:
    """Fragment rows (in the map's own spelling) for every measured edge the effective map lacks."""

    rows: dict[str, list[str]] = {}
    for result in measured:
        for source in sorted(result.executed):
            if source not in tracked or not covmap.is_source(policy, source) or source in cmap.unharvested:
                continue
            if result.test not in cmap.rows.get(source, ()):
                row = rows.setdefault(foldmod.spell_source(policy, source), [])
                row.append(foldmod.spell_test(policy, result.test))
    return rows


def hopeless(policy: covmap.CoveragePolicy, cmap: covmap.CoverageMap, tracked: frozenset[str],
             measured: Iterable[Measurement]) -> list[str]:
    """Tests whose COMPLETED run reached no harvestable source: no measurement can ever map them."""

    return sorted(result.test for result in measured if not result.failure and not any(
        source in tracked and covmap.is_source(policy, source) and source not in cmap.unharvested
        for source in result.executed))


def reconcile(repo_root: Path, ledger: dict[str, str], unmapped: frozenset[str],
              recorded: Iterable[str]) -> dict[str, str]:
    """The next ledger: entries still unmapped and unchanged, plus the newly recorded tests."""

    kept = {test: digest for test, digest in ledger.items()
            if test in unmapped and (repo_root / test).is_file() and file_digest(repo_root, test) == digest}
    kept.update({test: file_digest(repo_root, test) for test in recorded})
    return dict(sorted(kept.items()))


def reconcile_failures(repo_root: Path, record: dict[str, str], unmapped: frozenset[str],
                       measured: Iterable[Measurement]) -> dict[str, str]:
    """The next failure record: this run's failures, plus earlier ones not re-measured, unmapped and unchanged."""

    results = list(measured)
    tried = {result.test for result in results}
    kept = {test: digest for test, digest in record.items() if test not in tried and test in unmapped
            and (repo_root / test).is_file() and file_digest(repo_root, test) == digest}
    kept.update({result.test: file_digest(repo_root, result.test) for result in results if result.failure})
    return dict(sorted(kept.items()))


def _save_record(repo_root: Path, rel: str, before: dict[str, str], after: dict[str, str], what: str) -> None:
    if after == before:
        return
    path = repo_root / rel
    if after:
        fragments.atomic_write(path, json.dumps(after, indent=1, sort_keys=True) + "\n")
    else:
        path.unlink(missing_ok=True)
    print(f"ci_coverage_impact_harvest: {what} '{rel}' now holds {len(after)} entr(y/ies)")


def _select(targets: list[str], max_files: int, failed_before: frozenset[str] = frozenset()) -> list[str]:
    # Files that failed last run go last, so a permanently failing file cannot starve the cap (hstack#5430).
    ordered = sorted(targets, key=lambda test: (test in failed_before, test))
    selected = ordered[:max_files]
    print(f"ci_coverage_impact_harvest: {len(targets)} unmapped test file(s); measuring {len(selected)}")
    for test in ordered:
        notes = [note for flag, note in ((test in failed_before, "failed last run"),
                                         (test not in selected, "deferred to the next run")) if flag]
        print(f"  {test}{''.join(f'  ({note})' for note in notes)}")
    return selected


def _record(repo_root: Path, policy: covmap.CoveragePolicy, cmap: covmap.CoverageMap, tracked: frozenset[str],
            records: tuple[dict[str, str], dict[str, str]], measured: list[Measurement]) -> None:
    """Write the ledger and the failure record; announce each newly hopeless test once (the #8685 outage)."""

    ledger, failures = records
    recorded = hopeless(policy, cmap, tracked, measured)
    for test in recorded:
        print(f"::error::{test} executed no harvestable source under coverage, so no harvest can map it. Recorded "
              f"in {ledger_rel(policy)}; NOT accepted: the unmapped-test ratchet still fails for it.", file=sys.stderr)
    unmapped = ratchet.unmapped_tests(policy, cmap, tracked)
    _save_record(repo_root, ledger_rel(policy), ledger, reconcile(repo_root, ledger, unmapped, recorded), "ledger")
    _save_record(repo_root, failures_rel(policy), failures,
                 reconcile_failures(repo_root, failures, unmapped, measured), "failure record")


def harvest(repo_root: Path, policy: covmap.CoveragePolicy, writer: str, max_files: int, runner: Runner) -> int:
    """Measure the candidates, write the fragment and the ledger; the exit code of :func:`main`."""

    tracked = covmap.tracked_files(repo_root)
    cmap = covmap.load_map(repo_root, policy, tracked)
    ledger, failed_record = load_ledger(repo_root, policy), load_failures(repo_root, policy)
    targets = candidates(repo_root, policy, cmap, tracked, ledger)
    selected = _select(targets, max_files, unchanged(repo_root, failed_record, tracked)) if targets else []
    measured = [runner(repo_root, policy, test) for test in selected]
    # Reported before anything is written, so a later write crash cannot hide which test failed (hstack#5436).
    failures = [result for result in measured if result.failure]
    for result in failures:
        print(f"::error::ci_coverage_impact_harvest could not measure {result.test}: {result.failure}",
              file=sys.stderr)
    rows = new_edges(policy, cmap, tracked, measured)
    if rows:
        written = fragments.write_fragment(repo_root, policy.map, writer, rows)
        print(f"ci_coverage_impact_harvest: wrote {written.relative_to(repo_root)} ({len(rows)} row(s))")
    _record(repo_root, policy, cmap, tracked, (ledger, failed_record), measured)
    return 1 if failures else 0


def _paths(policy: covmap.CoveragePolicy) -> None:
    """The files a harvest may change, one per line: the map, its fragment directory, the ledger, the failures."""

    print(policy.map)
    print(fragments.fragment_dir(policy.map))
    print(ledger_rel(policy))
    print(failures_rel(policy))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure coverage edges for unmapped test files.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--config", type=Path, default=None, help="default: <repo-root>/.hstack.yaml")
    parser.add_argument("--writer", help="the fragment's writer id (the harvest branch); required to measure")
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES)
    parser.add_argument("--python", default=sys.executable, help="the interpreter with pytest and coverage")
    parser.add_argument("--paths", action="store_true", help="print the files a harvest may change and exit")
    args = parser.parse_args(argv)
    if args.max_files < 1:
        parser.error("--max-files must be at least 1")
    try:
        policy = covmap.load_coverage_policy(args.config or args.repo_root / ".hstack.yaml")
    except main_ci_policy.PolicyError as exc:
        print(f"ci_coverage_impact_harvest: {exc}", file=sys.stderr)
        return main_ci_policy.EXIT_POLICY_ERROR
    if policy is None:
        print("ci_coverage_impact_harvest: `main_ci.coverage_impact` is not configured", file=sys.stderr)
        return main_ci_policy.EXIT_POLICY_ERROR
    if args.paths:
        _paths(policy)
        return 0
    if not args.writer:
        parser.error("--writer is required to measure")
    try:
        return harvest(args.repo_root, policy, args.writer, args.max_files, coverage_runner(args.python))
    except (covmap.MapRefused, fragments.FragmentRefused) as exc:
        print(f"ci_coverage_impact_harvest: REFUSED: {exc}", file=sys.stderr)
        return main_ci_policy.EXIT_POLICY_ERROR


def entry(argv: Sequence[str] | None = None) -> int:
    """:func:`main` behind a crash boundary: exit 1 stays reserved for a completed run with failed measurements.

    The driver folds and publishes on exit 1, so an unexpected exception (a failed ledger or failure-record
    write, hstack#5430) prints its traceback and exits 2, which stops the driver before it stages anything.
    """

    try:
        return main(argv)
    except Exception:
        traceback.print_exc()
        print("ci_coverage_impact_harvest: CRASHED (traceback above); exiting 2 so nothing is published",
              file=sys.stderr)
        return main_ci_policy.EXIT_POLICY_ERROR


if __name__ == "__main__":
    raise SystemExit(entry())
