#!/usr/bin/env python3
"""Attribute a RED ``main`` to one landed commit: the DECISION half.

:func:`attribute` proves both ends of the candidate range with the injected
probe, then bisects it, refusing by name (see :class:`main_red_attribution.Outcome`)
whenever it cannot measure. No I/O; the driver is ``main_red_attribute.py``.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_red_attribution import (  # noqa: E402
    Attribution,
    LandedChange,
    Outcome,
    Probe,
    ProbeResult,
    ProbeUnsoundError,
)


def _bisect(
    candidates: Sequence[LandedChange], probe: Probe,
    probes: list[tuple[str, ProbeResult]],
) -> LandedChange:
    """First candidate that FAILS, given the range's ends are already proven.

    Invariant on entry: the commit BEFORE ``candidates[0]`` passed (the good
    anchor) and ``candidates[-1]`` failed (the bad anchor). Both are established
    by :func:`attribute` before this is called, never assumed here.
    """
    low, high = 0, len(candidates) - 1
    while low < high:
        mid = (low + high) // 2
        result = probe(candidates[mid].sha)
        probes.append((candidates[mid].sha, result))
        if result is ProbeResult.UNRUNNABLE:
            raise ProbeUnsoundError(
                f"candidate {candidates[mid].sha[:9]} "
                f"({candidates[mid].subject}) could not be measured — the "
                f"failing node ids neither passed nor failed there. Refusing "
                f"to skip it and blame a neighbour.",
            )
        if result is ProbeResult.FAILED:
            high = mid
        else:
            low = mid + 1
    return candidates[low]


def declined(
    outcome: Outcome, reason: str, candidates: Sequence[LandedChange],
    node_ids: Sequence[str] = (),
    probes: Sequence[tuple[str, ProbeResult]] = (),
) -> Attribution:
    """An attribution that names no culprit, but still reports the range.

    Public because the DRIVER needs it too: an unreadable job log is a named
    refusal it has to render and post, not a traceback.
    """
    return Attribution(
        outcome=outcome, reason=reason, candidates=tuple(candidates),
        node_ids=tuple(node_ids), culprit=None, probes=tuple(probes),
    )


NO_NODE_IDS_REASON = (
    "the failing job log named no `FAILED <nodeid>` line, so there is no test "
    "to bisect on — this red is a gate, a build or a setup job, not a named "
    "test failure"
)
NO_PASSING_RUN_REASON = (
    "no run in the lookback window carried a PASSING verdict, so there is no "
    "known-good commit to bisect back to"
)
NO_CANDIDATES_REASON = (
    "nothing landed on the branch between the last passing verdict ({good}) and "
    "the failure ({bad}) — the same code passed and then failed, so this is a "
    "flake or an environment change, not a landed regression"
)
RANGE_END_MISMATCH = (
    "the candidate range must END at the failing commit: it ends at {end} but "
    "the red run ran on {bad}. A range that does not contain the failure "
    "cannot contain its cause."
)
BAD_ANCHOR_REASON = (
    "the reported failing tests did NOT fail at the red commit {bad} (probe "
    "said `{result}`) — this probe does not reproduce the reported failure, "
    "so bisecting with it would name a commit on evidence about a different "
    "question"
)
GOOD_ANCHOR_ALSO_FAILS_REASON = (
    "the failing tests ALSO fail at the last green commit {good} — the "
    "breakage predates the last passing verdict, so it is not attributable to "
    "anything in this range"
)
GOOD_ANCHOR_UNRUNNABLE_REASON = (
    "the failing tests could not be RUN at the last green commit {good} — "
    "they most likely did not exist yet, so a pass/fail boundary inside this "
    "range does not mean what a bisect would assume"
)
NO_ANCHOR_INVARIANT = (
    "attribute() reached the bisect with no known-good anchor; "
    "_precondition_refusal must have returned NO_GOOD_ANCHOR first."
)
"""The refusal texts, hoisted out of the branches that select them.

