"""Split out of medium_defer_watchdog to keep both under the size cap (#1489); medium_defer_watchdog
re-exports these names.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from codex_own_pr._daemon_orchestrate_defer import (
    _CANONICAL_REVIEW_FOOTER_ALTERNATION,
    OrchestrateDeferError,
    _closes_fence,
    _fence_opener,
)
from codex_own_pr._gh_backoff_sibling import run_gh
from codex_own_pr._gh_cli import gh_executable

if TYPE_CHECKING:
    pass


GhRunner = Callable[[Sequence[str]], str]


# Provenance sentences distinguishing watchdog-produced artifacts from the
# daemon's. Everything the intake (``the deferral flow``) and the merge gate
# parse — the ``Owner:`` line, ``**Source SHA:**``, the first-line shape — is
# identical to the daemon's; only the human provenance differs.
_WATCHDOG_FILER_PHRASE = "Auto-filed by the hstack post-merge MEDIUM-deferral watchdog"


_WATCHDOG_DEFERRER_PHRASE = (
    "Recovered post-merge by the hstack MEDIUM-deferral watchdog — the parent "
    "merged WITHOUT executing the required Rule-3 deferral (a UI/admin/manual "
    "merge bypassed the script merge gate)."
)


_TRUSTED_AGENT_REVIEW_LOGINS = ("github-actions[bot]", "github-actions")


_AUTOMATED_REVIEW_HEADER_RE = re.compile(
    r"^Automated [A-Za-z0-9_-]+/[A-Za-z0-9_-]+ review for #\d+"
)


_AUTOMATED_REVIEWED_SHA_RE = re.compile(
    r"(?m)^Reviewed SHA:\s*`([0-9a-fA-F]{7,40})`\s*$"
)


_CANONICAL_REVIEW_SHA_RE = re.compile(
    r"(?m)^\*\*SHA:\*\*\s*`([0-9a-fA-F]{40,64})`\s*$"
)


# agent-review.sh appends this warning only to DESIGN_CONFLICT headers (#4229).
_CANONICAL_SEVERITY_HEADER_RE = re.compile(
    r"(?m)^### (?P<severity>(?P<design_conflict>DESIGN_CONFLICT)|HIGH|MEDIUM|LOW) \((?P<count>\d+)\)"
    r"(?(design_conflict)(?: — user decision required, DO NOT patch silently)?)\s*$"
)


def _verdict_severity_header(verdict_body: str, section: str) -> re.Match[str]:
    matches = [match for match in _CANONICAL_SEVERITY_HEADER_RE.finditer(verdict_body) if match["severity"] == section]
    if len(matches) != 1:
        raise OrchestrateDeferError(
            f"current-head Agent Review must contain exactly one {section} count, "
            f"found {len(matches)}"
        )
    return matches[0]


_FINDING_RECORD_RE = re.compile(r"^-\s+(\[[^\]\n]+\])\s+(\S.*)$")


# The bracketed run that OPENS a ``- `` bullet, without ``_FINDING_RECORD_RE``'s
# requirement that a description follow it: ``_citation_count`` must still report
# the citation of a description-less bullet so the mismatch diagnostic names it.
#
# Anchoring to leading position, then rejecting a bare severity tag by DENYLIST,
# is the same shape ``guarded-gh-pr-merge.sh``'s own ``_FINDING_CITATION_RE`` /
# ``_SEVERITY_TOKEN_RE`` pair already uses — that gate reached it via hstack#1428,
# where a path-shaped ALLOWLIST dropped a valid ``[Makefile]`` finding and
# refused a legitimate deferral. This module kept an unanchored whole-block scan
# and hit the mirror-image defect (hstack#1572); the two now agree.
_LEADING_CITATION_RE = re.compile(r"^-\s+(\[[^\]\n]+\])")


def _opens_bullet(line: str, *, inside: bool) -> bool:
    """Whether *line*, stripped and outside a fence, opens a bullet that has to be a finding. *inside* a finding, a dash
    without a leading bracket is that finding's text: reviewers quote a diff there. ``- [`` alone opens one too, so a
    citation cut before its closing bracket, or an empty one, is refused and not read as text."""
    return line.startswith("-") and (not inside or line.startswith("- [") or bool(_LEADING_CITATION_RE.match(line)))


_SEVERITY_CITATION_RE = re.compile(
    r"^\[(?:HIGH|MEDIUM|LOW|DESIGN[ _]CONFLICT)\]$", re.IGNORECASE
)


# The structural severity headings ``_findings_blocks`` writes INSIDE a canonical
# findings block. Deliberately NOT CommonMark-parsed like the section openers
# below: that function writes it in this one form.
_TRACKING_SEVERITY_HEADING_RE = re.compile(r"^### (?:HIGH|MEDIUM|LOW)$")


# The same heading as the verdict itself writes it. An agent that copies the verdict's section into its tracker by
# hand keeps the count; ``_without_declared_counts`` reads it.
_COUNTED_SEVERITY_HEADING_RE = re.compile(r"^(?P<heading>### (?:HIGH|MEDIUM|LOW)) \((?P<count>\d+)\)$")


# The two tracker layouts' section OPENERS, matched against a heading's parsed
# TEXT (``_atx_heading_text``) at the level declared beside each pattern. No
# opener re-expresses the CommonMark spelling of a heading and none decides where
# a section ends: every pattern that tried lost a rule — first the heading levels
# that end a section, then the indentation a heading may carry (hstack#1526).
_TRACKING_FINDINGS_HEADING_RE = re.compile(r"^Source [^\n]+ findings$")


_TRACKING_FINDINGS_HEADING_LEVEL = 2


# Any ATX heading (CommonMark 4.2), with the level it declares and its raw text.
# ``#hashtag`` is deliberately NOT one: the hashes must be followed by a space, a
# tab, or the end of the line, and a bare ``#note`` in a finding must not end the
# section that finding belongs to. Up to three spaces of indentation are part of
# the heading; a fourth makes the line indented code, never a heading.
_ATX_HEADING_RE = re.compile(r"^ {0,3}(?P<hashes>#{1,6})(?:[ \t]+(?P<text>.*))?[ \t]*$")


# The optional closing run of hashes an ATX heading may carry. It is not part of
# the heading's text and does not change its level, so ``### MEDIUM (1) ###``
# names the same section as ``### MEDIUM (1)`` and ``### ###`` is an EMPTY
# heading. It must open the text or follow a space or tab, so ``foo#`` keeps its
# hash.
_ATX_CLOSING_SEQUENCE_RE = re.compile(r"(?:^|(?<=[ \t]))#+[ \t]*$")


@dataclass(frozen=True)
class _LabelScanPage:
    """One label enumeration, with the window state observed when it was FETCHED.

    ``saturated`` answers "did GitHub fill the window?" and is captured at fetch
    time, never re-derived from ``len(rows)``. The two are not the same question
    once ``_record_created_tracker`` appends a locally filed tracker to the
    cached page: in a repo holding ``_TRACKER_LABEL_SCAN_LIMIT - 1`` trackers the
    first recovery of the sweep appends row number ``_TRACKER_LABEL_SCAN_LIMIT``,
    and a length-derived reading then refuses every later unmatched PR against a
    page GitHub had returned COMPLETE (hstack#1517 review HIGH). Recording the
    state separately fixes both directions: a locally appended row cannot
    manufacture saturation, and a genuinely full page stays saturated however the
    cached rows are mutated afterwards.
    """

    rows: list[dict[str, object]]
    saturated: bool


_LABEL_SCAN_CACHE: dict[tuple[str, tuple[str, ...]], _LabelScanPage] = {}


def reset_label_scan_cache() -> None:
    """Drop the cached label enumerations. Called once per CLI invocation.

    ``main`` calls this once per invocation, so a long-lived caller never reuses
    an ageing page across sweeps.

    Filing a tracker mid-sweep does NOT drop the cache: ``_record_created_tracker``
    appends the new row instead, because clearing re-paginated both repo-wide
    enumerations after every recovery and gave back the request cost the cache
    exists to avoid.

    What bounds the staleness this permits is not the cache lifetime but WHAT the
    cache is allowed to decide: candidate DISCOVERY only. Every row the watchdog
    is about to act on is re-read live first (``_reread_issue_row``).
    """
    _LABEL_SCAN_CACHE.clear()


# A hand-filed severity section heading, matched against the TEXT of an H3 and
# with its DECLARED count captured. The count is not decoration: a body headed
# ``### MEDIUM (0)`` with one bullet under it is self-contradictory, and
# discarding the number let it be accepted as an already-tracked match
# (hstack#1517 review MEDIUM).
_TRACKER_SEVERITY_HEADING_RE = re.compile(
    r"^(?:HIGH|MEDIUM|LOW)(?: \((?P<count>\d+)\))?$"
)


_TRACKER_SEVERITY_HEADING_LEVEL = 3


# How many issues each candidate query reads. ``gh`` paginates internally up to
# the limit, so the label scan really does walk past the first API page. A FULL
# page is a REFUSAL, not a warning: at that point a tracker beyond the window
# cannot be ruled out, and proceeding would file the duplicate this whole path
# exists to prevent (hstack#1517 review HIGH).
_TRACKER_LABEL_SCAN_LIMIT = 1000


_TRACKER_SEARCH_LIMIT = 20


# The canonical footer phrases + the blank-line-anchored stripper now live in
# the shared producer module (imported above) so the daemon and this watchdog
# cannot drift. This tracker-form matcher recognizes the same footer at the
# START of a line, regardless of preceding newlines: a legacy daemon tracker
# separated it from the empty ``_None._`` marker by a single newline, which the
# blank-line-anchored form never matches.
_TRACKER_FINDINGS_FOOTER_RE = re.compile(
    rf"(?m)^(?:{_CANONICAL_REVIEW_FOOTER_ALTERNATION})"
)


_AUTOMATED_VERDICT_RE = re.compile(r"(?m)^\s*Verdict:\s*\*\*(FAIL|PASS)\*\*")


_AUTOMATED_LEADING_SEVERITY_RE = re.compile(
    r"^\s*(?:-\s+)?\[(DESIGN[_ ]CONFLICT|HIGH|MEDIUM|LOW)\](?:\s+|$)(.*)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class WatchdogResult:
    """Outcome of reconciling one merged PR.

    ``status`` is one of:
      * ``recovered``      — a dropped deferral was found; tracking issue filed.
      * ``already-tracked``— a ``deferred-medium`` tracking issue already exists.
      * ``no-action``      — the merged head had no undeferred deferrable
                             findings (clean /
                             DESIGN_CONFLICT / follow-up PR / HIGH-no-ultramerge).
      * ``skipped``        — not actionable (PR not merged, no head SHA, or no
                             current-head verdict to extract findings from).
      * ``ticked``         — theme mode: a merged follow-up's ``Sections:`` were
                             ticked done on the theme trackers it references
                             (``--tick-theme-sections``, theme-medium-trackers PR 3).
    """

    pr_number: int
    status: str
    detail: str
    tracking_issue: int | None = None


def _log(message: str) -> None:
    """Emit a diagnostic the sweep log keeps, prefixed like every other line.

    stderr, because the stdout lines are the per-PR RESULTS ``main`` prints and a
    diagnostic must not be mistaken for one.
    """
    print(f"medium-defer-watchdog: {message}", file=sys.stderr)


#: Seconds after which one ``gh`` call of :func:`bounded_run_gh` is ended.
GH_CALL_SECONDS = 120.0


def bounded_run_gh(args: Sequence[str]) -> str:
    """:func:`_default_run_gh` whose every call ends at :data:`GH_CALL_SECONDS`, a refusal naming the call."""
    try:
        return _default_run_gh(args, timeout=GH_CALL_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise OrchestrateDeferError(f"`gh {' '.join(args[:3])}` did not answer in {GH_CALL_SECONDS:.0f} s") from exc


def _default_run_gh(args: Sequence[str], timeout: float | None = None) -> str:
    """Default gh runner; raises ``OrchestrateDeferError`` on non-zero exit, after the shared runner's bounded retry
    of a transport failure (hstack#6720)."""
    cmd = [gh_executable(), *args]
    result = run_gh(cmd, timeout=timeout)
    if result.returncode != 0:
        raise OrchestrateDeferError(
            f"gh failed: cmd={cmd!r} rc={result.returncode} stderr={result.stderr!r}"
        )
    return result.stdout


def _gh_json(run_gh: GhRunner, args: Sequence[str]) -> object:
    """Parse a gh JSON response, refusing an EMPTY one rather than reading None.

    "I could not look" and "I looked and there is nothing" are different
    answers, and this is the watchdog: its whole job is to notice something
    missing, so the second answer is the one that makes it stay quiet. Mapping
    a blank response onto a successful parse of ``null`` handed every caller
    the quiet answer whenever gh produced no output at all — the run went
    green precisely when it had failed to observe anything (hstack#1614).

    Three states, kept distinct:

    * empty / whitespace-only  -> raise. gh exiting 0 while saying nothing is
      an infrastructure failure, not a data answer. Every JSON-emitting form
      used here prints SOMETHING for an empty result (``[]`` for a list query,
      an object for ``--json`` on a single resource, ``null`` for a genuine
      JSON null), so a blank body never encodes one.
    * parses -> return the value, INCLUDING a legitimate ``null``.
    * does not parse -> raise (unchanged; already correct).

    A non-zero exit is already refused upstream in ``_default_run_gh``, so an
    empty body reaching here means gh reported success and returned nothing.
    """

    raw = run_gh(args)
    if not raw.strip():
        raise OrchestrateDeferError(
            f"gh returned an EMPTY response for args={list(args)!r} "
            f"(exit status was 0, {len(raw)} byte(s), whitespace only); "
            "refusing to read 'could not look' as 'nothing to report'"
        )
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OrchestrateDeferError(
            f"could not parse gh JSON for args={list(args)!r}: {exc}; raw={raw[:200]!r}"
        ) from exc


def _atx_heading_text(heading: re.Match[str]) -> str:
    """The heading's text: no indent, no opening hashes, no closing hash run.

    CommonMark strips the optional closing sequence before parsing the text, so
    ``### MEDIUM (1) ###`` names the same section as ``### MEDIUM (1)`` and
    ``### ###`` is an EMPTY heading rather than one titled ``###``.

    Backslash-escaped hashes (``### foo \\###``) are deliberately NOT decoded:
    inline escapes need an inline parser, and the only cost of leaving one in the
    text is that a tracker spelling its severity heading that way is not
    recognised as a severity section — a visible duplicate, never a dropped
    finding (``_tracker_findings_block``).
    """
    text = (heading.group("text") or "").strip()
    return _ATX_CLOSING_SEQUENCE_RE.sub("", text).strip()


def _fence_mask(text: str) -> list[bool]:
    """``True`` for every line a fenced code block covers, delimiters included.

    A ``#`` inside a fence is code, not a heading, so it must not end a section.
    Nothing here read fences before, and while the boundary stopped at ``#{1,3}``
    only that was survivable; ending a section at ANY heading level
    (hstack#1526) makes a fenced ``#### Evidence`` in a finding's own prose end
    the section that finding belongs to, which is the duplicate-filing outcome
    the boundary fix exists to remove.

    An unterminated fence covers the rest of the body, matching CommonMark and
    GitHub's own rendering.
    """
    mask: list[bool] = []
    open_fence = ""
    for line in text.splitlines():
        if open_fence:
            mask.append(True)
            if _closes_fence(line, open_fence):
                open_fence = ""
            continue
        opened = _fence_opener(line)
        mask.append(opened is not None)
        open_fence = opened or ""
    return mask


def _without_declared_counts(block: str) -> str:
    """A tracker's findings block with ``### MEDIUM (1)`` read as ``### MEDIUM``, when every count is true.

    A count that contradicts the bullets under it leaves the block as it is: no reading accepts a counted heading, so
    such a tracker still never answers for the verdict.
    """
    lines, fenced = block.splitlines(), _fence_mask(block)
    declared: dict[int, str] = {}  # as text: int() raises on a count of over 4,300 digits
    bullets: Counter[int] = Counter()
    section = -1
    for at, line in enumerate(lines):
        if fenced[at]:
            continue
        counted = _COUNTED_SEVERITY_HEADING_RE.fullmatch(line.strip())
        if counted is not None:
            lines[at], declared[at] = counted.group("heading"), counted.group("count").lstrip("0") or "0"
        if counted is not None or _TRACKING_SEVERITY_HEADING_RE.fullmatch(line.strip()):
            section = at
        elif _FINDING_RECORD_RE.match(line.strip()):
            bullets[section] += 1
    if not declared or any(str(bullets[at]) != count for at, count in declared.items()):
        return block
    return "\n".join(lines)
