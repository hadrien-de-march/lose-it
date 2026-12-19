#!/usr/bin/env python3
"""The durable record of what a focus-waiver merge merged WITHOUT proving.

Ported from QTP (OPERATOR RULING 2026-09-17 there; hstack's own ruling of
2026-09-16 is the same shape): under an ACTIVE focus window the review is the
gate, so a lane that is PRESENT and RED on the head no longer refuses the
merge. Every row the ruling disarmed still RUNS and still PRINTS -- but with the
refusal gone, stderr is a stream nobody re-reads. The only way anyone finds
these merges afterwards is if the wrapper WROTE THEM DOWN. That is this module.

One append-only JSONL file (``focus_review.unproven_ledger_path``, default
``~/.hstack/waiver-merge-unproven.jsonl``, shared by every consumer on a host,
so each row names its repository), one object per line, newest last.
``record`` appends and ``report`` reads. The path is always passed explicitly:
``scripts/focus-aware-merge.sh`` resolves it from the BASE-owned config.

A ledger WRITE FAILURE NEVER blocks a merge -- the merge has already landed
when ``record`` runs, so a bookkeeping failure is announced loudly and the
command still exits 0.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
from pathlib import Path

#: The closed set of causes. An unknown cause is REFUSED rather than written,
#: because a sweep that greps for a cause it has never seen finds nothing and
#: reads that as "no such merges happened".
CAUSES = frozenset(
    {
        #: A lane was PRESENT and genuinely FAILED/CANCELLED on this head (no
        #: SUCCESS twin) and a focus-waiver merge took it over anyway.
        "red_lane_waived",
        #: focus_review.stale_map_advisory (opt-in): the stale-map proof PROVED
        #: the head's derived map stale and the merge proceeded anyway.
        "coverage_map_stale",
        #: focus_review.stale_map_advisory (opt-in): the stale-map proof was not
        #: configured or reached no verdict, and the merge proceeded anyway.
        "coverage_map_unprovable",
    }
)


def refuse_unknown_cause(cause: str) -> bool:
    """True (and loud) when ``cause`` is outside CAUSES -- nothing is written then."""
    if cause in CAUSES:
        return False
    print(
        f"waiver-merge-ledger: REFUSING to record an unknown cause {cause!r} -- known causes are "
        f"{sorted(CAUSES)}. Nothing was written, so a sweep will NOT see this merge: add the cause to CAUSES.",
        file=sys.stderr,
    )
    return True


def append_row(target: Path, row: dict[str, object]) -> str:
    """Append one row. Returns "" on success, or the failure to announce."""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError as exc:
        return str(exc)
    return ""


def record(*, ledger: Path, repo: str, pr: str, head: str, cause: str, detail: str) -> int:
    """Append one row. Announces every failure and still exits 0 (2 on an unknown cause)."""
    if refuse_unknown_cause(cause):
        return 2
    at = _dt.datetime.now(_dt.timezone.utc).isoformat()
    row = {"at": at, "repo": repo, "pr": pr, "head": head, "cause": cause, "detail": detail, "pid": os.getpid()}
    failure = append_row(ledger, row)
    if failure:
        print(
            f"waiver-merge-ledger: WARNING -- could not record {repo} PR #{pr} head {head} cause={cause} "
            f"to {ledger}: {failure}. The merge is UNAFFECTED, but it will NOT be findable by a later sweep.",
            file=sys.stderr,
        )
        return 0
    print(f"waiver-merge-ledger: recorded {repo} PR #{pr} head {head} cause={cause} -> {ledger}", file=sys.stderr)
    return 0


def read_rows(target: Path) -> tuple[list[dict[str, object]], list[str]]:
    """(rows, unreadable-line descriptions) of the ledger file."""
    rows: list[dict[str, object]] = []
    bad: list[str] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            bad.append(f"{exc}: {line[:200]!r}")
            continue
        if isinstance(parsed, dict):
            rows.append(parsed)
        else:
            bad.append(f"not an object: {line[:200]!r}")
    return rows, bad


def format_row(row: dict[str, object]) -> str:
    """One human line per ledger row."""
    return "  {at}  {repo} PR #{pr}  head {head}  cause={cause}  {detail}".format(
        **{key: row.get(key, "?") for key in ("at", "repo", "pr", "head", "cause")},
        detail=row.get("detail", ""),
    )


def report(*, ledger: Path, limit: int) -> int:
    """Print the ledger newest-first. Exit 1 when it holds any row, 2 when unreadable.

    A non-zero exit on a NON-EMPTY ledger is the point: a sweep learns "there are
    unproven waiver merges to look at" without parsing anything. Nothing consumes
    it as a gate.
    """
    if not ledger.exists():
        print(f"waiver-merge-ledger: no ledger at {ledger} -- no unproven waiver merges recorded.")
        return 0
    try:
        rows, bad = read_rows(ledger)
    except OSError as exc:
        print(f"waiver-merge-ledger: could not read {ledger}: {exc}", file=sys.stderr)
        return 2
    for line in bad:
        print(f"waiver-merge-ledger: UNREADABLE row in {ledger} -- {line}", file=sys.stderr)
    if not rows:
        print(f"waiver-merge-ledger: {ledger} holds no rows.")
        return 2 if bad else 0
    print(f"waiver-merge-ledger: {len(rows)} unproven waiver merge(s) in {ledger}, newest first:")
    for row in list(reversed(rows))[:limit]:
        print(format_row(row))
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="append one unproven-waiver-merge row")
    rec.add_argument("--ledger", required=True, type=Path)
    rec.add_argument("--repo", required=True)
    rec.add_argument("--pr", required=True)
    rec.add_argument("--head", required=True)
    rec.add_argument("--cause", required=True)
    rec.add_argument("--detail", default="")
    rep = sub.add_parser("report", help="print the ledger, newest first")
    rep.add_argument("--ledger", required=True, type=Path)
    rep.add_argument("--limit", type=int, default=50)
    args = parser.parse_args(argv)
    if args.command == "record":
        return record(
            ledger=args.ledger, repo=args.repo, pr=args.pr, head=args.head, cause=args.cause, detail=args.detail
        )
    return report(ledger=args.ledger, limit=args.limit)


if __name__ == "__main__":
    sys.exit(main())
