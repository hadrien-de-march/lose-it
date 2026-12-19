#!/usr/bin/env python3
"""ci_janitor_shared_read.py - sweep 2's "head covered" answer from ONE shared run listing.

Sweep 2 of ``scripts/ci-janitor-sweeps.sh`` asks, for EVERY open PR head, whether the head has
a CI run that is not cancelled. Today it asks with one paginated REST read per head
(``count_non_cancelled_exact_head_ci_runs``, ``actions/runs?head_sha=<sha>``), so a board of N
open PRs spends N or more calls per tick, most of which only prove "nothing to do". All
consumers share one 5,000/h bucket per account (hstack#4342, port of lose-it's
``ci_janitor_shared_read``).

This module answers the same question for every head from the first pages of ONE listing of
the CI workflow's pull_request runs, newest first, read once per tick. It only ever answers
"covered" or "probe":

* ``covered``: the listing holds a run that the per-head probe's own predicate counts as
  coverage (same workflow path, same head SHA and branch, attributed to this PR by number or by
  head repository, and live or completed with a conclusion other than cancelled). The probe would
  count at least 1, so sweep 2 has nothing to do for the head and skips the probe.
* ``probe``: anything else. A head absent from the listing, one whose only runs are cancelled
  (coverage then depends on a jobs read, which only the probe does), one with a run completed with
  no conclusion (the probe fails loud on it), one holding a run an earlier sweep cancelled this
  tick (the listing may still show it live), and one covered only by a workflow_dispatch run.
  A head is NEVER declared runless from here, and no cancel, rerun or dispatch decision is ever
  made from this listing: those still come from the per-head probes.

The pages are a prefix of a newest-first list, so a run in them is a run the per-head probe
sees too; truncation can only turn an answer into "probe". A malformed page, a short page
followed by another page, a page over its declared size, a run that is not a pull_request run, one
run read twice with different fields or a malformed open-PR row makes the whole read unusable
(exit 2) and every head takes today's probe.

Usage (stdin: the pages' JSON values, concatenated):
    ci_janitor_shared_read.py covered-heads --per-page 100 --rows-file <open PR rows> \
        --exclude-runs "<run id> <run id>"
Prints ``covered <pr> <run id>`` and ``probe <pr> <reason>`` lines, one per open PR row.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

#: The workflow file the per-head probe counts (``count_non_cancelled_exact_head_ci_runs`` in
#: ci-janitor-sweeps-run-probes.sh); a test pins the two to the same path.
CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
LIVE_STATUSES = frozenset({"pending", "queued", "in_progress", "requested", "waiting"})
_SHA = re.compile(r"^[0-9a-f]{40}$")
_RUN_KEYS = ("id", "path", "event", "status", "conclusion", "head_sha", "head_branch", "head_repo", "prs")


class SharedReadError(Exception):
    """The shared listing or the open-PR rows cannot be trusted; every head takes the probe."""


@dataclass(frozen=True)
class Run:
    run_id: int
    path: str
    status: str
    conclusion: str | None
    head_sha: str
    head_branch: str
    head_repo: str
    prs: tuple[int, ...]


@dataclass(frozen=True)
class OpenPr:
    number: int
    sha: str
    branch: str
    head_repo: str


def _positive_int(value: object, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise SharedReadError(f"{what} {value!r} is not a positive integer")
    return value


def _text(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise SharedReadError(f"{what} {value!r} is not a string")
    return value


def parse_run(value: object) -> Run:
    """One projected run, refused unless every field has its declared shape."""
    if not isinstance(value, dict) or any(key not in value for key in _RUN_KEYS):
        raise SharedReadError(f"a run is not an object carrying {_RUN_KEYS}: {value!r:.200}")
    run_id = _positive_int(value["id"], "run id")
    if value["event"] != "pull_request":
        raise SharedReadError(f"run {run_id} is a {value['event']!r} run in a pull_request listing")
    sha = _text(value["head_sha"], f"run {run_id} head_sha")
    if not _SHA.match(sha):
        raise SharedReadError(f"run {run_id} head_sha {sha!r} is not a 40-hex sha")
    conclusion = value["conclusion"]
    if conclusion is not None:
        conclusion = _text(conclusion, f"run {run_id} conclusion")
    prs = value["prs"]
    if not isinstance(prs, list):
        raise SharedReadError(f"run {run_id} prs {prs!r} is not a list")
    return Run(
        run_id, _text(value["path"], f"run {run_id} path").split("@")[0],
        _text(value["status"], f"run {run_id} status"), conclusion, sha,
        _text(value["head_branch"], f"run {run_id} head_branch"),
        _text(value["head_repo"], f"run {run_id} head_repo"),
        tuple(_positive_int(number, f"run {run_id} pull request number") for number in prs),
    )


def parse_page(value: object) -> list[Run]:
    """One page: ``{"n": <workflow_runs length>, "runs": [<projected run>, ...]}``."""
    if not isinstance(value, dict):
        raise SharedReadError(f"a page is not an object: {value!r:.200}")
    count, runs = value.get("n"), value.get("runs")
    if not isinstance(count, int) or isinstance(count, bool) or not isinstance(runs, list):
        raise SharedReadError(f"a page lacks an integer n and a runs list: {value!r:.200}")
    if count != len(runs):
        raise SharedReadError(f"a page declares n={count} but carries {len(runs)} runs")
    return [parse_run(run) for run in runs]


def parse_pages(text: str) -> list[list[Run]]:
    """Every JSON value on stdin is one page, in the order the pages were read."""
    decoder, pos = json.JSONDecoder(), 0
    pages: list[list[Run]] = []
    while True:
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if pos >= len(text):
            break
        try:
            value, pos = decoder.raw_decode(text, pos)
        except json.JSONDecodeError as exc:
            raise SharedReadError(f"page {len(pages) + 1} is not JSON: {exc}") from exc
        pages.append(parse_page(value))
    if not pages:
        raise SharedReadError("no page was read")
    return pages


def check_prefix(pages: list[list[Run]], per_page: int) -> None:
    """The pages must be a contiguous newest-first prefix of the listing."""
    for index, page in enumerate(pages):
        if len(page) > per_page:
            raise SharedReadError(f"page {index + 1} holds {len(page)} runs, over per_page={per_page}")
        if len(page) < per_page and index < len(pages) - 1:
            raise SharedReadError(f"page {index + 1} is short ({len(page)} < {per_page}), yet page {index + 2} was read")


def distinct_runs(pages: list[list[Run]]) -> list[Run]:
    """Every run once, newest first; a run read twice must read identically."""
    by_id: dict[int, Run] = {}
    for run in (run for page in pages for run in page):
        if by_id.setdefault(run.run_id, run) != run:
            raise SharedReadError(f"run {run.run_id} was read twice with different fields")
    return sorted(by_id.values(), key=lambda item: -item.run_id)


def parse_rows(text: str) -> list[OpenPr]:
    """Open-PR rows ``<number> <40-hex sha> <branch> <head repo> <updated_at>``, one per line."""
    rows: list[OpenPr] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = line.split(" ")
        if len(fields) != 5 or not fields[0].isdigit() or not _SHA.match(fields[1]) or not all(fields[2:]):
            raise SharedReadError(f"open-PR row {line!r} is not '<number> <sha> <branch> <head repo> <updated_at>'")
        rows.append(OpenPr(int(fields[0]), fields[1], fields[2], fields[3]))
    return rows


def attributed(run: Run, pr: OpenPr) -> bool:
    """The per-head probe's own pull_request predicate (workflow, head, branch, PR or head repository)."""
    if run.path != CI_WORKFLOW_PATH or run.head_sha != pr.sha or run.head_branch != pr.branch:
        return False
    if run.prs:
        return pr.number in run.prs
    return run.head_repo.lower() == pr.head_repo.lower()


