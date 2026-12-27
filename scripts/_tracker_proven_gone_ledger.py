"""What ``tracker_proven_gone.py`` writes: the rows it graded, which sections close, and the ledger and body lines.

A section closes only when it can be read, holds at least one finding and EVERY one of them is GONE. Each finding of a
closing section gets one ledger line in the ``<path>:gone`` shape of ``_deferral_ledger_lines``, the grammar Agent
Review proves line by line before the Medium Defer Watchdog ticks anything."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

from _deferral_ledger_lines import LINE_RE, MARKER
from _tracker_proven_gone_evidence import GONE, LIVE, UNPROVEN, Grade, one_line


@dataclass
class Finding:
    """One original of a section, by the id the review gives it (``owner/repo#T.S.K``), and its grade."""

    id: str
    file: str
    line: int | None
    text: str
    grade: Grade


@dataclass
class SectionRow:
    """One open section: its place among the tracker's counted sections, its parent and its findings, or why it cannot
    be read."""

    ordinal: int
    parent: int
    source_sha: str
    findings: list[Finding] = field(default_factory=list)
    unreadable: str = ""

    @property
    def closes(self) -> bool:
        return not self.unreadable and bool(self.findings) and all(f.grade.status == GONE for f in self.findings)


@dataclass
class TrackerRow:
    """One open theme tracker and its open sections; ``skipped`` says why it was not graded."""

    number: int
    sections: list[SectionRow] = field(default_factory=list)
    skipped: str = ""


#: The sections one ledger closes, each with its tracker's number.
Closing = Sequence[tuple[int, SectionRow]]


def closing_sections(trackers: Sequence[TrackerRow], cap: int) -> tuple[Closing, Closing]:
    """The sections proven gone, oldest tracker first: the first *cap*, and those left for the next run."""
    found = [(t.number, s) for t in sorted(trackers, key=lambda t: t.number) for s in t.sections if s.closes]
    return found[:cap], found[cap:]


def counts(trackers: Sequence[TrackerRow], closing: Closing, later: Closing) -> dict[str, int]:
    """The run in numbers: what was read, how it was graded and what closes."""
    sections = [s for t in trackers for s in t.sections]
    graded = Counter(f.grade.status for s in sections for f in s.findings)
    return {"trackers": len(trackers), "skipped_trackers": sum(1 for t in trackers if t.skipped),
            "open_sections": len(sections), "unreadable_sections": sum(1 for s in sections if s.unreadable),
            "findings": sum(graded.values()), "gone": graded[GONE], "live": graded[LIVE],
            "unproven": graded[UNPROVEN], "closing_sections": len(closing), "sections_left_for_later": len(later)}


def ledger_line(parent: int, finding: Finding) -> str:
    """One GONE finding's ledger line; a line its own grammar would refuse raises, naming the finding."""
    removal = finding.grade.removal
    if finding.grade.status != GONE or removal is None:
        raise ValueError(f"{finding.id} is {finding.grade.status}, not GONE: it gets no ledger line")
    code = f"{json.dumps(removal.code)} is the removed code; " if removal.code else ""
    line = (f"{MARKER}{finding.id} (section #{parent}): `{removal.sha[:12]}` (PR #{removal.pr}) {finding.file}:gone: "
            f"{code}{finding.grade.reason} on main")
    if LINE_RE.match(line) is None:
        raise ValueError(f"{finding.id}: the ledger grammar refuses its line {line!r}")
    return line


def render_ledger(closing: Closing, main_sha: str) -> str:
    """The Markdown ledger of the *closing* sections."""
    lines = ["# Deferred findings whose code no longer exists on main", "",
             f"Written by `scripts/tracker_proven_gone.py` at main `{main_sha[:12]}`. Each line proves that the "
             "code one deferred finding is about was removed (grammar: `review.tracker_regrade_ledger_dir` in "
             "docs/settings/review.tracker_regrade_ledger_dir.md)."]
    for tracker, section in closing:
        lines += ["", f"## Tracker #{tracker}, section #{section.parent}", "",
                  *(ledger_line(section.parent, finding) for finding in section.findings)]
    return "\n".join(lines) + "\n"


def render_body(closing: Closing) -> str:
    """The ledger PR's reference lines and its table of findings. Every tracker is a ``Refs``: the watchdog closes the
    ones whose last section it ticks, so the PR itself closes nothing."""
    trackers = sorted({tracker for tracker, _section in closing})
    parents = sorted({section.parent for _tracker, section in closing})
    lanes = sorted({finding.grade.lane for _tracker, section in closing for finding in section.findings} - {""})
    rows = [f"| {finding.id.rsplit('#', 1)[1]} | {_cell(finding.text)} | `{finding.file}` | #{removal.pr} |"
            for _tracker, section in closing for finding in section.findings
            if (removal := finding.grade.removal) is not None]
    return "\n".join([
        *(f"Refs #{tracker}" for tracker in trackers), "", "Sections: " + ", ".join(f"#{p}" for p in parents), "",
        "Partial: this pull request adds ledger lines only and changes no code. It proves that the code of every "
        f"finding of the {len(closing)} section(s) listed in the ledger is gone from main. After the merge the Medium "
        "Defer Watchdog ticks them, and closes a tracker once its last section is ticked.", "",
        "A line is written only when the finding's quoted code is in no file on main, the function that held it is no "
        "longer defined, and one commit is shown to have removed it. What the check cannot see is a defect that lives "
        "on under new code: judge that per row.", "", *_lane_note(lanes),
        "| Finding | What it said | File | Removed by |", "|---|---|---|---|", *rows, ""])


def _lane_note(lanes: Sequence[str]) -> list[str]:
    """The paragraph on the rows whose code stood in no function, or in one too short to look for; none without one."""
    if not lanes:
        return []
    return ["Some rows rest on a removed lane instead of a function, because the code they quote stood in none, or in "
            f"one too short to look for: {', '.join(f'`{lane}`' for lane in lanes)}. Main holds no file of that "
            "folder, no commit moved one out of it, no file added since ever looked like a copy of the cited one, "
            "and no text file but Markdown names it.", ""]


def _cell(text: str) -> str:
    """A finding's text as one table cell that references nothing: no pipe, no mention, no issue number."""
    return one_line(text, 160).replace("|", "/").replace("@", "(at)").replace("#", "no. ")