Module level so that each branch is the DECISION and nothing else: the
functions below stay inside the 30-executable-line cap without any of them
losing a word of its explanation.
"""


def _precondition_refusal(
    *,
    candidates: Sequence[LandedChange],
    node_ids: Sequence[str],
    bad_sha: str,
    good_sha: str | None,
) -> Attribution | None:
    """The refusals decidable BEFORE any probe is run, or ``None`` to proceed."""
    if not node_ids:
        return declined(Outcome.NO_NODE_IDS, NO_NODE_IDS_REASON, candidates, node_ids)
    if good_sha is None:
        return declined(
            Outcome.NO_GOOD_ANCHOR, NO_PASSING_RUN_REASON, candidates, node_ids,
        )
    if not candidates:
        return declined(
            Outcome.NO_CANDIDATES,
            NO_CANDIDATES_REASON.format(good=good_sha[:9], bad=bad_sha[:9]),
            candidates, node_ids,
        )
    if candidates[-1].sha != bad_sha:
        raise ValueError(
            RANGE_END_MISMATCH.format(end=candidates[-1].sha, bad=bad_sha),
        )
    return None


def _bad_anchor_refusal(
    *, candidates: Sequence[LandedChange], node_ids: Sequence[str],
    bad_sha: str, probe: Probe, probes: list[tuple[str, ProbeResult]],
) -> Attribution | None:
    """The reported tests must FAIL at the red SHA, or the probe is not it."""
    result = probe(bad_sha)
    probes.append((bad_sha, result))
    if result is ProbeResult.FAILED:
        return None
    return declined(
        Outcome.PROBE_UNSOUND,
        BAD_ANCHOR_REASON.format(bad=bad_sha[:9], result=result.value),
        candidates, node_ids, probes,
    )


def _good_anchor_refusal(
    *, candidates: Sequence[LandedChange], node_ids: Sequence[str],
    good_sha: str, probe: Probe, probes: list[tuple[str, ProbeResult]],
) -> Attribution | None:
    """The reported tests must PASS at the last green SHA, or there is no anchor."""
    result = probe(good_sha)
    probes.append((good_sha, result))
    if result is ProbeResult.PASSED:
        return None
    reason = (
        GOOD_ANCHOR_ALSO_FAILS_REASON if result is ProbeResult.FAILED
        else GOOD_ANCHOR_UNRUNNABLE_REASON
    )
    return declined(
        Outcome.NO_GOOD_ANCHOR, reason.format(good=good_sha[:9]),
        candidates, node_ids, probes,
    )


def _anchor_refusal(
    *,
    candidates: Sequence[LandedChange],
    node_ids: Sequence[str],
    bad_sha: str,
    good_sha: str,
    probe: Probe,
    probes: list[tuple[str, ProbeResult]],
) -> Attribution | None:
    """Prove both ends of the range, or refuse. ``None`` means proceed.

    This IS the probe-soundness rule: the reported node ids must FAIL at the
    red SHA and PASS at the last green SHA, or the probe is not measuring the
    reported failure and no bisect over it can mean anything. The BAD anchor is
    probed first, deliberately: a probe that does not reproduce the reported
    failure is the cheaper and more common refusal.
    """
    bad = _bad_anchor_refusal(
        candidates=candidates, node_ids=node_ids, bad_sha=bad_sha,
        probe=probe, probes=probes,
    )
    if bad is not None:
        return bad
    return _good_anchor_refusal(
        candidates=candidates, node_ids=node_ids, good_sha=good_sha,
        probe=probe, probes=probes,
    )


def _attributed(
    *, culprit: LandedChange, candidates: Sequence[LandedChange],
    node_ids: Sequence[str], probes: Sequence[tuple[str, ProbeResult]],
) -> Attribution:
    """The one outcome that NAMES a commit."""
    return Attribution(
        outcome=Outcome.ATTRIBUTED,
        reason=(
            f"{culprit.label()} is the first commit on the branch where "
            f"{len(node_ids)} reported failing test(s) stop passing"
        ),
        candidates=tuple(candidates), node_ids=tuple(node_ids),
        culprit=culprit, probes=tuple(probes),
    )


def _searched(
    *, candidates: Sequence[LandedChange], node_ids: Sequence[str],
    probe: Probe, probes: list[tuple[str, ProbeResult]],
) -> Attribution:
    """Bisect the proven range, or refuse on the first unmeasurable candidate."""
    try:
        culprit = _bisect(candidates, probe, probes)
    except ProbeUnsoundError as exc:
        return declined(
            Outcome.PROBE_UNSOUND, str(exc), candidates, node_ids, probes,
        )
    return _attributed(
        culprit=culprit, candidates=candidates, node_ids=node_ids, probes=probes,
    )


def attribute(
    *,
    candidates: Sequence[LandedChange],
    node_ids: Sequence[str],
    bad_sha: str,
    good_sha: str | None,
    probe: Probe,
) -> Attribution:
    """Name the landed change that turned ``node_ids`` red, or say why not.

    ``candidates`` is the first-parent range ``good_sha..bad_sha``, oldest
    first, ending at ``bad_sha`` itself.
    """
    early = _precondition_refusal(
        candidates=candidates, node_ids=node_ids, bad_sha=bad_sha,
        good_sha=good_sha,
    )
    if early is not None:
        return early
    if good_sha is None:  # pragma: no cover — _precondition_refusal refused it
        raise RuntimeError(NO_ANCHOR_INVARIANT)
    probes: list[tuple[str, ProbeResult]] = []
    unsound = _anchor_refusal(
        candidates=candidates, node_ids=node_ids, bad_sha=bad_sha,
        good_sha=good_sha, probe=probe, probes=probes,
    )
    if unsound is not None:
        return unsound
    return _searched(
        candidates=candidates, node_ids=node_ids, probe=probe, probes=probes,
    )


__all__ = ["attribute", "declined"]
