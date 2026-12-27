"""Row ``ci_revert_proof``: the pull requests whose new or changed tests still pass with their source reverted.

``.github/workflows/revert-proof.yml`` keeps one artifact per run, named after its verdict (``revert-proof-warn``,
``-pass``, ``-skip``, ``-not-measured``). The row lists those of the last 7 days, keeps each branch's LATEST verdict (a
head that fixed its tests leaves the count), and grades the branches with a judged one (warn or pass). The other two
verdicts are shown beside them, never in the share. A merged branch gets no new head: the newest ``CHECKED`` warnings
are read once more on the default branch, and one whose tests were repaired, marked or removed there counts as
``repaired`` (``revert_proof_settled.py``). One that could not be read stays a warning and says why.

* NA: the repository has no such workflow, or pull requests do not start it (``agent_pytest.revert_proof``); or the
  week had nothing to judge: no pull request run started in it has ended, or each branch's latest verdict is ``skip``;
* WARN: at least one branch's latest verdict is ``warn`` and not repaired, each one a test finding still owed. There is
  no bar yet, so the row never fails;
* PASS: none is; UNMEASURED: no branch was judged, and one was not measured or runs ended without a verdict; UNKNOWN: a
  listing could not be read whole.

One listing per verdict name, 100 artifacts a page, kept an hour in the board's cache.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from check_platform import revert_proof_settled
from check_platform.context import TTL_SETTLED_SECONDS, Context, parse_instant
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status, unknown_row

SECTION = "ci"
PLACE = 50
ROW = "ci_revert_proof"
WORKFLOW = Path(".github") / "workflows" / "revert-proof.yml"
VERDICTS = ("warn", "pass", "skip", "not-measured")
REPAIRED = "repaired"
# UNVALIDATED: how many warnings one board run reads again, at three calls and two per named file, mostly cached.
CHECKED = 10
WINDOW = timedelta(days=7)
PAGE, MAX_PAGES = 100, 30
SHOWN = 10
TARGET = ("no pull request branch (7 days, latest run each) with a new or changed test that passes with its source "
          "put back to the merge base")
FIX = ("open each named branch's Revert proof run: make its tests fail on the reverted source, or mark a coverage-only "
       "test `# revert-proof: exempt <reason>`; after the merge, do either on the default branch")
_PULL_REQUEST = re.compile(r"^  pull_request:", re.MULTILINE)


@dataclass(frozen=True)
class Verdict:
    """A branch's newest artifact: when it was made, its verdict and the run it came from."""

    at: datetime
    name: str
    run: Mapping[str, object]


def _page(ctx: Context, path: str) -> tuple[list[object], int]:
    """One page of an artifact listing and the ``total_count`` it states."""
    payload = ctx.gh.json(path, ttl=TTL_SETTLED_SECONDS)
    rows, total = (payload.get("artifacts"), payload.get("total_count")) if isinstance(payload, dict) else (None, None)
    if not isinstance(rows, list) or isinstance(total, bool) or not isinstance(total, int):
        raise MeasureError(f"gh api {path}", f"no artifact list with its total_count: {str(payload)[:200]}")
    return rows, total


def _newest(ctx: Context, verdict: str, since: datetime) -> dict[str, Verdict]:
    """Each branch's newest artifact of ``verdict`` inside the window, read page by page to a short page.

    GitHub can end a listing early, so one that holds fewer artifacts than its own count is refused.
    """
    newest: dict[str, Verdict] = {}
    seen = 0
    for page in range(1, MAX_PAGES + 1):
        path = f"repos/{ctx.repo}/actions/artifacts?name=revert-proof-{verdict}&per_page={PAGE}&page={page}"
        rows, total = _page(ctx, path)
        seen += len(rows)
        for row in rows:
            run = row.get("workflow_run") if isinstance(row, dict) else None
            branch, created = (run.get("head_branch"), row.get("created_at")) if isinstance(run, dict) else (None, None)
            if not isinstance(branch, str) or not isinstance(created, str):
                raise MeasureError(f"gh api {path}", f"an artifact without a branch or a date: {str(row)[:200]}")
            at = parse_instant(created)
            if at >= since and (branch not in newest or at > newest[branch].at):
                newest[branch] = Verdict(at, verdict, run)
        if len(rows) < PAGE:
            if seen < total:
                raise MeasureError(f"gh api {path}", f"the listing ends at {seen} of the {total} artifacts it counts")
            return newest
    raise MeasureError(f"revert-proof-{verdict} artifacts", f"still a full page after {MAX_PAGES} pages of {PAGE}")


