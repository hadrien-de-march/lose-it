#!/usr/bin/env python3
"""Refuse a deploy candidate whose shard is STILL RED on the branch: never re-dispatch into a red nobody fixed.

A shard is still red when its NEWEST job on the branch tip or an ancestor (read at any age by
``deploy_evidence_shards.read_newest_per_shard``, the red guard the evidence gate and the proof refresher
already share) concluded ``failure`` or ``timed_out``. A later green job of the shard clears it: that is how
a fix lands. Every refusal names the shard, its run and how to clear it.

Exits (the refresher's, so a caller reads one set):

* ``0`` -- no wanted shard is red; the candidate may be dispatched;
* ``4`` -- at least one wanted shard is red; each is printed on stderr with its run URL;
* ``3`` -- the run state is UNREADABLE; it is never read as a pass.

``--shards`` names EXACT shard job names (comma-separated); empty means every shard the newest runs carry.
The helper reads and judges only; dispatching stays with its callers (``deploy_proof_refresher.py``).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deploy_evidence_shards as shards  # noqa: E402
from deploy_evidence_api import EvidenceUnavailableError, configure_reads_from  # noqa: E402
from deploy_evidence_config import CONFIG_PATH, EvidenceConfig, load  # noqa: E402

RED = frozenset({"failure", "timed_out"})
MATRIX_SCRIPT = Path(__file__).resolve().parent / "deploy_candidate_matrix.py"
CLEAR_HINT = ("a later green run of this shard clears it: run the fix branch's shard, or wait for the merged "
              "fix's run (a bare re-dispatch of the same red proves nothing)")


@dataclass(frozen=True)
class StillRed:
    shard: str
    run_id: int
    head_sha: str
    url: str

    def describe(self) -> str:
        return f"`{self.shard}` red in run {self.run_id} ({self.url}) at {self.head_sha[:12] or 'unknown head'}"


def still_red(newest: tuple[shards.ShardJob, ...], wanted: tuple[str, ...] = ()) -> tuple[StillRed, ...]:
    """The ``wanted`` shards (all when empty) whose NEWEST job is red, by shard name."""
    newest_of: dict[str, shards.ShardJob] = {}
    for job in newest:
        if job.name not in newest_of or job.run_id > newest_of[job.name].run_id:
            newest_of[job.name] = job
    return tuple(StillRed(job.name, job.run_id, job.head_sha, job.url) for name, job in sorted(newest_of.items())
                 if job.conclusion in RED and (not wanted or name in wanted))


def refusals(reds: tuple[StillRed, ...]) -> list[str]:
    """One refusal line per still-red shard, naming the shard, its run and how to clear it."""
    return [f"STILL RED (not dispatched): {red.describe()}; {CLEAR_HINT}" for red in reds]


def require_checkout_at(tip: str, root: Path = MATRIX_SCRIPT.parents[1]) -> None:
    """Raise (UNREADABLE) unless the checkout ``root`` is at commit ``tip`` with no tracked change.

    Shard numbers read from this checkout's matrix are dispatched on the branch, whose own matrix gives them their
    meaning: at another commit the same number may be another shard, the red one included.
    """
    for args, expected in ((("rev-parse", "HEAD"), tip), (("status", "--porcelain", "--untracked-files=no"), "")):
        command = f"git -C {root} {' '.join(args)}"
        try:
            proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)
        except OSError as exc:
            raise EvidenceUnavailableError(f"`{command}` could not start: {exc}") from exc
        if proc.returncode != 0:
            raise EvidenceUnavailableError(f"`{command}` exited {proc.returncode}: {proc.stderr.strip()[:300]}")
        if proc.stdout.strip() != expected:
            raise EvidenceUnavailableError(
                f"the shard numbers of {tip} cannot be read from this checkout: `{command}` answered "
                f"{proc.stdout.strip()[:300]!r}, expected {expected!r}; run it from a clean checkout of that commit")


def shard_numbers(names: tuple[str, ...], matrix_script: Path = MATRIX_SCRIPT) -> tuple[int, ...]:
    """The ``shards=`` input numbers of the shard job ``names``, from the repo's own matrix script.

    An unreadable matrix, or a name the matrix does not declare, raises (UNREADABLE): a targeted dispatch is
    never widened to the whole matrix, which would re-run the red shard it was meant to skip.
    """
    proc = subprocess.run([sys.executable, str(matrix_script)], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise EvidenceUnavailableError(f"{matrix_script.name} exited {proc.returncode}: {proc.stderr.strip()[:300]}")
    lines = [line for line in proc.stdout.splitlines() if line.startswith("matrix=")]
    if len(lines) != 1:
        raise EvidenceUnavailableError(f"{matrix_script.name} printed {len(lines)} `matrix=` lines, expected one")
    rows = json.loads(lines[0].removeprefix("matrix="))
    by_job = {str(row["job"]): int(row["shard"]) for row in rows}
    unknown = sorted(name for name in names if name not in by_job)
    if unknown:
        raise EvidenceUnavailableError(f"{matrix_script.name} declares no shard job {unknown}")
    return tuple(sorted(by_job[name] for name in names))


def check(config: EvidenceConfig, wanted: tuple[str, ...], now: datetime) -> tuple[StillRed, ...]:
    """The wanted shards still red on ``config.branch``'s tip; an unreadable history raises."""
    from deploy_proof_refresher import branch_tip  # noqa: PLC0415 - the refresher imports this module

    return still_red(shards.read_newest_per_shard(config, branch_tip(config), now), wanted)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--shards", default="", help="comma-separated EXACT shard job names (empty = every shard)")
    args = parser.parse_args(argv)
    wanted = tuple(name.strip() for name in str(args.shards).split(",") if name.strip())
    config = load(args.config)
    configure_reads_from(config)
    try:
        reds = check(config, wanted, datetime.now(UTC))
    except EvidenceUnavailableError as exc:
        print(f"deploy-candidate-still-red: UNREADABLE, nothing may be dispatched: {exc}", file=sys.stderr)
        return 3
    for line in refusals(reds):
        print(f"deploy-candidate-still-red: {line}", file=sys.stderr)
    if reds:
        return 4
    print("deploy-candidate-still-red: no wanted shard is red; the candidate may be dispatched")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
