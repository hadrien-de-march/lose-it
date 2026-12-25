"""``open-pr --apply``: one reviewed ledger pull request for the issues whose source asks for one.

The run claims a worktree, reads every issue, its fact and the open pull requests again, commits ONE new file on a
branch off ``origin/main``, pushes once through ``scripts/pr-push.sh`` and opens the pull request. It never merges and
never closes: the repository's normal gate does. The file and the description are written from that second read, so
they cannot quote evidence that has changed.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Final

from . import ledger_pr, pull_reads
from .closer import Planned, PlanRow
from .gh_read import GraphQL
from .masking import clip
from .model import Source
from .steps import Shell, StaleEvidenceError, StepError, claimed_worktree

#: Who ``pr-push.sh`` records as the pusher when no session is set: launchd sets none.
SESSION_ID: Final = "issue-flow-job"
_PULL_URL: Final = re.compile(r"https://\S+/pull/(\d+)")


@dataclass(frozen=True)
class Desk:
    """What one run works with; ``verify`` reads an issue and its fact again and says why it must stay open."""

    repo: str
    sources: Mapping[str, Source]
    zone: tzinfo
    graphql: GraphQL
    clock: Callable[[], datetime]
    verify: Callable[[Planned], PlanRow | str]
    shell: Shell


def select(desk: Desk, rows: Sequence[PlanRow]) -> ledger_pr.Ledger:
    """What a run would open now. The pull requests are read only when an issue may need one."""
    cleared, now = ledger_pr.ledger_rows(rows, desk.sources), desk.clock()
    if not cleared:
        return ledger_pr.Ledger((), (), now)
    refused = pull_reads.closed_unmerged(desk.repo, ledger_pr.BRANCH_PREFIX, desk.graphql)
    return ledger_pr.select(cleared, pull_reads.open_pulls(desk.repo, desk.graphql), refused, now)


def remeasure(desk: Desk, planned: ledger_pr.Ledger) -> ledger_pr.Ledger:
    """The same ledger from a second read, made now; refused as a whole when any issue no longer belongs in it."""
    fresh: list[PlanRow] = []
    problems: list[str] = []
    for row in planned.rows:
        answer = desk.verify(Planned(row.number, row.source, row.digest, row.verdict.key))
        if isinstance(answer, str):
            problems.append(f"#{row.number}: {answer}")
        else:
            fresh.append(answer)
    again = select(desk, fresh)
    problems += [f"#{number}: {why}" for number, why in again.skipped]
    if problems:
        raise StaleEvidenceError("the second read refused the ledger pull request: " + "; ".join(problems))
    return ledger_pr.Ledger(again.rows, planned.skipped, again.read_at)


def commit(desk: Desk, worktree: Path, ledger: ledger_pr.Ledger) -> None:
    """Commit exactly one new file on a new branch off ``origin/main``.

    The branch starts from ONE reading of ``origin/main``: given the name, git reads the ref twice, and a fetch in
    between starts the branch on the newer commit with the older files staged.
    """
    def git(*args: str) -> str:
        return desk.shell.ok("commit", ["git", "-C", str(worktree), *args], worktree)

    base = git("rev-parse", "--verify", "origin/main^{commit}").strip()
    git("switch", "--quiet", "--no-track", "-c", ledger.branch, base)
    head, dirty = git("rev-parse", "HEAD").strip(), git("status", "--porcelain", "--untracked-files=all").strip()
    if head != base or dirty:
        raise StepError(f"commit: {ledger.branch} did not start as a clean checkout of {base} (origin/main): HEAD is "
                        f"{head}, git status says {clip(dirty, 400) or 'clean'}; refusing to commit")
    target = worktree / ledger.fragment
    if target.exists():
        raise StepError(f"commit: {ledger.fragment} already exists on origin/main; refusing to overwrite it")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(ledger_pr.fragment_text(ledger, desk.sources, desk.zone), encoding="utf-8")
    git("add", "--", ledger.fragment)
    staged = git("diff", "--cached", "--name-only").split()
    if staged != [ledger.fragment]:
        raise StepError(f"commit: the index holds {staged}, not only {ledger.fragment}; refusing to commit")
    git("commit", "--quiet", "-m", ledger.title)


def push(desk: Desk, worktree: Path, branch: str) -> None:
    """ONE push, to a branch ``origin`` did not have the instant before: no other writer can hold it."""
    shell = desk.shell
    listed = shell.ok("push", ["git", "-C", str(worktree), "ls-remote", "--heads", "origin", f"refs/heads/{branch}"],
                      worktree)
    if listed.strip():
        raise StepError(f"push: origin already has {branch}, so another writer holds it; nothing was pushed")
    session = {"HSTACK_SESSION_ID": shell.env.get("HSTACK_SESSION_ID") or SESSION_ID}
    shell.ok("push", ["bash", str(worktree / "scripts" / "pr-push.sh"), "origin", f"HEAD:refs/heads/{branch}"],
             worktree, session)


def create(desk: Desk, worktree: Path, ledger: ledger_pr.Ledger, body: str) -> int:
    """Open the pull request, ready for review; its number."""
    with tempfile.TemporaryDirectory(prefix="issue-flow-") as scratch:
        body_file = Path(scratch) / "body.md"
        body_file.write_text(body, encoding="utf-8")
        printed = desk.shell.ok(f"open the pull request of the pushed branch {ledger.branch}", [
            "gh", "pr", "create", "--repo", desk.repo, "--base", "main", "--head", ledger.branch,
            "--title", ledger.title, "--body-file", str(body_file)], worktree)
    match = _PULL_URL.search(printed)
    if match is None:
        raise StepError(f"open the pull request: `gh pr create` printed no pull request URL for {ledger.branch}: "
                        f"{clip(printed, 300, desk.shell.env)!r}")
    return int(match.group(1))


def open_ledger(desk: Desk, planned: ledger_pr.Ledger) -> str:
    """Open the pull request of ``planned``, which holds at least one issue; the line that says so."""
    with claimed_worktree(desk.shell) as worktree:
        desk.shell.ok("fetch", ["git", "-C", str(worktree), "fetch", "--quiet", "origin", "main"], worktree)
        ledger = remeasure(desk, planned)
        body = ledger_pr.body_text(ledger, desk.sources, desk.zone)
        commit(desk, worktree, ledger)
        push(desk, worktree, ledger.branch)
        number = create(desk, worktree, ledger, body)
    return f"opened pull request #{number} ({ledger.branch}) for {ledger.named}; its review and merge close them"
