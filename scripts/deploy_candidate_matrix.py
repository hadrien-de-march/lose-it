#!/usr/bin/env python3
"""Emit the shard matrix of ``.github/workflows/deploy-candidate.yml`` (its ``plan`` job).

Reads the DECLARED partition of loseit's one shard lane through the canonical
``suite-shards`` scripts beside this file, proves it tiles every test file
(``--verify``: a file in no shard or in two is a red ``plan``, never a shard
that silently skips it), and prints two ``GITHUB_OUTPUT`` lines:

* ``total=<N>`` -- the declared shard count every row passes as ``--of``;
* ``matrix=<json>`` -- ``[{"shard": k, "job": "pytest · <theme>"}, ...]``,
  every shard, or only those named by ``--shards 3,7``.

A ``--shards`` value naming no declared shard is refused, never an empty
matrix that reads as a green run of nothing.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
SHARD_CLI = SCRIPTS / "suite_shard_files.py"


def _shard_cli(*args: str) -> str:
    result = subprocess.run(
        [sys.executable, str(SHARD_CLI), *args], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise SystemExit(
            f"deploy_candidate_matrix: `suite_shard_files.py {' '.join(args)}` exited {result.returncode}:\n"
            f"{result.stdout}{result.stderr}"
        )
    return result.stdout


def declared_shards(lane: str) -> list[dict[str, object]]:
    """Every declared shard of ``lane``, as ``{"shard": k, "job": name, "assignment": digest}`` rows in order.

    ``assignment`` is the shard's assignment digest (``suite_shard_theme_cli.assignment_digest``): the shard job
    names a step after it and fails unless its own emission hashes to it, so the deploy-evidence partition fence
    reads what the job ran from the jobs listing it already fetches (OPERATOR RULING 2026-11-09).
    """
    rows = [json.loads(line) for line in _shard_cli("--lane", lane, "--list-shards").splitlines() if line.strip()]
    if not rows:
        raise SystemExit(f"deploy_candidate_matrix: lane {lane!r} declares no shard")
    digests = json.loads(_shard_cli("--lane", lane, "--assignment"))
    missing = sorted(str(row["job"]) for row in rows if str(row["job"]) not in digests)
    if missing:
        raise SystemExit(f"deploy_candidate_matrix: no assignment digest for the declared shard(s) {missing}")
    # `--list-shards` spells each shard "k/N"; the matrix row carries k.
    return [{"shard": int(str(row["shard"]).split("/", 1)[0]), "job": str(row["job"]),
             "assignment": str(digests[str(row["job"])])} for row in rows]


def select(rows: list[dict[str, object]], wanted: str) -> list[dict[str, object]]:
    """``rows`` filtered to the comma-separated shard numbers in ``wanted`` (empty = all)."""
    if not wanted.strip():
        return rows
    try:
        numbers = {int(token) for token in wanted.split(",") if token.strip()}
    except ValueError as exc:
        raise SystemExit(
            f"deploy_candidate_matrix: --shards {wanted!r} is not a comma-separated list of numbers"
        ) from exc
    unknown = sorted(numbers - {int(str(row["shard"])) for row in rows})
    if unknown or not numbers:
        raise SystemExit(f"deploy_candidate_matrix: --shards {wanted!r} names no declared shard {unknown}; "
                         f"declared 1..{len(rows)}")
    return [row for row in rows if row["shard"] in numbers]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--lane", default="unit")
    parser.add_argument("--shards", default="", help="comma-separated shard numbers (empty = all)")
    args = parser.parse_args(argv)
    rows = declared_shards(args.lane)
    _shard_cli("--lane", args.lane, "--verify", "--of", str(len(rows)))
    print(f"total={len(rows)}")
    print(f"matrix={json.dumps(select(rows, args.shards), ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
