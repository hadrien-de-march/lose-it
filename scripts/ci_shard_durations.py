#!/usr/bin/env python3
"""Per-file test-duration store for balanced lane shards -- host-shared and race-free.

WHY A HOST STORE AND NOT ``actions/cache``. The donor replaced a cache round-trip
with a structural defect: every shard of a run saved under ONE key, GitHub keeps
the first save, and the first to finish is by construction the FASTEST shard.
Measured (QTP main run 27238385975): shards finished 212/91/126/103 s and only
the 91 s shard's files were saved -- the slowest shard's timings were always
discarded, so the balance could never converge.

LAYOUT under the store root (:func:`store_root`), EVERY path under a LANE::

    test-durations/shard-slices/<lane>/shard-<N>.json   written ONLY by shard N of
                                                        that lane (record): no write
                                                        contention, replace semantics
    test-durations/by-run/<lane>/<run>-<attempt>.json   that lane's snapshot, merged
                                                        from ITS slices and PUBLISHED
                                                        ONCE; every shard of the lane
                                                        balances from this one file
    test-collections/by-run/<lane>/<run>-<attempt>.txt  that lane's shared collection
                                                        (ci_shard_collection.py)

WHY EVERY PER-RUN ARTIFACT IS PER LANE. Two sharded lanes of one run are two
independent partitions. A shared collection let lane B's collect-store replace
lane A's between A's shards, so A's second shard balanced a different file set
and silently dropped a file; a shared snapshot let lane A's count-mode pin
refuse lane B's producer (review HIGH on #2246, round 3). Every subcommand takes
``--lane`` (default ``lane``, the donor's single-lane layout); the name is
charset-checked, so it can never climb out of the store.

THE ROOT is ``--root``, else ``$HSTACK_CI_CACHE_ROOT``, else
``~/.hstack/ci-cache/<owner>__<repo>`` from ``$GITHUB_REPOSITORY`` -- one store per
repository per host, shared by every runner of that repository on the host and by
nothing else. Nothing about a particular user or repository is baked in: the
donor's hardcoded ``~/VibeCode/ActionsRunners/loseit-ci-cache`` is now that knob.

Subcommands:
  record         sum setup+call+teardown per test file from ``pytest --durations``
                 output; atomically write this shard's slice. No duration line =
                 exit 1 with the old slice left intact.
  snapshot       merge this lane's slices (newer slice wins a key) into its by-run
                 file, PUBLISHED ONCE: an identical republish is a no-op, a
                 different one is refused (exit 1) and the original stays.
  snapshot-path  print the by-run file path (for ``ci_unit_shard_files.py --durations``).
  balance        LPT this shard's FILES from a collection on stdin, weighted by the
                 snapshot (fallback: per-file test count). Corrupt snapshot = raise.
  collect-store / collect-load  see ci_shard_collection.py.

Stdlib-only, Python 3.9+: a producer may call ``snapshot`` with a bare system
``python3``. Donor: lose-it ``scripts/ci_shard_durations.py``; its
subcommands, flags and ``DB_SHARD``/``DB_SHARD_TOTAL`` fallback are kept so its
workflow calls resolve unchanged. Adopting it, QTP points ``$HSTACK_CI_CACHE_ROOT``
at its old ``loseit-ci-cache`` directory; its old flat ``db-shard-slices/`` are not
read, so the first adopted run balances by test count and records fresh slices
(the same self-healing path as an empty store).

Guard test: tests/test_ci_shard_durations.py
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import ci_shard_collection as collection  # noqa: E402
from ci_unit_shard_files import read_durations_map  # noqa: E402

ROOT_ENV = "HSTACK_CI_CACHE_ROOT"
#: One ``pytest --durations=0`` line: seconds, phase, node id. All three phases
#: count -- setup/teardown are real wall (the donor: call-only was ~40% low).
_PHASE_LINE = re.compile(r"(\d+(?:\.\d+)?)s\s+(?:setup|call|teardown)\s+([\w/.-]+)::")
#: Shard index/total env names, generic first, then the donor's.
_SHARD_ENV = ("CI_SHARD", "DB_SHARD")
_TOTAL_ENV = ("CI_SHARD_TOTAL", "DB_SHARD_TOTAL")


def store_root(explicit: str | None = None) -> Path:
    """The store root (see the module docstring); exits loudly when none can be derived."""

    if explicit:
        return Path(explicit).expanduser()
    configured = os.environ.get(ROOT_ENV, "")
    if configured:
        return Path(configured).expanduser()
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repository:
        raise SystemExit(
            f"ci_shard_durations: no store root -- pass --root, set ${ROOT_ENV}, or run where "
            f"$GITHUB_REPOSITORY names owner/repo (got {repository!r})"
        )
    return Path.home() / ".hstack" / "ci-cache" / repository.replace("/", "__")


def run_key() -> str:
    """``<run_id>-<attempt>`` of this workflow run, or a loud exit."""

    run_id, attempt = os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not run_id or not attempt:
        raise SystemExit("ci_shard_durations: GITHUB_RUN_ID/GITHUB_RUN_ATTEMPT unset and no explicit path given")
    return f"{run_id}-{attempt}"


#: A lane name becomes a path segment: letters, digits and ``_ . -``, never ``..``.
_LANE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def lane_segment(lane: str) -> str:
    """``lane`` validated as one path segment, or a loud exit."""

    if not _LANE_RE.fullmatch(lane) or ".." in lane:
        raise SystemExit(f"ci_shard_durations: --lane {lane!r} must be one path segment of letters, digits, _ . -")
    return lane


def default_run_file(root: str | None, lane: str) -> Path:
    return store_root(root) / "test-durations" / "by-run" / lane_segment(lane) / f"{run_key()}.json"


def default_slices_dir(root: str | None, lane: str) -> Path:
    return store_root(root) / "test-durations" / "shard-slices" / lane_segment(lane)


def default_collection_file(root: str | None, lane: str) -> Path:
    return store_root(root) / "test-collections" / "by-run" / lane_segment(lane) / f"{run_key()}.txt"


def atomic_write_json(path: Path, payload: dict[str, float]) -> None:
    collection.atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True))


#: The snapshot's publish-once conflict: the one rule lives in ci_shard_collection.
SnapshotConflict = collection.PublishConflict


def publish_once(path: Path, payload: dict[str, float]) -> bool:
    """Publish the run's snapshot once (``collection.publish_once``); ``False`` if identical already."""

    return collection.publish_once(path, json.dumps(payload, indent=2, sort_keys=True), "durations snapshot")


