#!/usr/bin/env python3
"""Partition a CI lane's test FILES across ``--total`` balanced shards; print shard ``--shard``.

WHY FILES, NOT NODE IDS. A lane whose shards each run ``pytest -n N`` over the
whole suite pays N full collections per shard; handing each shard only its own
FILES makes every worker collect ~1/total of the suite. Node-id balancing needs
the exact collection on stdin — one serial full collection before any shard
starts, which is the cost sharding exists to avoid. So this partitioner weights
files directly: from a per-file duration map when ``--durations`` names one,
else from file BYTE SIZE as a collection-free proxy, and LPT-assigns.

THE PARTITION IS A PURE FUNCTION of (file set, durations, total, workers): every
shard job computes the identical assignment with no coordination and no race.

INVARIANT (guarded by tests): for fixed inputs the union of every shard's output
is EXACTLY the input file set — no file in two shards, none dropped. A dropped
file silently stops running its tests on every PR.

WEIGHT, in predicted wall SECONDS per file (never mixed with byte size): the
collection cost every worker of the shard pays (:data:`COLLECT_PER_FILE_SECONDS`)
plus ``duration / workers`` for the execution xdist spreads across them. A file
absent from a present map gets :data:`DEFAULT_UNMEASURED_SECONDS`; the share of
such files is printed on every run, and above :data:`STALE_MAP_WARN_FRACTION` it
is a loud (non-fatal) warning on stderr, in the plain log AND the step summary,
naming ``--refresh-hint``.

TWO FORMATS (:func:`read_duration_source`): the flat map ``{relpath: seconds}``,
or the harvested table of the ``suite_shards`` group (``suite_shard_durations.json``),
whose lane ``--durations-lane`` names (needed only when it holds several; a lane that
is named needs a table that is there). A lane gives each file ``[total seconds,
heaviest test]``, of which the total is the weight, and COUNTS the files its harvest
found no time for without naming them: that many unlisted files are not a sign of a
stale table, only the excess is.

WHEN A LANE IS SHARDED AT ALL is the consumer's ``ci_lanes[].shard_count``; the
lane-selection engine publishes ``lane_<lane>_matrix`` for every lane declaring more
than one. Read ``docs/ci_optimization_audit.md`` "Dropped during review" before
sharding a lane that runs on one shared host: shards starve on the same disk.

Donor: lose-it ``scripts/ci_unit_shard_files.py`` (CLI kept, so its
workflow calls resolve unchanged; its hardcoded map path and refresh command are
now ``--durations`` / ``--refresh-hint``).

Usage::

    find tests -name 'test_*.py' | python3 scripts/ci_unit_shard_files.py \\
        --shard "$SHARD" --total "$TOTAL" --durations tests/shard_durations.json

Exit codes: 0 printed the shard; 1 refused, with nothing on stdout: bad arguments,
no files on stdin, an unreadable or corrupt durations map (a non-finite or
negative value included -- a sibling shard reading it would split the suite
inconsistently, so it is never replaced by a default), a table of an unknown
version or without the lane asked for, a lane asked for with no table, or a test
file that cannot be stat'ed for its size weight.

Guard tests: tests/test_ci_unit_shard_files.py, tests/test_ci_duration_sources.py
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

#: Execution seconds for a file a PRESENT map does not list. Seconds, like the
#: map: a byte-size fallback here once made an 8 KB file weigh 36x a 222 s one.
DEFAULT_UNMEASURED_SECONDS = 0.5
#: Above this unmeasured fraction the map is too stale to balance reliably.
STALE_MAP_WARN_FRACTION = 0.15
#: Per-file collection wall every xdist worker of a shard pays (donor: ~64 s to
#: collect 1,193 files). Without it, balancing on duration alone piled hundreds
#: of trivial files into one shard whose collection became the bottleneck.
COLLECT_PER_FILE_SECONDS = 0.054
#: The ``schema_version`` of the harvested table this reader knows (``suite_shard_cost_table.py`` writes it).
TABLE_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class DurationSource:
    """Per-file seconds, plus what a reader needs to judge how complete they are."""

    seconds: dict[str, float]
    #: Files the source's own harvest found no time for: counted, never named. None for a flat map, which has no harvest.
    known_unmeasured: int | None = None

    def unmeasured(self, files: Sequence[str]) -> int:
        """How many of ``files`` the source misses, beyond those its harvest already counted."""

        return max(0, sum(1 for path in set(files) if path not in self.seconds) - (self.known_unmeasured or 0))


def weight_function(
    durations: dict[str, float] | None, sizes: dict[str, float], workers: int
) -> Callable[[str], float]:
    """The per-file weight :func:`assign_shards` balances on (see the module docstring).

    ``durations is None`` is SIZE mode (no map was given, or it is absent). Any
    dict -- an EMPTY one included -- is DURATION mode: a map that exists but
    measures nothing weighs every file at the seconds default and is reported
    stale, never silently balanced by byte size (review MEDIUM on #2233).
    """

    if durations is None:
        return lambda path: sizes.get(path, 1.0)
    return lambda path: COLLECT_PER_FILE_SECONDS + durations.get(path, DEFAULT_UNMEASURED_SECONDS) / workers


def assign_shards(
    files: list[str],
    total: int,
    durations: dict[str, float] | None,
    sizes: dict[str, float],
    workers: int = 4,
) -> list[list[str]]:
    """LPT-assign ``files`` into ``total`` buckets by predicted wall; order-independent."""

    if total < 1:
        raise ValueError(f"--total must be >= 1, got {total}")
    if workers < 1:
        raise ValueError(f"workers must be >= 1, got {workers}")
    weight = weight_function(durations, sizes, workers)
    loads = [0.0] * total
    buckets: list[list[str]] = [[] for _ in range(total)]
    for path in sorted(set(files), key=lambda item: (-weight(item), item)):
        lightest = min(range(total), key=lambda index: loads[index])
        buckets[lightest].append(path)
        loads[lightest] += weight(path)
    return buckets


def load_durations(path: str | None, lane: str = "") -> DurationSource | None:
    """The source at ``path`` (:func:`read_duration_source`); ``None`` (size mode) when unset or absent.

    A PRESENT map is duration mode even when it is ``{}``. Unreadable or
    malformed content is refused naming the map (review MEDIUM on #2233), and so
    is a ``lane`` with no table: its siblings may have read theirs.
    """

    if lane and not path:
        raise ValueError(f"lane {lane!r} was asked for and no durations table is named: pass --durations")
    if not path:
        return None
    source = read_duration_source(Path(path), lane)
    if source is None and lane:
        raise ValueError(f"{path}: the durations table that lane {lane!r} was asked of is missing")
    if source is None:
        print(f"ci_unit_shard_files: durations map {path} missing -- balancing by file size this run.",
              file=sys.stderr)
    return source


def read_duration_source(path: Path, lane: str = "") -> DurationSource | None:
    """The seconds at ``path`` in either format; ``None`` only when NOTHING is there.

    An object holding ``lanes`` or ``schema_version`` is the harvested table; any other
    is the flat map, which has no lanes, so naming one there is refused.
    """

    raw = _json_object(path)
    if raw is None:
        return None
    if "lanes" in raw or "schema_version" in raw:
        return _table_lane(path, raw, lane)
    if lane:
        raise ValueError(f"{path}: lane {lane!r} was asked of a flat durations map, which has no lanes")
    return DurationSource({key: _seconds(path, key, value) for key, value in raw.items()})


def _table_lane(path: Path, raw: dict[str, object], lane: str) -> DurationSource:
    """One lane of the harvested table; every shape this reader does not know is refused, naming it."""

    version = raw.get("schema_version")
    if type(version) is not int or version != TABLE_SCHEMA_VERSION:  # JSON true equals 1
        raise ValueError(f"{path}: the durations table has schema_version {version!r}, expected "
                         f"{TABLE_SCHEMA_VERSION}")
    lanes = raw.get("lanes")
    names = sorted(lanes) if isinstance(lanes, dict) else []
    name = lane or (names[0] if len(names) == 1 else "")
    body = lanes.get(name) if isinstance(lanes, dict) else None
    if not isinstance(body, dict):
        raise ValueError(f"{path}: name one lane of the durations table; asked for {lane!r}, it holds {names}")
    files, unlisted = body.get("files"), body.get("unmeasured_file_count")
    if not isinstance(files, dict) or not files:
        raise ValueError(f"{path}: lane {name!r} of the durations table lists no file")
    if type(unlisted) is not int or unlisted < 0:
        raise ValueError(f"{path}: lane {name!r}: unmeasured_file_count must be an integer >= 0, got {unlisted!r}")
    return DurationSource({key: _table_total(path, name, key, value) for key, value in files.items()}, unlisted)


def _table_total(path: Path, lane: str, key: str, value: object) -> float:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError(f"{path}: lane {lane!r}: {key!r} must be [total seconds, heaviest test seconds]; "
                         f"got {value!r}")
    total, heaviest = (_seconds(path, key, part) for part in value)
    if heaviest > total + 1e-9:
        raise ValueError(f"{path}: lane {lane!r}: the heaviest test of {key!r} exceeds its total; got {value!r}")
    return total


def read_durations_map(map_path: Path) -> dict[str, float] | None:
    """The validated ``{relpath: seconds}`` at ``map_path``; ``None`` only when NOTHING is there.

    The flat map only: the slices and snapshots of ``ci_shard_durations.py``. It checks
    each value as :func:`read_duration_source` does, so a map the two read cannot be
    valid to one and corrupt to the other.
    """

    raw = _json_object(map_path)
    return None if raw is None else {key: _seconds(map_path, key, value) for key, value in raw.items()}


def _json_object(map_path: Path) -> dict[str, object] | None:
    """The JSON object at ``map_path``; ``None`` only when NOTHING is there.

    ABSENT is the one self-healing case (a first run has no map yet). A path that
    EXISTS but is not a regular file -- a directory, a FIFO -- is a broken
    configuration, refused naming the path (issue #2241), never read as absent.
    """

    if not map_path.exists() and not map_path.is_symlink():
        return None
    if not map_path.is_file():
        kind = "a directory" if map_path.is_dir() else "not a regular file (a dangling link, FIFO or device)"
        raise ValueError(f"{map_path}: the durations map path exists but is {kind}; pass a JSON file")
    try:
        raw = json.loads(map_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{map_path}: cannot read the durations map: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{map_path}: a durations map must be a JSON object of relpath -> seconds")
    return {str(key): value for key, value in raw.items()}


def _seconds(map_path: Path, key: object, value: object) -> float:
    """One map value as finite, non-negative seconds -- anything else is refused.

    NaN compares false with everything, so one NaN weight made the LPT order
    depend on the process's hash seed: two shard jobs of ONE run computed
    different partitions and a file ran in neither (review HIGH on #2233). A
    corrupt value is refused, never replaced by a default weight.
    """

    number = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else math.nan
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{map_path}: duration for {key!r} must be finite, non-negative seconds; got {value!r}")
    return number


def file_sizes(files: Sequence[str]) -> dict[str, float]:
    """Byte size per file (the size-mode weight); a file that cannot be stat'ed is refused.

    The file list comes from the checkout, so a missing or unreadable file is a
    broken listing or checkout -- never silently given a made-up weight (review
    MEDIUM on #2233). The error names the path and the OS cause.
    """

    sizes: dict[str, float] = {}
    for path in files:
        try:
            sizes[path] = float(Path(path).stat().st_size)
        except OSError as exc:
            raise ValueError(f"cannot stat test file {path!r} for its size weight: {exc}") from exc
    return sizes


def coverage_line(files: Sequence[str], source: DurationSource) -> str:
    """How much of ``files`` the source measured: printed on every run, whatever the warning threshold.

    The harvest's own count is told apart: it is the whole lane's, and it does not say which files it means.
    """

    unique = set(files)
    missing = sum(1 for path in unique if path not in source.seconds)
    known = (f"; the harvest found no time for {source.known_unmeasured} files of its whole lane, "
             f"{source.unmeasured(files)} are beyond that count") if source.known_unmeasured is not None else ""
    return f"{len(unique) - missing} measured, {missing} ({missing / max(len(unique), 1):.0%}) not measured{known}"


def stale_map_message(files: Sequence[str], source: DurationSource | None, map_path: str, hint: str) -> str:
    """The refresh warning, or "" in size mode or while the source covers enough of ``files``."""

    unique = set(files)
    if source is None or not unique:
        return ""
    unmeasured = source.unmeasured(files)
    fraction = unmeasured / len(unique)
    if fraction <= STALE_MAP_WARN_FRACTION:
        return ""
    known = f" (beyond the {source.known_unmeasured} its harvest found no time for)" if source.known_unmeasured else ""
    return (
        f"{unmeasured}/{len(unique)} test files ({fraction:.0%}) are absent from {map_path}{known} and fell back to "
        f"the {DEFAULT_UNMEASURED_SECONDS}s default -- shard balance degrades as this grows "
        f"(>{STALE_MAP_WARN_FRACTION:.0%} threshold). Refresh it: {hint}"
    )


def warn_stale(message: str) -> None:
    """Emit ``message`` as an annotation, a PLAIN log line and a step-summary line.

    ``::warning::`` is stripped from the plain log by the runner, so a reader of
    ``gh run view --log`` never sees it (donor #7400: the warning fired for weeks
    unread). The summary survives a cancelled run; a write failure there is
    reported, never raised.
    """

    print(f"::warning title=stale unit-shard duration map::{message}", file=sys.stderr)
    print(f"stale unit-shard duration map: {message}", file=sys.stderr)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary:
        return
    try:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"\n> **stale unit-shard duration map**: {message}\n")
    except OSError as exc:
        print(f"::warning title=stale-map summary write failed::cannot append to {summary}: {exc}", file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--shard", type=int, required=True, help="1-based shard index")
    parser.add_argument("--total", type=int, required=True, help="shard count")
    parser.add_argument("--durations", default=None, help="optional JSON map {relpath: seconds}, or harvested table")
    parser.add_argument("--durations-lane", default="", help="the table's lane, when it holds more than one")
    parser.add_argument("--workers", type=int, default=4, help="pytest -n workers per shard")
    parser.add_argument("--label", default="shard", help="label for the stderr balance line")
    parser.add_argument(
        "--refresh-hint",
        default="regenerate the map named by --durations",
        help="how to refresh a stale map, quoted in the warning",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    shard, total, workers = int(args.shard), int(args.total), int(args.workers)
    if not 1 <= shard <= total:
        print(f"ci_unit_shard_files: --shard {shard} out of range [1, {total}]", file=sys.stderr)
        return 1
    files = [line.strip() for line in sys.stdin.read().splitlines() if line.strip()]
    if not files:
        print("ci_unit_shard_files: no test files on stdin", file=sys.stderr)
        return 1
    try:
        source = load_durations(args.durations, str(args.durations_lane))
        sizes = file_sizes(files) if source is None else {}
    except ValueError as exc:
        print(f"ci_unit_shard_files: {exc}", file=sys.stderr)
        return 1
    mine = assign_shards(files, total, source.seconds if source else None, sizes, workers=workers)[shard - 1]
    for path in mine:
        print(path)
    report_balance(args, files, mine, source, sizes)
    return 0


def report_balance(
    args: argparse.Namespace,
    files: Sequence[str],
    mine: Sequence[str],
    source: DurationSource | None,
    sizes: dict[str, float],
) -> None:
    """The stderr balance line for this shard, the source's coverage, then the stale-map warning when due."""

    weight = weight_function(source.seconds if source else None, sizes, int(args.workers))
    mode = "size(bytes)" if source is None else "duration(s)"
    print(
        f"{args.label} {args.shard}/{args.total}: {len(mine)}/{len(set(files))} files, weight "
        f"{sum(map(weight, mine)):.1f}/{sum(map(weight, set(files))):.1f} ({mode} mode)",
        file=sys.stderr,
    )
    if source is not None:
        print(f"{args.label} durations {args.durations}: {coverage_line(files, source)}", file=sys.stderr)
    message = stale_map_message(files, source, str(args.durations), str(args.refresh_hint))
    if message:
        warn_stale(message)


if __name__ == "__main__":
    raise SystemExit(main())
