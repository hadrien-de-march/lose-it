"""Run-scoped per-file durations for the declared lane executor's shard assignment.

``ci_lane_execute.py --duration-lane <lane>`` (rendered only for a job whose
``pytest.durations`` is ``run_snapshot``) consumes the host-shared duration store
of ``ci_shard_durations.py`` instead of the byte-size proxy:

* BEFORE partitioning, every shard of the run merges the lane's historical
  slices and PUBLISHES THEM ONCE as the run's snapshot (``publish_once``). The
  first shard to publish wins; every later shard reads that one published file,
  even when a sibling recorded a newer slice in between. Every shard therefore
  balances on identical weights, so the partition still tiles the selection.
* An EMPTY published snapshot (first run, empty store) balances by file size,
  logged loudly. A corrupt snapshot or slice is refused, never defaulted: a
  shard balancing on different weights than its siblings drops files.
* A file the snapshot does not list keeps the partitioner's rule
  (``DEFAULT_UNMEASURED_SECONDS``), with its stale-map warning above the
  threshold: seconds and bytes are never mixed in one partition.
* AFTER execution, the shard's measured setup+call+teardown seconds per file are
  MERGED into its own slice (``shard-<N>.json``). Merging, not replacing, keeps
  history for files a delta/impact selection did not run this time; a kept entry
  that a newer sibling slice has re-measured is dropped (``retained_history``),
  so rewriting the slice never lets a stale value win the newest-slice merge.

THE STORE IS PER HOST (see ``ci_shard_durations.py``): every shard of one lane
must run on the host that holds its store, as for the donor's ``balance``.

Guard test: tests/test_ci_lane_durations.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath

import ci_shard_durations as store
from ci_lane_pytest_args import declared_duration_source
from ci_unit_shard_files import DEFAULT_UNMEASURED_SECONDS, read_durations_map, stale_map_message, warn_stale

#: The ``pytest.durations`` value selecting this module; absence keeps the size proxy.
RUN_SNAPSHOT = "run_snapshot"
#: Where the collection plugin appends one JSON row per test phase.
DURATION_FILE_ENV = "HSTACK_EXECUTION_DURATION_FILE"


def _log(message: str) -> None:
    print(f"ci_lane_execute: {message}", file=sys.stderr, flush=True)


def _store_call(action: str, call: Callable[[], Path]) -> Path:
    """``call()`` for a store path; the store's SystemExit becomes a named refusal."""

    try:
        return call()
    except SystemExit as exc:
        raise ValueError(f"duration store cannot {action}: {exc}") from exc


def run_snapshot(lane: str) -> tuple[dict[str, float], Path]:
    """This run's ONE published snapshot for ``lane`` and its path (see the module docstring)."""

    slices_dir = _store_call("resolve the slice directory", lambda: store.default_slices_dir(None, lane))
    path = _store_call("resolve the run snapshot", lambda: store.default_run_file(None, lane))
    merged, _ = store.merge_slices(slices_dir)
    try:
        store.publish_once(path, merged)
    except store.SnapshotConflict:
        _log(f"run snapshot {path} was published first by a sibling shard; balancing on that published file")
    published = read_durations_map(path)
    if published is None:
        raise ValueError(f"{path}: the run snapshot vanished right after publication")
    return published, path


def shard_durations(lane: str, files: Sequence[str]) -> dict[str, float] | None:
    """Per-file seconds to balance ``files`` on, or ``None`` (logged) for the size proxy."""

    durations, path = run_snapshot(lane)
    unique = set(files)
    if not durations:
        _log(f"lane {lane!r}: run snapshot {path} holds no recorded durations -- balancing "
             f"{len(unique)} files by file size this run")
        return None
    measured = sum(1 for name in unique if name in durations)
    _log(f"lane {lane!r}: balancing {len(unique)} files on run snapshot {path} ({measured} measured; "
         f"each unmeasured file weighs {DEFAULT_UNMEASURED_SECONDS}s)")
    message = stale_map_message(files, durations, str(path), "it refreshes from recorded shard slices next run")
    if message:
        warn_stale(message)
    return durations


def measured_seconds(rows_file: Path) -> tuple[dict[str, float], int]:
    """Seconds per repository-relative file from the plugin rows, and the unattributed row count.

    xdist reports each phase on the worker AND the controller, so one
    ``(node, phase)`` is counted once.
    """

    phases: dict[tuple[str, str], tuple[str | None, float]] = {}
    for line in rows_file.read_text(encoding="utf-8").splitlines() if rows_file.is_file() else []:
        row = json.loads(line)
        if not isinstance(row, dict) or not isinstance(row.get("duration"), (int, float)):
            raise ValueError(f"{rows_file}: invalid duration row {line!r}")
        path = row.get("path")
        phases[(str(row.get("nodeid")), str(row.get("when")))] = (
            path if isinstance(path, str) else None, float(row["duration"])
        )
    per_file: dict[str, float] = {}
    for path, seconds in phases.values():
        if path is not None:
            per_file[path] = per_file.get(path, 0.0) + seconds
    return per_file, sum(1 for path, _ in phases.values() if path is None)