def parse_durations(output: str) -> dict[str, float]:
    """Seconds per test FILE, summed over every phase line in ``output``."""

    per_file: dict[str, float] = {}
    for match in _PHASE_LINE.finditer(output):
        per_file[match.group(2)] = per_file.get(match.group(2), 0.0) + float(match.group(1))
    return per_file


def cmd_record(args: argparse.Namespace) -> int:
    this_run = parse_durations(Path(args.pytest_output).read_text(encoding="utf-8"))
    if not this_run:
        print(f"ci_shard_durations record: no '<secs>s setup|call|teardown' lines in {args.pytest_output} -- "
              "pytest output format drifted? Slice NOT written.", file=sys.stderr)
        return 1
    slices_dir = Path(args.slices_dir) if args.slices_dir else default_slices_dir(args.root, args.lane)
    slice_path = slices_dir / f"shard-{args.shard}.json"
    atomic_write_json(slice_path, this_run)
    print(f"Recorded {len(this_run)} file durations -> {slice_path}")
    return 0


def merge_slices(slices_dir: Path) -> tuple[dict[str, float], list[Path]]:
    """Every lane's validated slices merged mtime-ascending (a newer slice wins a key)."""

    # An ABSENT dir is a legitimate first run (count mode); an existing
    # non-directory is a misconfiguration rglob would silently read as empty.
    if slices_dir.exists() and not slices_dir.is_dir():
        raise ValueError(f"--slices-dir {slices_dir} exists but is not a directory (observed: a regular file or "
                         "other non-directory; expected: a directory of shard-*.json slices, or an absent path "
                         "on a first run)")
    merged: dict[str, float] = {}
    slices = sorted(slices_dir.rglob("shard-*.json"), key=lambda path: path.stat().st_mtime)
    for slice_path in slices:
        merged.update(read_durations_map(slice_path) or {})
    return merged, slices


def cmd_snapshot(args: argparse.Namespace) -> int:
    slices_dir = Path(args.slices_dir) if args.slices_dir else default_slices_dir(args.root, args.lane)
    out = Path(args.out) if args.out else default_run_file(args.root, args.lane)
    try:
        merged, slices = merge_slices(slices_dir)
    except ValueError as exc:
        # A corrupt slice is refused, never merged: every shard of the run
        # would balance on the damaged weights (the partitioner's NaN rule).
        print(f"ci_shard_durations snapshot: {exc}. Snapshot NOT written.", file=sys.stderr)
        return 1
    if not slices:
        print(f"ci_shard_durations snapshot: no slices in {slices_dir} -- writing an empty snapshot; "
              "shards will balance by test count this run.", file=sys.stderr)
    try:
        fresh = publish_once(out, merged)
    except SnapshotConflict as exc:
        print(f"ci_shard_durations snapshot: {exc}. Snapshot NOT replaced.", file=sys.stderr)
        return 1
    verb = "->" if fresh else "already published, identical ->"
    print(f"Snapshot: {len(merged)} file durations from {len(slices)} slices {verb} {out}")
    return 0


def _shard_numbers(args: argparse.Namespace) -> tuple[int, int]:
    def resolve(value: int | None, names: tuple[str, ...], flag: str) -> int:
        if value is not None:
            return value
        found = next((os.environ[name] for name in names if os.environ.get(name)), None)
        if found is None:
            raise SystemExit(f"ci_shard_durations balance: pass {flag} or set one of {', '.join(names)}")
        return int(found)

    shard, total = resolve(args.shard, _SHARD_ENV, "--shard"), resolve(args.total, _TOTAL_ENV, "--total")
    if not 1 <= shard <= total:
        raise SystemExit(f"ci_shard_durations balance: shard {shard} out of range [1, {total}]")
    return shard, total


