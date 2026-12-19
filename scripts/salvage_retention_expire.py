"""Is a salvage entry provably redundant? For ``scripts/salvage_retention.py``.

An entry may go only when ALL of these are proven; anything that cannot be read KEEPS it, named:

- its uncommitted payload is empty (``salvage_retention_entries.Provenance.payload_empty``): no patch bytes, no saved
  untracked file. A patch is work that exists nowhere else, whatever happened to the branch, so it is kept (compressed);
- its recorded head is held elsewhere: an ancestor of the repo's ``refs/remotes/origin/main``, OR the head of a PR that
  is MERGED or CLOSED on GitHub (GitHub keeps a closed PR's head). One ``gh`` read per (repo, branch), cached for the
  tick. An OPEN PR on that head keeps it.

The age (7 days by default) and the "nobody holds it open" checks are the caller's.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from salvage_retention_compress import LookFailedError
from salvage_retention_entries import Provenance

GIT_SECONDS = 60  # UNVALIDATED: one local git read
GH_SECONDS = 60  # UNVALIDATED: one GitHub read
SLUG = re.compile(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$")
REDUNDANT, HELD, UNPROVABLE = "redundant", "held", "unprovable"


@dataclass(frozen=True)
class Verdict:
    state: str  # REDUNDANT (may go), HELD (kept: the work is only here), UNPROVABLE (kept and named)
    why: str


@dataclass
class Prover:
    """The git and gh reads of one tick; ``gh`` answers are cached per (slug, branch)."""

    gh: str = "gh"
    git: str = "git"
    _prs: dict[tuple[str, str], list[dict[str, object]] | str] = field(default_factory=dict)
    seconds_left: Callable[[], float] = field(default_factory=lambda: (lambda: float("inf")))

    def _limit(self, cap: float) -> float:
        """The tool cap, cut to the time this tick still has."""
        return min(cap, max(0.0, self.seconds_left()))

    def _git(self, repo: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        timeout = self._limit(GIT_SECONDS)
        if timeout <= 0:
            raise subprocess.TimeoutExpired(self.git, timeout)
        return subprocess.run([self.git, "-C", str(repo), *args], capture_output=True, text=True,
                              timeout=timeout, check=False, input=stdin)

    def on_main(self, repo: Path, head: str) -> bool | str:
        """True/False whether ``head`` is an ancestor of origin/main; a string names why git could not tell."""
        query = f"{head}^{{commit}}"
        check = self._git(repo, "cat-file", "--batch-check=%(objecttype)", stdin=f"{query}\n")
        if check.returncode != 0:  # a moved checkout or a broken repo: the diagnostic is kept, never "missing"
            raise LookFailedError(f"git cat-file in {repo} for {head} exited {check.returncode}: "
                                  f"{check.stderr.strip()[:200]}")
        if check.stderr.strip():  # an object-store error beside any answer, found or missing, is a failed lookup
            raise LookFailedError(f"git cat-file in {repo} for {head} answered with diagnostics: "
                                  f"{check.stderr.strip()[:200]}")
        answer = check.stdout.strip()
        if answer == f"{query} missing":
            return f"commit {head[:12]} is not in {repo}"
        if answer != "commit":
            raise LookFailedError(f"git cat-file in {repo} for {head}: expected commit or missing, got {answer!r}")
        done = self._git(repo, "merge-base", "--is-ancestor", head, "refs/remotes/origin/main")
        if done.returncode in (0, 1):
            return done.returncode == 0
        return f"git merge-base in {repo} exited {done.returncode}: {done.stderr.strip()[:200]}"

    def slug(self, repo: Path) -> str | None:
        done = self._git(repo, "remote", "get-url", "origin")
        match = SLUG.search(done.stdout.strip()) if done.returncode == 0 else None
        return match.group(1) if match else None

    def prs(self, slug: str, branch: str) -> list[dict[str, object]] | str:
        """Every PR whose head branch is ``branch`` (cached); a string names why gh could not answer."""
        key = (slug, branch)
        if key not in self._prs:
            self._prs[key] = self._read_prs(slug, branch)
        return self._prs[key]

    def _read_prs(self, slug: str, branch: str) -> list[dict[str, object]] | str:
        argv = [self.gh, "pr", "list", "--repo", slug, "--head", branch, "--state", "all",
                "--json", "number,state,headRefOid", "--limit", "50"]
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=self._limit(GH_SECONDS),
                                  check=False)
            rows = json.loads(done.stdout) if done.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            return f"gh pr list for {slug} {branch} failed: {exc}"
        if not isinstance(rows, list):
            return f"gh pr list for {slug} {branch} exited {done.returncode}: {done.stderr.strip()[:200]}"
        return [row for row in rows if isinstance(row, dict)]


def _by_pr(prover: Prover, prov: Provenance) -> Verdict:
    """The PR route: a MERGED or CLOSED PR whose head is the recorded head."""
    if prov.repo is None or prov.head is None:
        return Verdict(UNPROVABLE, "no repo or head recorded")
    if not prov.branch:
        return Verdict(HELD, f"head {prov.head[:12]} is not on origin/main and the entry names no branch")
    slug = prover.slug(prov.repo)
    if slug is None:
        return Verdict(UNPROVABLE, f"{prov.repo} has no GitHub origin to look the PR up in")
    rows = prover.prs(slug, prov.branch)
    if isinstance(rows, str):
        raise LookFailedError(rows)
    same = [row for row in rows if row.get("headRefOid") == prov.head]
    if any(row.get("state") == "OPEN" for row in same):
        return Verdict(HELD, f"PR #{same[0].get('number')} on that head is OPEN")
    done = [row for row in same if row.get("state") in ("MERGED", "CLOSED")]
    if done:
        return Verdict(REDUNDANT, f"PR #{done[0].get('number')} on head {prov.head[:12]} is {done[0].get('state')}")
    return Verdict(HELD, f"head {prov.head[:12]} is not on origin/main and no finished PR has it")


def judge(prover: Prover, prov: Provenance) -> Verdict:
    """REDUNDANT only when the payload is empty AND the head is held elsewhere (module text)."""
    if prov.problem:
        return Verdict(UNPROVABLE, prov.problem)
    if prov.failed_record:
        return Verdict(HELD, "a SALVAGE-FAILED record: the salvage-remove sweep reads it to skip an unchanged tree")
    if prov.payload_empty is None:
        return Verdict(UNPROVABLE, "the uncommitted payload's size cannot be read")
    if not prov.payload_empty:
        return Verdict(HELD, "holds uncommitted work (a patch or saved files) that exists nowhere else")
    if prov.repo is None or prov.head is None:
        return Verdict(UNPROVABLE, "no repo or head recorded")
    on_main = prover.on_main(prov.repo, prov.head)
    if isinstance(on_main, str):
        return Verdict(UNPROVABLE, on_main)
    if on_main:
        return Verdict(REDUNDANT, f"head {prov.head[:12]} is on origin/main")
    return _by_pr(prover, prov)