def latest_by_branch(ctx: Context) -> dict[str, Verdict]:
    """Each branch's latest verdict inside the window."""
    since = ctx.now - WINDOW
    latest: dict[str, Verdict] = {}
    for verdict in VERDICTS:
        for branch, found in _newest(ctx, verdict, since).items():
            if branch not in latest or found.at > latest[branch].at:
                latest[branch] = found
    return latest


def after_merge(ctx: Context, latest: dict[str, Verdict]) -> tuple[dict[str, str], dict[str, str]]:
    """Each branch's verdict, ``repaired`` where nothing is owed any more, and why a warning could not be read again."""
    names = {branch: verdict.name for branch, verdict in latest.items()}
    warned = sorted((branch for branch, name in names.items() if name == "warn"), key=lambda b: latest[b].at)
    unread: dict[str, str] = {}
    for branch in reversed(warned[-CHECKED:]):
        try:
            if revert_proof_settled.settled(ctx, ctx.repo_root / WORKFLOW, latest[branch].run):
                names[branch] = REPAIRED
        except (MeasureError, RuntimeError, ValueError) as exc:
            unread[branch] = f"{branch} (not read again: {str(exc)[:160]})"
    return names, unread


def _runs_ended(ctx: Context) -> int:
    """How many pull request runs that started in the window have ended."""
    since = (ctx.now - WINDOW).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = (f"repos/{ctx.repo}/actions/workflows/{WORKFLOW.name}/runs?event=pull_request&status=completed"
            f"&created=%3E%3D{since}&per_page=1")
    payload = ctx.gh.json(path, ttl=TTL_SETTLED_SECONDS)
    total = payload.get("total_count") if isinstance(payload, dict) else None
    if isinstance(total, bool) or not isinstance(total, int):
        raise MeasureError(f"gh api {path}", f"no run list with its total_count: {str(payload)[:200]}")
    return total


def _none_judged(ctx: Context, latest: dict[str, str]) -> Row:
    """A week without a judged branch: NA when there was nothing to judge, UNMEASURED when a verdict is missing."""
    unmeasured = sum(verdict == "not-measured" for verdict in latest.values())
    if latest and not unmeasured:
        return Row(ROW, SECTION, Status.NA, f"no test to judge in 7 days (skip {len(latest)})", TARGET)
    ended = 0 if latest else _runs_ended(ctx)
    if not latest and not ended:
        return Row(ROW, SECTION, Status.NA, "no pull request run started in 7 days has ended", TARGET)
    why = f"not measured {unmeasured}" if unmeasured else f"{ended} run(s) ended and left no verdict"
    return Row(ROW, SECTION, Status.UNMEASURED, f"no judged revert proof in 7 days ({why})", TARGET, (),
               "read the newest Revert proof runs: a `not measured` one names its cause in its summary")


def row_from(ctx: Context, latest: dict[str, str], unread: Mapping[str, str]) -> Row:
    """The graded row from each branch's latest verdict; ``unread`` words the warnings that could not be read again."""
    kinds = (*VERDICTS, REPAIRED)
    named = {verdict: sorted(b for b, seen in latest.items() if seen == verdict) for verdict in kinds}
    shown = ", ".join(f"{verdict.replace('-', ' ')} {len(named[verdict])}" for verdict in kinds)
    warned, judged = named["warn"], sum(len(named[verdict]) for verdict in ("warn", "pass", REPAIRED))
    if not judged:
        return _none_judged(ctx, latest)
    value = (f"{len(warned)} of {judged} branches ({len(warned) / judged:.0%}) have a test that passes with its "
             f"source reverted; latest verdicts: {shown}")[:VALUE_CHARS]
    if not warned:
        return Row(ROW, SECTION, Status.PASS, value, TARGET)
    first = sorted(warned, key=lambda branch: branch not in unread)  # a failed read is never cut off the list
    return Row(ROW, SECTION, Status.WARN, value, TARGET, tuple(unread.get(b, b) for b in first[:SHOWN]), FIX)


def _started_by_pull_requests(ctx: Context) -> bool:
    path = ctx.repo_root / WORKFLOW
    return path.is_file() and _PULL_REQUEST.search(path.read_text(encoding="utf-8")) is not None


def collect(ctx: Context) -> list[Row]:
    """The row; a listing that cannot be read makes it UNKNOWN, naming the call."""
    if not _started_by_pull_requests(ctx):
        return [Row(ROW, SECTION, Status.NA, f"pull requests do not start {WORKFLOW} here", TARGET)]
    try:
        return [row_from(ctx, *after_merge(ctx, latest_by_branch(ctx)))]
    except (MeasureError, ValueError) as exc:
        return [unknown_row(ROW, SECTION, TARGET, exc)]
