#!/usr/bin/env python3
"""Attribute a RED ``main`` to the LANDED COMMIT -- and the PR -- that caused it: the data half.

The verdict watchdog (``pytest_freshness_watchdog.py``) says *"the newest run
carrying a verdict FAILED"* plus the SHA it tested. That SHA names every merge
since the last green verdict at once. This module and :mod:`main_red_bisect`
narrow it to ONE landed commit. They perform NO I/O: they take an
already-parsed commit list, already-extracted failing node ids and an INJECTED
probe; the driver (``main_red_attribute.py``) supplies the git and ``gh`` calls.
Ported from the donor consumer's ``main_red_attribution.py`` (porting program,
Prompt 16) and split in two to stay inside the 400-line file cap.

## Why the unit is the FIRST-PARENT commit, not ``--merges``

A squash-merging repository lands most PRs as single-parent commits, so
``git log --merges`` finds nothing; ``main`` may also carry real two-parent
merges. The unit true for BOTH is the first-parent line: every commit on it is
one landed PR, and its subject carries the PR number GitHub appended.

## Why every non-attribution is its own named outcome

An attribution that guesses sends the wrong author to a cold diff and teaches
the reader that the alert is noise. So each way to decline is a distinct
:class:`Outcome` with its own reason, and every one still reports the
CANDIDATE RANGE -- strictly more than the tip SHA the alert names.

## The probe soundness rule

The failing node ids must FAIL at the red SHA and PASS at the last green SHA,
or the probe is not measuring the reported failure and the search is refused.
A candidate whose probe is ``UNRUNNABLE`` is NEVER skipped over: skipping it
would hand the blame to its neighbour on an absence of measurement.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

FAILED_ANCHOR_RE = re.compile(r"(?:^|\s)FAILED\s+")
r"""Where a ``FAILED <nodeid>`` entry starts in pytest's short summary.

Not anchored at the start of the line: a job log line arrives prefixed with the
job name, step name and an ISO timestamp, so ``^FAILED`` would match nothing in
the very logs this reads. The node id itself is NOT part of this pattern — it
is recovered by :func:`_scan_node_id`, a bracket-depth scan rather than a
regex, because no fixed-nesting regex can preserve a pytest parameter's
contents. ``\S+::\S+`` (the original form) stopped at the first space and
captured ``test_x[foo`` out of ``test_x[foo bar]``, which then probes as a
nonexistent test, reads back as ``UNRUNNABLE`` and blocks the attribution of a
failure the log named correctly. Widening it to allow
ONE level of bracket nesting (``test_x[a-[1, 2]]``) still truncated
``test_x[foo::bar baz]`` to ``test_x[foo::bar`` (the ``::`` inside the
parameter was read as a node separator) and ``test_x[foo]bar]`` to
``test_x[foo]`` (a value containing a literal ``]`` closed the match early) —
both are real pytest parameter shapes, since pytest never escapes a
parametrize id's own repr.
"""


LINE_BOUNDARY = "\r\n"
"""Characters that END a node-id scan whatever its bracket depth.

