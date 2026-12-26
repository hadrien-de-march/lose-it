"""Checks 1 to 4, 11, 14 to 18 and 20 of a session review: what GitHub, main and the pull request say about it.

``Job`` holds everything the checker read, once, before any check runs; the checks are pure. The table of all checks is
in docs/session-review.md.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Callable, Optional

import session_review_records as records
from session_review_answer import answered, review_findings
from session_review_brief import Brief, Earlier
from session_review_check_log import Evidence, rows, when
from session_review_comments import Told, open_for_lender, server_severe, verdict_comments, verdict_is_gone
from session_review_lent import Subject, lent_problem
from session_review_policy import Settings, keeps_out, low_risk
from session_review_records import Records

DAY = 86400.0
#: A block, a miss or a suspension is read for this long.
WEEK = 7 * DAY
#: Clocks of the Mac and of GitHub may differ by this much.
START_TOLERANCE_SECONDS = 120.0


@dataclass(frozen=True)
class Job:
    """What the checker read about the pull request and main, before any check."""

    repo: str
    pr: int
    head: str
    branch: str
    base: str
    body_sha256: str
    agent_file_sha256: str
    settings: Settings
    records: Records
    comments: tuple[Mapping[str, object], ...]
    head_statuses: tuple[Mapping[str, object], ...]
    now: float
    #: The records of the change's whole life; ``records`` holds the last days only.
    whole: Records
    #: The change; its commits and pushes are read only for a lent review of this head.
    change: Subject
    #: The statuses of every head the branch ever had, by its first 12 characters; for a lent review only.
    all_statuses: Mapping[str, Sequence[Mapping[str, object]]] = field(default_factory=dict)

    @property
    def told(self) -> Told:
        """What check 17 asks of GitHub's answers."""
        return Told(self.pr, self.head, self.comments, self.whole, self.all_statuses)


@dataclass(frozen=True)
class Run:
    """One delivered review run: its evidence, the brief the server rebuilt for it and the reviewer's answer."""

    run_id: str
    #: The object id of the tag the evidence was read from.
    tag: str
    evidence: Evidence
    brief: Brief
    answer: Mapping[str, object]
    #: Lines of a changed file at the head, by path; a file that is gone has 0.
    line_counts: Mapping[str, int]
    #: ``line_hash`` of every line the pull request adds.
    added_lines: frozenset[str]
    #: The earlier findings its brief holds, and the ids of those about exactly this patch: no grade closes them.
    earlier: tuple[Earlier, ...] = ()
    held: frozenset[str] = frozenset()
    #: Its start says that another session than the change's own made it.
    lent: bool = False

    @property
    def session8(self) -> str:
        """The session that made it, as a record names it."""
        return records.session8(str(self.evidence.get("session_id") or ""))


Check = Callable[[Job, Run], Optional[str]]  # noqa: UP045 - evaluated when the module loads, on an older Python too


def check_live(job: Job, run: Run) -> str | None:
    """1. The head, the body and the merge base are the live ones."""
    want = {"repo": job.repo, "run_id": run.run_id, "head": job.head, "base": job.base,
            "body_sha256": job.body_sha256, "patch_id": run.brief.diff.patch_id}
    stale = [key for key, value in want.items() if run.evidence.get(key) != value]
    return f"not the live {', '.join(stale)}" if stale else None


def check_rules(job: Job, run: Run) -> str | None:
    """2. The reviewer's instructions are main's. The rules and the prompt are main's by checks 3 and 5."""
    if run.evidence.get("agent_file_sha256") != job.agent_file_sha256:
        return "the reviewer's instructions are not main's agent file"
    # Without it the verdict record would not match its grammar, and a later miss would count for nobody.
    rest = re.fullmatch(r"[0-9a-f]{64}", str(run.evidence.get("system_prompt_rest_sha256")))
    return None if rest else "the checksum of the harness text is missing"


def check_brief(_job: Job, run: Run) -> str | None:
    """3. The server builds the same brief."""
    same = run.evidence.get("brief_sha256") == run.brief.sha256
    return None if same else ("the server builds another brief (checksums differ): prepared with an older version, "
                              "prepare again")


def check_start(job: Job, run: Run) -> str | None:
    """4. The start was recorded for this head, patch, branch and session, before the reviewer's first row."""
    start = next((item for item in job.records.starts if item.run_id == run.run_id), None)
    if start is None:
        return "no start is recorded for this run"
    want = {"head12": job.head[:12], "patch12": run.brief.diff.patch_id[:12], "branch8": records.branch8(job.branch),
            "session8": str(run.evidence.get("session_id") or "")[:8]}
    wrong = [key for key, value in want.items() if getattr(start, key) != value]
    if wrong:
        return f"the recorded start has another {', '.join(wrong)}"
    links = rows(run.evidence, "links")
    first = when(links[0][3]) if links and isinstance(links[0], list) and len(links[0]) == 4 else None
    if first is None or start.at > first + START_TOLERANCE_SECONDS:
        return "the start was recorded after the reviewer began"
    return None


