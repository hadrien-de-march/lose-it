"""Revert proof, the judgement and its words: per test, then the pull request's verdict, its summary and its headline.

Per test, from its outcome on the head and on the reverted source (``scripts/_revert_proof_run.py``):

* ``guards``: passes on the head and fails on the reverted source, as a test of the change should;
* ``FINDING``: passes on both, so it would still pass with the change reverted;
* ``exempt``: passes on both and carries ``# revert-proof: exempt <reason>``; shown, never a finding;
* ``unjudged``: no verdict, with its reason. It did not pass on the head, or it did not run on the reverted source: a
  test that SKIPS there, or whose file no longer IMPORTS there, proves nothing.

The verdict is ``warn`` with at least one finding; ``skip`` when there is nothing to judge, or when no test was judged
and at least one is in a file the reverted source cannot import (the usual case of a new module); ``not-measured`` when
no finding was proven and a run timed out or broke, when no test was judged for another reason, or when the proof could
not run, each with its reason; ``pass`` otherwise, with the number of unjudged tests. No verdict refuses a merge.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from _revert_proof_plan import Plan, SelectedTest
from _revert_proof_run import FAILED, NOT_IMPORTED, NOT_RUN, PASSED, RunResult

GUARDS, FINDING, EXEMPT, UNJUDGED = "guards", "FINDING", "exempt", "unjudged"
WARN, PASS, SKIP, NOT_MEASURED = "warn", "pass", "skip", "not-measured"
HEADLINE_CHARS = 400
#: A WARN names every test, because the board reads them back to see whether a repair dealt with each. GitHub's runner
#: keeps 4,096 characters of an annotation and drops the rest without a mark.
WARN_CHARS = 4000
LISTED = 40
#: Reverting prose alone changes no behaviour a test could guard, so such a pull request is skipped, not warned about.
PROSE = (".md", ".rst", ".txt")
NEVER_RAN = "its file does not import on the reverted source, so it never ran there"


@dataclass(frozen=True)
class Judged:
    """One test's verdict and why."""

    nodeid: str
    verdict: str
    why: str


@dataclass(frozen=True)
class Report:
    """The verdict over the judged tests, with the facts the summary prints."""

    verdict: str
    reason: str
    tests: tuple[Judged, ...] = ()
    reverted: tuple[str, ...] = ()
    not_run: tuple[str, ...] = ()
    head_seconds: float = 0.0
    reverted_seconds: float = 0.0

    def count(self, verdict: str) -> int:
        return sum(1 for test in self.tests if test.verdict == verdict)

    def as_json(self) -> dict[str, object]:
        counts = {verdict: self.count(verdict) for verdict in (GUARDS, FINDING, EXEMPT, UNJUDGED)}
        return {**asdict(self), "counts": counts, "headline": headline(self)}


def judge_one(test: SelectedTest, head: str, reverted: str | None) -> Judged:
    """``test``'s verdict from its head outcome and its reverted outcome (``None``: that run gave none)."""
    if head != PASSED:
        return Judged(test.nodeid, UNJUDGED, f"{head} on the head, so the revert says nothing about it")
    if reverted is None:
        return Judged(test.nodeid, UNJUDGED, "the run on the reverted source gave no outcome")
    if reverted == NOT_IMPORTED:
        return Judged(test.nodeid, UNJUDGED, NEVER_RAN)
    if reverted == FAILED:
        return Judged(test.nodeid, GUARDS, "fails on the reverted source")
    if reverted != PASSED:
        return Judged(test.nodeid, UNJUDGED, f"{reverted} on the reverted source")
    if test.exempt_reason:
        return Judged(test.nodeid, EXEMPT, f"passes on the reverted source; exempt: {test.exempt_reason}")
    bare = "; its exempt marker gives no reason" if test.marker_without_reason else ""
    return Judged(test.nodeid, FINDING, f"passes on the reverted source{bare}")


def skip_reason(plan: Plan) -> str:
    """Why there is nothing to judge, or "" when there is."""
    if not plan.tests:
        return "the pull request adds or changes no test function under the test roots"
    if all(change.path.endswith(PROSE) for change in plan.sources):
        return "the pull request changes no source file outside the test side (prose files do not count)"
    return ""