def lpt_assign(files: Sequence[str], total: int, weight: Callable[[str], float]) -> list[list[str]]:
    """Longest-processing-time assignment with a filename tiebreak: a pure function of its inputs."""

    loads = [0.0] * total
    buckets: list[list[str]] = [[] for _ in range(total)]
    for path in sorted(files, key=lambda item: (-weight(item), item)):
        lightest = min(range(total), key=lambda index: loads[index])
        buckets[lightest].append(path)
        loads[lightest] += weight(path)
    return buckets


def _load_snapshot(path: Path) -> dict[str, float]:
    """The run's PUBLISHED snapshot through the shared validated reader.

    A corrupt, non-finite or non-file snapshot raises ``ValueError``. An ABSENT
    one is not answered with local weights: this shard PUBLISHES an empty
    snapshot (count mode) through :func:`publish_once` first, so a later
    ``snapshot`` for the run is refused instead of giving a sibling shard
    different weights (review HIGH on #2246, round 2). If a real snapshot won
    the race in between, that published one is what is used. Either way every
    shard of the run balances on the ONE file published at ``path``.
    """

    durations = read_durations_map(path)
    if durations is not None:
        return durations
    print(f"ci_shard_durations balance: snapshot {path} missing -- publishing an empty one and balancing by "
          "test count (did the producer run `snapshot`?)", file=sys.stderr)
    try:
        publish_once(path, {})
    except SnapshotConflict:
        pass  # a snapshot was published between the read and this publish: use it, below
    published = read_durations_map(path)
    if published is None:
        raise ValueError(f"{path}: the snapshot vanished right after publication; refusing to balance on nothing")
    return published


def cmd_balance(args: argparse.Namespace) -> int:
    shard, total = _shard_numbers(args)
    try:
        durations = _load_snapshot(Path(args.durations) if args.durations else default_run_file(args.root, args.lane))
    except (ValueError, OSError) as exc:
        print(f"ci_shard_durations balance: {exc}. No shard printed.", file=sys.stderr)
        return 1
    counts: dict[str, int] = {}
    for line in sys.stdin.read().splitlines():
        if "::" in line:
            path = line.split("::")[0]
            counts[path] = counts.get(path, 0) + 1
    if not counts:
        print("ci_shard_durations balance: empty collection on stdin", file=sys.stderr)
        return 1

    def weight(path: str) -> float:
        return durations[path] if path in durations else float(counts[path])

    buckets = lpt_assign(list(counts), total, weight) if total > 1 else [sorted(counts)]
    for path in buckets[shard - 1]:
        print(path)
    loads = [sum(map(weight, bucket)) for bucket in buckets]
    measured = sum(1 for path in counts if path in durations)
    mode = "duration" if measured else "count"
    print(f"Shard {shard}/{total}: {len(buckets[shard - 1])} files, weight {loads[shard - 1]:.1f}/{sum(loads):.1f} "
          f"({mode} mode, {measured}/{len(counts)} files measured)", file=sys.stderr)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--root", default=None, help=f"store root (default: ${ROOT_ENV}, else per-repository)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    record = _lane_command(sub, "record", "write this shard's duration slice")
    record.add_argument("--slices-dir", default=None)
    record.add_argument("--shard", type=int, required=True)
    record.add_argument("--pytest-output", required=True)
    snapshot = _lane_command(sub, "snapshot", "merge this lane's slices into its per-run snapshot")
    snapshot.add_argument("--slices-dir", default=None)
    snapshot.add_argument("--out", default=None)
    _lane_command(sub, "snapshot-path", "print this run's snapshot path for the lane")
    balance = _lane_command(sub, "balance", "print this shard's files (collection on stdin)")
    balance.add_argument("--durations", default=None)
    balance.add_argument("--shard", type=int, default=None)
    balance.add_argument("--total", type=int, default=None)
    _lane_command(sub, "collect-store", "store the lane's shared collection (raw pytest output on stdin)").add_argument(
        "--out", default=None
    )
    _lane_command(sub, "collect-load", "print the lane's validated shared collection").add_argument(
        "--file", default=None
    )
    return parser


def _lane_command(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], name: str, help_text: str
) -> argparse.ArgumentParser:
    command = sub.add_parser(name, help=help_text)
    command.add_argument("--lane", default="lane", help="lane name; namespaces every per-run artifact")
    return command


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.cmd == "record":
        return cmd_record(args)
    if args.cmd == "snapshot":
        return cmd_snapshot(args)
    if args.cmd == "snapshot-path":
        print(default_run_file(args.root, args.lane))
        return 0
    if args.cmd == "collect-store":
        out = Path(args.out) if args.out else default_collection_file(args.root, args.lane)
        return collection.store(sys.stdin.read(), out)
    if args.cmd == "collect-load":
        return collection.load(Path(args.file) if args.file else default_collection_file(args.root, args.lane))
    return cmd_balance(args)


if __name__ == "__main__":
    raise SystemExit(main())
