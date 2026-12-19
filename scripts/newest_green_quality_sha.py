#!/usr/bin/env python3
"""Name the newest first-parent commit of the deploy branch whose EXACT-SHA ``quality`` is already green.

A deploy (for hstack itself: a release) must start shipping within the Phase 0 budget, and a ``quality`` run
takes minutes. The branch tip usually has no verdict yet, because pushes supersede each other, so a SHA picked by
hand from the tip makes the gate dispatch a run and wait. This tool picks the SHA whose verdict already exists, so
Phase 0 waits on nothing. Port of the reference consumer's ``newest_green_quality_sha`` (hstack#4341).

* It reads the tip of ``branch`` and its recent history through the group's GitHub reader
  (``deploy_evidence_api``: ETag cache, rate-limit wait), then follows ONLY the first parent of each commit, at
  most ``--limit`` commits (default the config's ``newest_green_scan_limit``, 20). The second parent of a merge
  commit is never walked.
* A commit is green when ``ensure_exact_quality_decide.decide`` says DONE for it: the very rule
  ``ensure_exact_quality`` and the deploy gate apply. A quality run still live, red or cancelled is not green, and a
  green on an ANCESTOR never counts for a descendant.
* Commits are judged :data:`OBSERVE_WORKERS` at a time, in order, so a slow GitHub costs one round trip per batch.
  The answer is always the NEWEST green commit of the walk, whatever order the reads finish in.
* The tool starts nothing and dispatches nothing. Pick the SHA it names ONCE and keep it for the whole deploy.

Exit codes:
  0  found: the SHA is printed (``--json`` for the machine form)
  1  none of the first ``--limit`` first-parent commits has a green exact-SHA quality; the message names the limit
  2  UNREADABLE: the config, the credential, GitHub or an answer could not be read, or the usage is wrong. NEVER read as "none".
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ensure_exact_quality as quality  # noqa: E402
from deploy_evidence_api import (  # noqa: E402
    EvidenceUnavailableError,
    as_list,
    as_mapping,
    configure_reads_from,
    field_text,
    gh_api,
)
from deploy_evidence_config import CONFIG_PATH, EvidenceConfig, EvidenceConfigError, load  # noqa: E402
from deploy_evidence_gh import GhCredentialError  # noqa: E402
from ensure_exact_quality_decide import Action, QualityRun, decide  # noqa: E402

EXIT_FOUND = 0
EXIT_NONE = 1
EXIT_UNREADABLE = 2
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
#: Commits judged at once. Judging one takes two or three sequential GitHub reads (about 3 s each round on the
#: measured network), so one commit at a time cost 78 s on hstack's own main; four at once stays far below GitHub's
#: secondary limit on concurrent requests.
OBSERVE_WORKERS = 4
#: GitHub serves at most 100 commits to a listing page.
LISTING_PAGE = 100


@dataclass(frozen=True)
class Commit:
    """One commit of the walk: its SHA, its FIRST parent (``None`` at the root) and when it was committed."""

    sha: str
    parent: str | None
    committed_epoch: int


@dataclass(frozen=True)
class Found:
    commit: Commit
    commits_behind: int
    tip: str
    run: QualityRun

    def age_minutes(self, now_epoch: float) -> int:
        return int((now_epoch - self.commit.committed_epoch) // 60)

    def as_json(self, now_epoch: float) -> dict[str, object]:
        return {"sha": self.commit.sha, "tip": self.tip, "commits_behind": self.commits_behind,
                "commit_age_minutes": self.age_minutes(now_epoch), "quality_run_url": self.run.run_url,
                "quality_job_url": self.run.job_url}

    def line(self, now_epoch: float) -> str:
        return (f"newest-green-quality: {self.commit.sha} - {self.commits_behind} first-parent commit(s) behind "
                f"tip {self.tip[:12]}, committed {self.age_minutes(now_epoch)} min ago; exact-SHA quality green: "
                f"{self.run.label()}. Ship this ONE SHA and do not retarget it.")


@dataclass(frozen=True)
class Scan:
    """What a walk saw: the match (if any), the commits examined and the tip it started from."""

    found: Found | None
    examined: int
    tip: str
    reached_root: bool


ReadChain = Callable[[EvidenceConfig, int], list[Commit]]
Observe = Callable[[EvidenceConfig, str], tuple[QualityRun, ...]]
Api = Callable[..., object]


def _sha(value: str | None, what: str) -> str:
    if value is None or not _FULL_SHA.match(value):
        raise EvidenceUnavailableError(f"{what} is {value!r}, expected a full 40-character lowercase SHA")
    return value


def _first_parent(row: dict[str, object], path: str) -> str | None:
    parents = as_list(row.get("parents"), f"{path} .parents")
    if not parents:
        return None
    first = as_mapping(parents[0], f"{path} .parents[0]")
    return _sha(field_text(first, "sha", f"{path} .parents[0]"), f"{path} .parents[0].sha")


def _committed_epoch(row: dict[str, object], path: str) -> int:
    commit = as_mapping(row.get("commit"), f"{path} .commit")
    when = field_text(as_mapping(commit.get("committer"), f"{path} .commit.committer"), "date", path)
    try:
        committed = datetime.fromisoformat(str(when))
    except ValueError as exc:
        raise EvidenceUnavailableError(f"{path}: committer date {when!r} is not an ISO 8601 time") from exc
    if committed.tzinfo is None:
        raise EvidenceUnavailableError(f"{path}: committer date {when!r} has no UTC offset")
    return int(committed.timestamp())


def parse_commit(row: object, path: str) -> Commit:
    """One commit row of the GitHub API with its FIRST parent only; a malformed row raises naming ``path``."""

    mapping = as_mapping(row, path)
    return Commit(_sha(field_text(mapping, "sha", path), f"{path} .sha"), _first_parent(mapping, path),
                  _committed_epoch(mapping, path))


def read_commit(config: EvidenceConfig, ref: str, *, api: Api = gh_api) -> Commit:
    """The commit ``ref`` (a branch name or a SHA); any unreadable answer raises."""

    path = f"repos/{config.repo}/commits/{ref}"
    return parse_commit(api(path, login=config.github_login), path)


def first_parent_chain(config: EvidenceConfig, limit: int, *, api: Api = gh_api) -> list[Commit]:
    """The branch tip and up to ``limit`` - 1 first-parent ancestors, newest first.

    One listing call serves the walk; a first parent that the listing does not hold (a merge commit's side
    history crowds a page) is read on its own, so the chain is the first-parent chain whatever the listing holds.
    """

    path = f"repos/{config.repo}/commits?sha={config.branch}&per_page={min(limit, LISTING_PAGE)}"
    rows = as_list(api(path, login=config.github_login), path)
    commits = [parse_commit(row, f"{path} [{index}]") for index, row in enumerate(rows)]
    if not commits:
        raise EvidenceUnavailableError(f"{path} listed no commit")
    listing = {commit.sha: commit for commit in commits}
    commit = commits[0]
    chain = [commit]
    while commit.parent is not None and len(chain) < limit:
        commit = listing.get(commit.parent) or read_commit(config, commit.parent, api=api)
        chain.append(commit)
    return chain


def green_run(config: EvidenceConfig, sha: str, observe: Observe) -> QualityRun | None:
    """The green exact-SHA quality run of ``sha``, by the SAME rule the deploy gate applies, else ``None``."""

    decision = decide(sha, observe(config, sha), dispatched=False, baseline=frozenset())
    return decision.run if decision.action is Action.DONE else None


def find_newest(config: EvidenceConfig, chain: Sequence[Commit], *, observe: Observe,
                workers: int = OBSERVE_WORKERS) -> Scan:
    """Judge ``chain`` (newest first) ``workers`` commits at a time; the first green in chain order wins."""

    tip = chain[0].sha
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for start in range(0, len(chain), workers):
            batch = chain[start:start + workers]
            for offset, run in enumerate(pool.map(lambda commit: green_run(config, commit.sha, observe), batch)):
                if run is not None:
                    return Scan(Found(batch[offset], start + offset, tip, run), start + offset + 1, tip, False)
    return Scan(None, len(chain), tip, chain[-1].parent is None)


def none_message(config: EvidenceConfig, scan: Scan, limit: int) -> str:
    where = "the history ended" if scan.reached_root else f"the limit N={limit} was reached"
    return (f"newest-green-quality: NONE of the newest {scan.examined} first-parent commit(s) of {config.branch} "
            f"(tip {scan.tip}) has a green exact-SHA `{config.quality_job}` ({where}). Get a verdict on the SHA "
            f"you want: `python3 scripts/ensure_exact_quality.py --sha {scan.tip}`, or raise --limit.")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0] if __doc__ else None)
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="rendered deploy_evidence_config.json")
    parser.add_argument("--limit", type=int, default=None,
                        help="first-parent commits to examine from the tip (default: newest_green_scan_limit)")
    parser.add_argument("--json", action="store_true", help="print one JSON object on stdout")
    return parser


def _unreadable(cause: object) -> int:
    print(f"newest-green-quality: UNREADABLE: {cause} - this is NOT \"no green SHA\"; fix the cause and ask again.",
          file=sys.stderr)
    return EXIT_UNREADABLE


def main(argv: list[str] | None = None, *, read: ReadChain = first_parent_chain, observe: Observe = quality.observe,
         now: Callable[[], float] = time.time) -> int:
    # A bulk reader (hstack#3983): one walk reads a listing per commit, so it meets the bulk quota floor.
    os.environ.setdefault("HSTACK_GH_CLASS", "bulk")
    parser = _parser()
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error(f"--limit must be a positive integer, got {args.limit}")
    try:
        config = load(args.config)
        configure_reads_from(config)
        limit = config.newest_green_scan_limit if args.limit is None else int(args.limit)
        scan = find_newest(config, read(config, limit), observe=observe)
    except (EvidenceConfigError, EvidenceUnavailableError, GhCredentialError) as exc:
        return _unreadable(exc)
    if scan.found is None:
        print(none_message(config, scan, limit), file=sys.stderr)
        return EXIT_NONE
    print(json.dumps(scan.found.as_json(now())) if args.json else scan.found.line(now()))
    return EXIT_FOUND


if __name__ == "__main__":
    raise SystemExit(main())