def _problem(name: str, run: RunResult | None) -> str:
    if run is None:
        return ""
    if run.timed_out:
        return f"the {name} run hit the time cap after {run.seconds:.0f} s"
    return f"the {name} run broke: {run.error}" if run.error else ""


def _verdict(tests: tuple[Judged, ...], problems: list[str]) -> tuple[str, str]:
    """(verdict, reason) over the judged tests and the runs' problems."""
    findings = sum(1 for test in tests if test.verdict == FINDING)
    if findings:
        return WARN, f"{findings} new or changed test(s) still pass with the source put back to the merge base"
    if problems:
        return NOT_MEASURED, "; ".join(problems)
    judged = sum(1 for test in tests if test.verdict in (GUARDS, EXEMPT))
    if judged:
        return PASS, (f"{judged} test(s) fail on the reverted source or are exempt; {len(tests) - judged} unjudged "
                      "(see each test's reason)")
    never = sum(1 for test in tests if test.why == NEVER_RAN)
    if never:
        return SKIP, f"nothing judged: {never} of {len(tests)} test(s) are in files the reverted source cannot import"
    return NOT_MEASURED, "no selected test was judged on both runs (see each test's reason)"


def judge(plan: Plan, head: RunResult, reverted: RunResult | None, not_run: tuple[str, ...] = ()) -> Report:
    """The report from both runs (``reverted`` is ``None`` when no test passed on the head)."""
    problems = [text for text in (_problem("head", head), _problem("reverted", reverted)) if text]
    tests = tuple(judge_one(test, head.outcomes.get(test.nodeid, NOT_RUN),
                            reverted.outcomes.get(test.nodeid) if reverted else None) for test in plan.tests)
    verdict, reason = _verdict(tests, problems)
    return Report(verdict, reason, tests, tuple(change.path for change in plan.sources), not_run, head.seconds,
                  reverted.seconds if reverted else 0.0)


def headline(report: Report) -> str:
    """One line for the job's annotation: a WARN names its tests, every other verdict gives its reason."""
    text = f"{report.verdict.replace('-', ' ').upper()}: {report.reason}"
    if report.verdict == WARN:
        text += ": " + ", ".join(test.nodeid for test in report.tests if test.verdict == FINDING)
    text, limit = " ".join(text.split()), WARN_CHARS if report.verdict == WARN else HEADLINE_CHARS
    text = text if len(text) <= limit else text[:limit - 3] + "..."
    # The runner decodes `%0A` in an annotation into a line break, so a `%` of a test's name must stay a `%`.
    return text.replace("%", "%25")


def _listed(paths: tuple[str, ...]) -> str:
    more = f" and {len(paths) - LISTED} more" if len(paths) > LISTED else ""
    return (", ".join(f"`{path}`" for path in paths[:LISTED]) or "none") + more


def _cell(text: str) -> str:
    """``text`` inside one Markdown table cell."""
    return " ".join(text.split()).replace("|", "\\|")


def summary_markdown(report: Report) -> str:
    """The job summary: the verdict, every test with its verdict and why, and what was reverted or left out."""
    lines = [f"## Revert proof: {report.verdict.replace('-', ' ')}", "", _cell(report.reason), "",
             "A new or changed test that still passes with the pull request's source files put back to the merge base "
             "does not guard the change it names. This is a warning and never refuses a merge. A test that only "
             "covers existing behaviour may carry `# revert-proof: exempt <reason>`.", ""]
    if report.tests:
        lines += ["| Test | Verdict | Why |", "|---|---|---|"]
        lines += [f"| `{test.nodeid}` | {test.verdict} | {_cell(test.why)} |" for test in report.tests]
        lines.append("")
    if report.not_run:
        lines += [f"Not measured, over the test cap or outside the test roots ({len(report.not_run)}): "
                  f"{_listed(report.not_run)}", ""]
    lines += [f"Put back to the merge base ({len(report.reverted)}): {_listed(report.reverted)}", "",
              f"Head run {report.head_seconds:.0f} s, reverted run {report.reverted_seconds:.0f} s."]
    return "\n".join(lines) + "\n"