def decide_head(runs: list[Run], pr: OpenPr, exclude: frozenset[int]) -> tuple[str, str]:
    """``("covered", <run id>)`` only when the per-head probe must count >= 1, else ``("probe", <reason>)``."""
    mine = [run for run in runs if attributed(run, pr)]
    if not mine:
        return "probe", "no pull_request CI run of this head in the listing"
    if any(run.run_id in exclude for run in mine):
        return "probe", "a run of this head was cancelled earlier this tick; the listing may still show it live"
    if any(run.status == "completed" and run.conclusion is None for run in mine):
        return "probe", "a run of this head is completed with no conclusion; the head-run probe reports it"
    for run in mine:
        if run.status in LIVE_STATUSES or (run.status == "completed" and run.conclusion != "cancelled"):
            return "covered", str(run.run_id)
    return "probe", "every run of this head in the listing is cancelled (coverage needs the jobs read)"


def covered_heads(
    pages: list[list[Run]], rows: list[OpenPr], *, per_page: int, exclude: frozenset[int]
) -> list[tuple[int, str, str]]:
    """``(pr, verdict, detail)`` for every open PR row, in the given order."""
    check_prefix(pages, per_page)
    runs = distinct_runs(pages)
    return [(pr.number, *decide_head(runs, pr, exclude)) for pr in rows]


def _int_tokens(text: str, flag: str) -> frozenset[int]:
    tokens = text.split()
    if not all(token.isdigit() for token in tokens):
        raise SharedReadError(f"{flag} must be space-separated run ids, got {text!r}")
    return frozenset(int(token) for token in tokens)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="command", required=True)
    covered = sub.add_parser("covered-heads")
    covered.add_argument("--per-page", type=int, required=True)
    covered.add_argument("--rows-file", type=Path, required=True)
    covered.add_argument("--exclude-runs", default="")
    args = parser.parse_args(argv)
    try:
        if args.per_page <= 0:
            raise SharedReadError("--per-page must be positive")
        exclude = _int_tokens(args.exclude_runs, "--exclude-runs")
        rows = parse_rows(args.rows_file.read_text(encoding="utf-8"))
        answers = covered_heads(parse_pages(sys.stdin.read()), rows, per_page=args.per_page, exclude=exclude)
    except (SharedReadError, OSError) as exc:
        print(f"ci_janitor_shared_read: {exc}", file=sys.stderr)
        return 2
    for number, verdict, detail in answers:
        print(f"{verdict} {number} {detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