A node id never spans lines — that is a fact about pytest's grammar, not a
tolerance — so the scan stops here even mid-bracket. Without this bound an
unmatched ``[`` keeps depth above zero forever and every subsequent newline is
just more whitespace, so ONE malformed line swallows the entire remainder of
the job log into a single bogus id. The old
fixed-nesting regex could not run past a line; a scan can, so the bound has to
be written down.
"""


def _scan_node_id(text: str, start: int) -> tuple[str, bool]:
    """The node id beginning at ``start``, found by SCANNING, not matching.

    Returns ``(token, unterminated)``: the scanned text, and whether the scan
    ended with an open bracket still unclosed.

    A node id ends at the first whitespace character encountered while its
    bracket depth is back to zero, at a LINE BOUNDARY whatever the depth, or at
    the end of ``text``. Depth counts ``[`` against ``]``, clamped at zero so
    that a parameter value which itself contains an unmatched ``]``
    (``test_x[foo]bar]``) is read as an ordinary character rather than driving
    the count negative and ending the scan early — the failure mode a
    fixed-nesting regex could not avoid, because it treats every bracket as
    structural. A space is only a boundary OUTSIDE brackets: inside them
    (``test_x[foo bar]``) it is part of the opaque parameter, and once depth
    returns to zero pytest's own ``- AssertionError: ...`` tail starts with a
    space, so it is correctly excluded without special-casing it. The suffix's
    contents are never interpreted — only whitespace, line boundaries and
    bracket depth decide where it ends.

    An unmatched ``[`` is reported rather than resolved. Truncating such a
    token at the newline and returning it quietly would swap an unbounded
    over-read for a confidently WRONG id, which probes as ``UNRUNNABLE`` and
    blocks or misattributes the red — the class this scan exists to
    prevent. The caller surfaces it, naming the line.
    """
    depth = 0
    pos = start
    length = len(text)
    while pos < length:
        char = text[pos]
        if char in LINE_BOUNDARY:
            break
        if char == "[":
            depth += 1
        elif char == "]":
            depth = max(depth - 1, 0)
        elif char.isspace() and depth == 0:
            break
        pos += 1
    return text[start:pos], depth > 0


UNBALANCED_BRACKET = (
    "pytest short-summary line has an unbalanced '[' in its node id, so the "
    "scan reached the end of the line with a bracket still open and "
    "cannot tell where the id ends: {token!r} (in line {line!r}). Refusing to "
    "return a truncated id: probing the wrong node reads back as UNRUNNABLE "
    "and blocks or misattributes the red."
)
"""Loud refusal for a node id whose bracket never closes on its own line."""

AMBIGUOUS_PARAM_END = (
    "pytest short-summary line carries a parameterized node id {token!r} and "
    "its remainder {tail!r} contains another '] - ', so the id may end at that "
    "later bracket instead (a parameter id may hold ']' and ' - '): {line!r}. "
    "Refusing to return it: the text alone cannot say which ']' closes the id, "
    "and a shorter id may name a DIFFERENT test, so bisecting on it attributes "
    "the red to the wrong PR."
)

AMBIGUOUS_TAIL = (
    "pytest short-summary line continues after the scanned node id with "
    "{tail!r}, which is not the end of the line, pytest's ' - ' separator or another FAILED "
    "entry, so a parameter id holding '] ' was cut short: {token!r} (in "
    "line {line!r}). Refusing to return it: a shorter id may name a DIFFERENT "
    "test, and bisecting on that one attributes the red to the wrong PR."
)
"""Loud refusal for a node id the line does not delimit unambiguously."""

PR_NUMBER_RE = re.compile(r"\(#(\d+)\)")
"""GitHub's ``(#N)`` suffix on a squashed or merged commit subject.

The LAST match wins, not the first. A squash subject routinely carries two —
``fix(guards): ...`` — where ``#12`` is the issue the title
cites and ``#34`` is the PR that landed it. Taking the first would name an
issue as though it were the PR.
"""

RECORD_SEP = "\x1f"
"""Field separator for the driver's ``git log --format`` output.

A unit separator rather than a space or a tab because a commit SUBJECT may
contain either, and splitting on one that the data can contain is how a
subject's tail becomes a phantom field.
"""


class ProbeResult(StrEnum):
    """What running the failing node ids at one commit proved."""

    PASSED = "passed"
    FAILED = "failed"
    UNRUNNABLE = "unrunnable"
    """Neither — the tree could not answer the question.

    Uncollectable node id, import error, timeout, or a pytest usage/internal
    error. It is deliberately NOT collapsed into either verdict: a commit that
    cannot be measured is not evidence, and treating it as one is exactly how
    a wrong PR gets named.
    """


MAX_DIAGNOSTIC_CHARS = 2000
"""How much of a probe's stdout/stderr is retained per stream.

Enough to carry a traceback or a collection error into the posted refusal,
bounded so that one runaway probe cannot render a GitHub comment unpostable.
"""


@dataclass(frozen=True)
class ProbeDiagnostic:
    """WHY one probe answered what it answered, kept beside the answer.

    ``ProbeResult`` alone collapses a timeout, an import error, a collection
    error and a pytest usage error into one uncontextualised ``UNRUNNABLE``, so
    neither the workflow log nor the posted refusal could say what happened
   . Every field here is evidence a human needs to
    reproduce the probe by hand.
    """

    sha: str
    result: ProbeResult
    reason: str
    """A NAMED cause, e.g. ``timed out after 900.0s`` — never bare "unrunnable"."""

    exit_code: int | None = None
    """``None`` only when the probe never produced one (a timeout)."""

    stdout_tail: str = ""
    stderr_tail: str = ""

    def label(self) -> str:
        """One line naming the SHA, the verdict and the cause."""
        code = "no exit code" if self.exit_code is None else f"exit={self.exit_code}"
        return f"`{self.sha[:9]}` → `{self.result.value}` ({code}) — {self.reason}"


def tail(text: str, *, limit: int = MAX_DIAGNOSTIC_CHARS) -> str:
    """The LAST ``limit`` characters, marked when anything was dropped.

    The tail, not the head: a pytest traceback and a collection error both put
    the cause at the END of the stream.
    """
    if len(text) <= limit:
        return text
    return f"…[{len(text) - limit} earlier chars omitted]…" + text[-limit:]


class Outcome(StrEnum):
    """The attribution's own verdict, one value per way it can end."""

    ATTRIBUTED = "attributed"
    NO_NODE_IDS = "no_node_ids"
    """The red is not a named test failure (a gate, a build, a setup job)."""

    NO_GOOD_ANCHOR = "no_good_anchor"
    """No passing run to bisect back to, or the node ids do not exist there."""

    NO_CANDIDATES = "no_candidates"
    """Nothing landed between the last pass and the failure."""

    PROBE_UNSOUND = "probe_unsound"
    """The probe does not reproduce the reported failure, or hit UNRUNNABLE."""

    LOG_UNAVAILABLE = "log_unavailable"
    """GitHub no longer serves the failed job's log, so there is nothing to read.

    An ORDINARY, EXPECTED condition rather than an anomaly: log retention
    expires, and a reaped or cancelled job may never have uploaded one at all —
    and the older the red, the likelier it is, which is exactly when
    attribution is most wanted. It is a NAMED REFUSAL, not a crash: the rolling
    issue still receives the run, the job id and the reason. Genuine
    anomalies — auth, network, a malformed response — remain loud failures and
    never reach this outcome.
    """


@dataclass(frozen=True)
class LandedChange:
    """One commit on ``main``'s first-parent line: one landed PR."""

    sha: str
    subject: str
    pr_number: int | None
    """``None`` when the subject carries no ``(#N)``.

    Reported as unknown rather than inferred. A commit with no PR number is
    itself worth seeing — on a repo whose rule is "never push directly to
    `main`", it means something landed outside the PR flow.
    """

    def label(self) -> str:
        """How this change is named to a human reading the alert."""
        pr = f"#{self.pr_number}" if self.pr_number is not None else "no PR number"
        return f"`{self.sha[:9]}` ({pr}) {self.subject}"


@dataclass(frozen=True)
class Attribution:
    """The result. Always carries the candidate range, culprit or not."""

    outcome: Outcome
    reason: str
    candidates: tuple[LandedChange, ...]
    node_ids: tuple[str, ...]
    culprit: LandedChange | None = None
    probes: tuple[tuple[str, ProbeResult], ...] = ()
    """Every probe actually run, in order, as ``(sha, result)``.

    Kept so the alert can show its work: an attribution nobody can check is a
    claim, and this channel exists because an unchecked claim was believed.
    """


Probe = Callable[[str], ProbeResult]
"""Run the failing node ids at one commit SHA and say what happened."""


def failing_node_ids(log_text: str) -> tuple[str, ...]:
    """Every ``FAILED <nodeid>`` in a job log, deduplicated, in log order.

    ``::`` is REQUIRED in the scanned token so that prose containing the word
    FAILED (e.g. "the deploy gate FAILED because ...") cannot contribute a
    phantom node id — a bare word has no ``::`` and is silently skipped. That
    same filter runs BEFORE the unbalanced-bracket refusal below, so ordinary
    prose carrying a stray ``[`` is still prose and not a hard failure; only a
    token that would otherwise be RETURNED as a node id can raise.

    Raises:
        ValueError: a ``::``-bearing token whose ``[`` never closes before the
            end of its line, or one followed by anything but the end of the
            line, pytest's `` - `` separator or the next ``FAILED``. Returning either would
            hand the driver a truncated id, which may be a DIFFERENT test.
    """
    seen: dict[str, None] = {}
    for match in FAILED_ANCHOR_RE.finditer(log_text):
        node_id, unterminated = _scan_node_id(log_text, match.end())
        if "::" not in node_id:
            continue
        refusal = _delimiting_refusal(log_text, match, node_id, unterminated)
        if refusal is not None:
            raise ValueError(refusal)
        seen.setdefault(node_id, None)
    return tuple(seen)


def _delimiting_refusal(
    log_text: str, match: re.Match[str], node_id: str, unterminated: bool,
) -> str | None:
    """Why ``node_id`` cannot be trusted as the WHOLE id on its line, or ``None``."""
    line_start = log_text.rfind("\n", 0, match.end()) + 1
    line_end = log_text.find("\n", match.end())
    line = log_text[line_start:] if line_end < 0 else log_text[line_start:line_end]
    if unterminated:
        return UNBALANCED_BRACKET.format(token=node_id, line=line)
    tail = line[match.end() - line_start + len(node_id):].rstrip("\r")
    if tail.strip() and not tail.startswith((" - ", " FAILED ")):
        return AMBIGUOUS_TAIL.format(tail=tail, token=node_id, line=line)
    # A later "] - " is another place where pytest's own separator could
    # follow the id's closing bracket, so the line has two readings and the
    # text cannot choose. A ']' elsewhere in the message (assert [1] == [2])
    # is not followed by the separator and stays part of the message.
    if node_id.endswith("]") and "] - " in tail:
        return AMBIGUOUS_PARAM_END.format(tail=tail, token=node_id, line=line)
    return None


def parse_pr_number(subject: str) -> int | None:
    """The PR number GitHub appended to a landed commit subject, if any."""
    matches = PR_NUMBER_RE.findall(subject)
    return int(matches[-1]) if matches else None


def parse_first_parent_log(text: str) -> tuple[LandedChange, ...]:
    """Parse ``git log --first-parent --format=%H<US>%s``, OLDEST FIRST.

    git prints newest-first; the order is reversed here, once, so that every
    consumer indexes the range the way a bisect reasons about it. Reversing at
    the call site instead is how one caller eventually does not.
    """
    changes: list[LandedChange] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        sha, sep, subject = line.partition(RECORD_SEP)
        if not sep:
            raise ValueError(
                f"git log line has no {RECORD_SEP!r} separator, so its subject "
                f"cannot be told from its SHA: {line!r}. The driver must use "
                f"--format=%H{RECORD_SEP}%s.",
            )
        changes.append(
            LandedChange(
                sha=sha.strip(), subject=subject.strip(),
                pr_number=parse_pr_number(subject),
            ),
        )
    changes.reverse()
    return tuple(changes)


class ProbeUnsoundError(RuntimeError):
    """A probe could not measure a commit, so the search must not continue."""




__all__ = [
    "MAX_DIAGNOSTIC_CHARS",
    "Attribution",
    "LandedChange",
    "Outcome",
    "Probe",
    "ProbeDiagnostic",
    "ProbeResult",
    "ProbeUnsoundError",
    "UNBALANCED_BRACKET",
    "failing_node_ids",
    "parse_first_parent_log",
    "parse_pr_number",
    "tail",
]
