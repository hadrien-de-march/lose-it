"""Which workflow files of a pool member can start a BULK run, read from the files themselves (git, no GitHub call).

``ci_pool_tier_wait_bulk`` grades the WORST bulk run of the window, so it passes only when no dispatched run is left in
doubt. The sample reads a few of a member's runs by design, so on 31 December 2026 some 8,200 dispatched runs of seven
days stayed unread and the row could never pass; 7,555 of them came from workflows of a handful of jobs.

A file without a matrix and without a call of another workflow starts at most as many jobs as it names ``runs-on``:

* SMALL: fewer than :data:`BULK_MIN_JOBS`. No run of it is a bulk run, so an unread one leaves no doubt.
* LARGE: any other file. Its dispatched and scheduled runs are bulk candidates (:func:`marked`): all are read.

Any mention of a matrix makes a file LARGE, a comment too: the doubt costs a read, never a missed run. The files are
read on ``origin/main`` of the member's checkout, as last fetched here, in every version main had since the window
opened: a file that had a matrix for a day of this week stays LARGE. A run dispatched on another branch is judged by the
file on main. A member without a readable checkout has neither kind: its unread dispatched runs stay in doubt and are
counted, as before.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from check_platform.consumer_census import NotMeasurable, git_text
from check_platform.consumers import checkout_path
from check_platform.context import Context
from check_platform.pool_tier_bulk import BULK_MIN_JOBS
from check_platform.pool_tier_sample import BULK_EVENTS, Run
from check_platform.rows import MeasureError

MAIN = "origin/main"
WORKFLOWS = ".github/workflows"
#: The lines that say how many jobs a file can start: a job's runner, a matrix, a called workflow.
TELLS = r"""matrix|runs-on|uses["']?:.*\.github/workflows/"""
#: The files are read again by every board run; an offline replay reads the ones its board run recorded.
RECORD = "tier-wait:files"


class Files(NamedTuple):
    small: frozenset[str] = frozenset()
    large: frozenset[str] = frozenset()


def _versions(root: Path, opened: datetime) -> list[str]:
    """Main now, main as the window opened, and each commit of main since then that changed a workflow file."""
    then = git_text(root, "rev-list", "--first-parent", "-1", f"--before={opened.isoformat()}", MAIN).split()
    since = f"{then[0]}..{MAIN}" if then else MAIN
    return [MAIN, *then, *git_text(root, "rev-list", "--first-parent", since, "--", WORKFLOWS).split()]


def _most_jobs(root: Path, versions: list[str]) -> dict[str, int]:
    """Per workflow file: the most jobs one of its ``versions`` can start; a matrix or a called workflow is a bulk."""
    jobs: dict[str, int] = {}
    said = git_text(root, "grep", "--no-color", "--null", "-E", TELLS, *versions, "--", WORKFLOWS)
    for line in said.split("\n"):
        name, found, text = line.partition("\0")
        if found:
            one_job = "runs-on" in text and "matrix" not in text
            jobs[name] = jobs.get(name, 0) + (1 if one_job else BULK_MIN_JOBS)
    most: dict[str, int] = {}
    for name, count in jobs.items():  # ``name`` is "<version>:<path>": each version is counted by itself
        file = name.rsplit("/", 1)[-1]
        most[file] = max(count, most.get(file, 0))
    return most


def read_files(root: Path, opened: datetime) -> Files:
    """The workflow files of the checkout ``root``, by the most jobs they could start since ``opened``."""
    most = _most_jobs(root, _versions(root, opened))
    small = frozenset(file for file, jobs in most.items() if jobs < BULK_MIN_JOBS)
    return Files(small, frozenset(most) - small)


def _root_of(ctx: Context, member: str) -> Path:
    if member == ctx.repo.lower():
        return ctx.repo_root
    for consumer in ctx.board.consumers:
        if consumer.repo.lower() == member:
            return checkout_path(consumer, ctx.home)
    raise NotMeasurable(f"{member} is not listed under check_platform.consumers", "list it with its `checkout:`")


def _of_member(ctx: Context, member: str, opened: datetime) -> Files:
    try:
        return read_files(_root_of(ctx, member), opened)
    except (MeasureError, NotMeasurable) as exc:
        print(f"check-platform: the workflow files of {member} were not read, so its unread dispatched runs stay in "
              f"doubt: {exc}", file=sys.stderr)
        return Files()


def _recorded(saved: object, member: str) -> Files:
    pair = saved.get(member) if isinstance(saved, dict) else None
    if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(names, list) for names in pair):
        raise MeasureError(f"read the cached {RECORD}", f"expected [small, large] for {member}, got {str(pair)[:200]}")
    return Files(*(frozenset(str(name) for name in names) for names in pair))


def bulk_files(ctx: Context, members: Iterable[str], opened: datetime) -> dict[str, Files]:
    """The :class:`Files` of every member (``owner/name``, lowercased) over the window that opened at ``opened``."""
    names = sorted(members)
    saved = ctx.gh.remember(RECORD, -1.0, lambda: {
        member: [sorted(kind) for kind in _of_member(ctx, member, opened)] for member in names})
    return {member: _recorded(saved, member) for member in names}


def marked(runs: Iterable[Run], files: Files) -> list[Run]:
    """``runs``, those that a LARGE file started by dispatch or schedule marked as bulk candidates."""
    return [replace(run, large_file=True) if run.event in BULK_EVENTS and run.workflow in files.large else run
            for run in runs]