def check_lent(job: Job, run: Run) -> str | None:
    """20. A lent review comes from a session that is none of the change's own, by the records of the pushes."""
    if not run.lent:
        return None
    if not job.settings.lent:
        return "review.session.lent is off on main"
    start = next(item for item in job.records.starts if item.run_id == run.run_id)
    return lent_problem(job.whole, job.change, run.session8, start.at)


def _bad_citation(run: Run, finding: Mapping[str, object]) -> str | None:
    path, line = finding.get("path"), finding.get("line")
    if not path:
        return None
    if path not in run.line_counts:
        return f"a finding cites {path!r}, which the pull request does not change"
    known = line is None or (isinstance(line, int) and 0 <= line <= run.line_counts[str(path)])
    # A finding about a deleted file has no line at the head to check.
    return None if known or not run.line_counts[str(path)] else f"a finding cites {path}:{line}, past its end"


def check_answer(_job: Job, run: Run) -> str | None:
    """11. Every changed file is covered, every earlier finding graded, and what is cited exists."""
    covered = {str(item.get("path")) for item in answered(run.answer, "coverage")}
    missing = [change.path for change in run.brief.diff.changes if change.path not in covered]
    if missing:
        return f"{len(missing)} changed file(s) not covered: {', '.join(missing[:3])}"
    graded = {str(item.get("id")) for item in answered(run.answer, "earlier") if item.get("state")}
    left = [item.id for item in run.earlier if item.id not in graded]
    if left:
        return f"{len(left)} earlier finding(s) not graded"
    review = run.answer.get("review")
    if len(review_findings(run.answer)) != len(review.get("findings") or [] if isinstance(review, Mapping) else []):
        return "a finding is not an object"
    return next(filter(None, (_bad_citation(run, item) for item in review_findings(run.answer))), None)


def check_paths(job: Job, run: Run) -> str | None:
    """14. No file that only the server may review, by old or new name. A lent review may cover one, except what judges
    changes and agents."""
    refused = [change.path for change in run.brief.diff.changes if keeps_out(change.path, job.settings, run.lent)]
    return f"server-only: {', '.join(refused[:3])}" if refused else None


def check_size(job: Job, run: Run) -> str | None:
    """15. The diff fits the limit once identical copies are counted once."""
    size, limit = run.brief.diff.kept_bytes, job.settings.max_diff_bytes
    return f"the diff has {size} bytes, over {limit}" if size > limit else None


def check_standing(job: Job, run: Run) -> str | None:
    """16. Neither the session, nor the branch, nor the pull request is suspended.

    A lent review answers for its own session only: it may replace the server where another session cheated. A push
    record found untrue stops every review of the branch, for then nobody knows whose change it is.
    """
    bad = {item.run_id for item in job.records.audits if item.result == "tampered" and item.at > job.now - WEEK}
    branch = records.branch8(job.branch)
    if job.settings.lent and any(item.record_id in bad and item.branch8 == branch for item in job.whole.pushes):
        return "a push record of this branch is not true (found in the last 7 days)"
    for start in job.records.starts:
        if start.run_id in bad and (start.session8 == run.session8 or (start.branch8 == branch and not run.lent)):
            return "its session or branch is suspended (tampered evidence in the last 7 days)"
    if not run.lent and any(item.run_id in bad and item.pr == job.pr for item in job.records.verdicts):
        return "this pull request is suspended (tampered evidence in the last 7 days)"
    return None


def check_blocks(job: Job, run: Run) -> str | None:
    """17. Nothing the server blocked is still open, wherever and however it was recorded."""
    patch, told = run.brief.diff.patch_id[:12], job.told
    if run.lent:
        return open_for_lender(told, patch, run.added_lines, run.earlier)
    for block in job.records.blocks:
        if block.by == "server" and block.severity == "H" and (block.pr == job.pr or block.patch12 == patch):
            return f"the server blocked this pull request or this patch (recorded on #{block.pr})"
        if set(block.lines) & run.added_lines:
            return f"a line flagged on #{block.pr} is still added here"
    comments = verdict_comments(told)
    if server_severe(comments):
        return "a server verdict on this pull request has a HIGH or a design conflict"
    if verdict_is_gone(told, job.head, job.head_statuses, comments):
        return "the head has a failed review whose comment is gone"
    return None


def check_low(job: Job, run: Run) -> str | None:
    """18. In mode low, every changed file is low risk."""
    if job.settings.mode != "low":
        return None
    other = [change.path for change in run.brief.diff.changes if not low_risk(change, job.settings)]
    return f"not low risk: {', '.join(other[:3])}" if other else None


BEFORE_LOG: tuple[tuple[int, Check], ...] = ((1, check_live), (2, check_rules), (3, check_brief), (4, check_start),
                                             (20, check_lent))
AFTER_LOG: tuple[tuple[int, Check], ...] = (
    (11, check_answer), (14, check_paths), (15, check_size), (16, check_standing), (17, check_blocks), (18, check_low))


def repo_refusal(checks: Iterable[tuple[int, Check]], job: Job, run: Run) -> tuple[int, str] | None:
    """The first check the run fails, as ``(number, reason)``."""
    for number, check in checks:
        reason = check(job, run)
        if reason:
            return number, reason
    return None