def retained_history(slices_dir: Path, slice_path: Path) -> dict[str, float]:
    """The entries of ``slice_path`` that are still each file's NEWEST measurement.

    Rewriting a slice makes it the newest one, and ``merge_slices`` lets the
    newest slice win a key. Re-writing an entry that a NEWER sibling slice has
    since measured would resurrect the stale value, so such entries are dropped
    (a tie in modification time counts as newer, which keeps the sibling's).
    """

    old = read_durations_map(slice_path) or {}
    if not old:
        return {}
    since = slice_path.stat().st_mtime
    superseded: set[str] = set()
    for other in slices_dir.rglob("shard-*.json"):
        if other != slice_path and other.stat().st_mtime >= since:
            superseded.update(read_durations_map(other) or {})
    return {name: seconds for name, seconds in old.items() if name not in superseded}


def record_shard(lane: str, shard: int, rows_file: Path) -> None:
    """Merge this shard's measured seconds into its slice; a failure is a loud warning.

    A missing measurement degrades the NEXT run's balance, never this run's
    verdict, so it must not turn a passing shard red -- but it is never silent.
    """

    try:
        measured, unattributed = measured_seconds(rows_file)
        if unattributed:
            _log(f"WARNING: {unattributed} duration rows had no repository path and were not recorded")
        if not measured:
            raise ValueError(f"no per-test durations were measured in {rows_file}")
        slices_dir = _store_call("resolve the slice directory", lambda: store.default_slices_dir(None, lane))
        slice_path = slices_dir / f"shard-{shard}.json"
        store.atomic_write_json(slice_path, {**retained_history(slices_dir, slice_path), **measured})
        _log(f"lane {lane!r}: recorded {len(measured)} file durations into {slice_path}")
    except (ValueError, OSError) as exc:
        print(f"::warning title=shard durations not recorded::lane {lane!r} shard {shard}: {exc}", file=sys.stderr)
        _log(f"WARNING: lane {lane!r} shard {shard} durations not recorded: {exc}")


#: The ``pytest.durations`` prefix of a per-file map COMMITTED in the checkout (hstack#2745).
COMMITTED_PREFIX = "committed:"


def committed_durations(repo: Path, source: str, files: Sequence[str]) -> dict[str, float]:
    """Per-file seconds from the committed map ``source`` names, read at the checked-out SHA.

    A declared committed map that is ABSENT is refused, never replaced by the size
    proxy: the job asked for these weights, and every shard reads the same file from
    the same commit, so the partition still tiles the selection.
    """

    relative = source[len(COMMITTED_PREFIX):]
    declared_duration_source({"durations": source})
    durations = _committed_map(repo, relative, source)
    unique = set(files)
    measured = sum(1 for name in unique if name in durations)
    _log(f"balancing {len(unique)} files on committed map {relative} ({measured} measured; "
         f"each unmeasured file weighs {DEFAULT_UNMEASURED_SECONDS}s)")
    message = stale_map_message(files, durations, relative, "re-harvest the committed map")
    if message:
        warn_stale(message)
    return durations


def _committed_map(repo: Path, relative: str, source: str) -> dict[str, float]:
    """The map's bytes from the checked-out COMMIT (``HEAD``), never the working tree.

    Every shard must weigh on identical bytes, and only the commit is identical on every
    host: an untracked or locally modified copy could differ between two shards at the
    same SHA and leave a file in no shard. A path that is not a blob in HEAD is refused.
    """
    listing = subprocess.run(["git", "-C", str(repo), "ls-tree", "HEAD", "--", relative],
                             text=True, capture_output=True, check=False)
    if listing.returncode != 0:
        raise ValueError(f"pytest.durations {source!r}: cannot list HEAD in {repo}: {listing.stderr.strip()}")
    if not listing.stdout.split(None, 2)[1:2] == ["blob"]:
        raise ValueError(f"pytest.durations {source!r}: the committed map {relative} is absent at this SHA (not a "
                         "file in HEAD); a declared committed source never falls back to file size or an "
                         "uncommitted copy")
    blob = subprocess.run(["git", "-C", str(repo), "show", f"HEAD:{relative}"], capture_output=True, check=False)
    if blob.returncode != 0:
        raise ValueError(f"pytest.durations {source!r}: cannot read HEAD:{relative}: {blob.stderr.decode().strip()}")
    with tempfile.TemporaryDirectory() as scratch:
        copy = Path(scratch) / PurePosixPath(relative).name
        copy.write_bytes(blob.stdout)
        try:
            durations = read_durations_map(copy)
        except ValueError as exc:
            raise ValueError(f"pytest.durations {source!r}: HEAD:{relative}: {exc}") from exc
    if durations is None:
        raise ValueError(f"pytest.durations {source!r}: HEAD:{relative} vanished while being read")
    return durations


def declared_durations(repo: Path, source: object, lane: str, files: Sequence[str]) -> dict[str, float] | None:
    """The weights a job declared: its committed map, its run snapshot, or ``None`` for the size proxy."""

    if isinstance(source, str) and source.startswith(COMMITTED_PREFIX):
        return committed_durations(repo, source, files)
    if source not in (None, "run_snapshot"):
        raise ValueError(f"pytest.durations {source!r}: accepts run_snapshot or committed:<path> only")
    return shard_durations(lane, files) if lane else None
