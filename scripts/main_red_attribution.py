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
    "parse_first_parent_log",
    "parse_pr_number",
    "tail",
]
