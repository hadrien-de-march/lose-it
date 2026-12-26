"""Which ATTEMPT published a status, and does a signature repeat across them?

Split out of ``ci_janitor_lane_evidence.py`` (agent-review MEDIUM: that module
exceeded the 400-line cap) — this half answers "how many PROVABLY DISTINCT
attempts saw this failure?", a self-contained question ``ci_janitor_lane_evidence``
then reads a verdict out of. See that module's docstring for the shape of the
larger defect (#8408) this closes.
"""

from __future__ import annotations

import re
import sys
from collections import Counter
from enum import Enum
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest_node_id  # noqa: E402 — sys.path bootstrap must precede the import

#: Separate failing attempts that must agree before a red is called REPEATABLE.
#: Two is the smallest number that can distinguish "it failed" from "it fails":
#: one observation is compatible with a flake, and every additional attempt
#: costs a full lane run on a shared self-hosted pool, so waiting for a third
#: buys no information the second has not already given.
MIN_OBSERVATIONS = 2

#: ``…/actions/runs/<id>`` with an OPTIONAL ``/attempts/<n>``. The optional half
#: is what keeps a status written before #8408 readable instead of unparseable.
_RUN_URL = re.compile(r"/actions/runs/(?P<run>\d+)(?:/attempts/(?P<attempt>\d+))?")

#: The single bucket every row with no usable attempt identity shares.
UNKNOWN_RUN = "run:unknown"

#: The key of the SYNTHETIC entry ``_finalize_groups`` appends to keep a
#: stood-down row's unparseable evidence visible. It names no attempt, so it is
#: its own key rather than ``UNKNOWN_RUN``: a caller counting attempts must be
#: able to tell it from a real one by structure (agent-review LOW, #1873).
DROPPED_UNPARSEABLE = "run:dropped-unparseable"


class Readability(Enum):
    """How much of a failure description ``signatures`` could read.

    Three states, not a boolean, because "could not be parsed" and "named no
    test" were one ``True`` and were both reported as unreadable: ``FAILED:
    quality`` -- the normal shape of a lane that died before pytest's short
    summary -- raised a false incompleteness alarm (agent-review MEDIUM, #1873).
    """

    #: A clean, fully resolved, non-empty node-id set.
    NODE_IDS = "node-ids"
    #: Readable text that names no test. Its exact text is its signature, and
    #: exact text is fully checkable for repetition.
    NO_NODE_ID = "no-node-id"
    #: Elided, blank, a parse that could not be resolved, or a line of bracketed
    #: ids that could also be one id: which single ids failed is not certain.
    UNPARSEABLE = "unparseable"


def run_identity(entry: dict[str, Any]) -> str:
    """Which ATTEMPT published this status.

    AGENT-REVIEW HIGH on #8408 round 3. Counting STATUS ROWS re-opened, by
    another route, the very defect the repetition rule closed: several lanes of
    ONE workflow run each publish a ``ci-lane-failure`` before the fleet-wide
    fail-fast cancels the run, so two lanes naming the same test in a SINGLE
    flaky run cleared the ">= 2 observations" bar without anything having
    repeated — and the janitor then refused that head's rerun permanently.

    Repetition has to mean "across separate ATTEMPTS", so rows are grouped by
    attempt identity before anything is counted. ``target_url`` carries it:
    ``scripts/ci-lane-fail-fast.sh`` points it at
    ``/actions/runs/<id>/attempts/<n>``.

    THE ATTEMPT SEGMENT IS LOAD-BEARING, in the opposite direction. ``gh run
    rerun`` starts attempt N+1 on the SAME run id, so grouping on the run id
    alone would collapse every attempt of a run into ONE observation and the
    measured #8356 case — fifty attempts of run 33853962232 — could never be
    recognised as deterministic at all.

    UNKNOWN IDENTITY COLLAPSES TO ONE GROUP, deliberately. A status written
    before the attempt segment existed, or with no ``target_url``, cannot be
    told apart from any other such row; treating each as its own attempt is
    exactly the over-count this exists to stop. One shared bucket means those
    rows contribute at most one observation, so the failure direction is toward
    ``single`` — toward rerunning — which is the safe one.
    """
    return attempt_key_from_url(str(entry.get("target_url") or ""))


def attempt_key_from_url(url: str) -> str:
    """The run+attempt identity in a ``.../actions/runs/<id>[/attempts/<n>]``
    URL, or ``UNKNOWN_RUN``. ONE parser for both channels: ``run_identity``
    reads a status's ``target_url`` and the uncapped id channel reads a check
    run's ``details_url`` (``ci_janitor_lane_evidence_channel``), so the two can
    never disagree about which attempt a row belongs to.
    """
    match = _RUN_URL.search(url)
    if match is None:
        return UNKNOWN_RUN
    run_id, attempt = match.group("run"), match.group("attempt")
    if attempt is None:
        # Pre-#8408 status: the run is known, the attempt is not. Every such row
        # for that run shares one bucket, for the reason run_identity documents.
        return f"run:{run_id}#unknown-attempt"
    return f"run:{run_id}#{attempt}"


def _is_identified(key: str) -> bool:
    """Does ``key`` name a PROVABLY distinct attempt (a known run+attempt
    pair)? False for both unidentified shapes: ``UNKNOWN_RUN`` (no run at
    all) and ``run:N#unknown-attempt`` (a known run, unknown attempt)."""
    return key != UNKNOWN_RUN and not key.endswith("#unknown-attempt")


def _run_id_of(key: str) -> str | None:
    """The run-id portion of a ``run_identity`` key, or ``None`` for
    ``UNKNOWN_RUN`` (which names no run at all)."""
    if key == UNKNOWN_RUN:
        return None
    return key.split("#", 1)[0]


def group_by_attempt(
    failures: list[dict[str, Any]],
) -> list[tuple[str, frozenset[str], bool]]:
    """One entry per PROVABLY DISTINCT attempt: ``(key, signatures,
    had_unreadable_row)``.

    Order is preserved (newest first) so the caller can still name the newest
    failure. Signatures are UNIONED within an attempt, which is what makes two
    lanes of one run a single observation. ``had_unreadable_row`` is True when
    at least one of that attempt's OWN lanes had an UNPARSEABLE description
    (``description_is_diagnostic``; agent-review MEDIUM: unioning an empty set into
    an otherwise-readable attempt is a silent no-op, so a truncated lane
    sitting beside a readable one in the SAME attempt left no trace at all —
    ``_single_verdict`` could not tell "this attempt's history is complete"
    from "part of it was unreadable and might have hidden a repeat").

    AGENT-REVIEW HIGH on this PR, three times. An unidentified row — no
    ``target_url`` at all, or a known run with no attempt segment — cannot be
    told apart from a KNOWN attempt of the SAME run, so it must never
    independently corroborate one. The first attempted fix folded it into
    "the run's known bucket", singular, wrong the moment a run has TWO known
    attempts (assigns it to whichever bucket was scanned first). The second
    fix collapsed EVERY unidentified row into ONE GLOBAL bucket regardless of
    run id — which threw away real information: a run id IS proof of
    distinctness even without an attempt segment (``gh run rerun`` cannot
    change a status's run id), so two legacy statuses naming DIFFERENT known
    runs (``/actions/runs/9`` vs. ``/actions/runs/8``) are two genuinely
    separate observations, not one. Rows are now bucketed by their FULL key
    (so different runs never share a bucket); a bucket is dropped from
    corroboration only when it cannot be PROVED distinct from some other
    bucket in the same failure set.

    THE FOURTH FIX (agent-review HIGH, round 14) corrected what "proved
    distinct" means for the RUN-LESS bucket. A run id is the only thing that
    ever proves two buckets apart, so a row carrying none is no more distinct
    from a LEGACY run-bearing row than from an identified one -- yet the rule
    stood it down only when an IDENTIFIED attempt existed. Two rows naming the
    same test, one on ``/actions/runs/9`` and one with no ``target_url`` at
    all, therefore read as two attempts and marked the head deterministic,
    suppressing a rerun that should have run. ``UNKNOWN_RUN`` now stands aside
    whenever ANY run-bearing bucket exists, identified or legacy.
    """
    identified_order: list[str] = []
    identified: dict[str, set[str]] = {}
    had_unreadable: dict[str, bool] = {}
    legacy_order: list[str] = []
    legacy: dict[str, set[str]] = {}
    legacy_unreadable: dict[str, bool] = {}
    known_runs: set[str] = set()
    for entry in failures:
        key = run_identity(entry)
        description = str(entry.get("description") or "")
        sig = signatures(description)
        diagnostic = description_is_diagnostic(description)
        if _is_identified(key):
            known_runs.add(_run_id_of(key))
            _bump_bucket(identified, had_unreadable, identified_order, key, sig, diagnostic)
        else:
            _bump_bucket(legacy, legacy_unreadable, legacy_order, key, sig, diagnostic)

    return _finalize_groups(
        identified_order, identified, had_unreadable,
        legacy_order, legacy, legacy_unreadable, known_runs,
    )


def _bump_bucket(
    buckets: dict[str, set[str]],
    unreadable: dict[str, bool],
    order: list[str],
    key: str,
    sig: frozenset[str],
    diagnostic: bool,
) -> None:
    """UNION ``sig`` into ``buckets[key]``, creating it (and recording first
    appearance in ``order``) if this is the key's first row."""
    if key not in buckets:
        buckets[key] = set()
        unreadable[key] = False
        order.append(key)
    buckets[key] |= sig
    unreadable[key] = unreadable[key] or diagnostic


def _finalize_groups(
    identified_order: list[str],
    identified: dict[str, set[str]],
    had_unreadable: dict[str, bool],
    legacy_order: list[str],
    legacy: dict[str, set[str]],
    legacy_unreadable: dict[str, bool],
    known_runs: set[str],
) -> list[tuple[str, frozenset[str], bool]]:
    """Build ``group_by_attempt``'s result list from its scan state.

    A LEGACY (unidentified) bucket keeps its OWN entry — and so
    independently corroborates — only while no OTHER bucket here could be
    the same attempt. A RUN ID is the only thing that ever proves two buckets
    apart, which splits the unidentified rows in two:

    * A bucket that NAMES a run (``run:N#unknown-attempt``) is proved distinct
      from every bucket of a DIFFERENT run, so it stands down only when run N
      itself already has a KNOWN attempt here — the one bucket it cannot be
      told apart from.
    * The RUN-LESS bucket (``UNKNOWN_RUN``) names nothing, so it is not
      distinct from ANY run-bearing bucket — a legacy one exactly as much as
      an identified one. It corroborates only when no run-bearing bucket
      exists at all. Every URL-less row shares this ONE bucket, so "several of
      them" is still one observation, never several.
    """
    result = [
        (key, frozenset(identified[key]), had_unreadable[key])
        for key in identified_order
    ]
    run_bearing = bool(known_runs) or any(
        _run_id_of(key) is not None for key in legacy_order
    )
    dropped_diagnostic = False
    for key in legacy_order:
        run_id = _run_id_of(key)
        ambiguous = (run_id in known_runs) if run_id is not None else run_bearing
        if ambiguous:
            dropped_diagnostic = dropped_diagnostic or legacy_unreadable[key]
            continue
        result.append((key, frozenset(legacy[key]), legacy_unreadable[key]))
    if dropped_diagnostic:
        # agent-review MEDIUM: correctly excluded from corroboration, but its
        # UNREADABILITY must still be visible -- a role the round-14 widening
        # above leaves untouched, so standing MORE buckets down never makes
        # their unreadable evidence invisible. An empty-signature entry
        # cannot ever win `repeated_signature` or shift a `deterministic`
        # verdict, so it is safe to add even though it names no real attempt.
        result.append((DROPPED_UNPARSEABLE, frozenset(), True))
    return result


def signatures(description: str) -> frozenset[str]:
    """What this observation claims failed.

    AGENT-REVIEW HIGHs on #8408 rounds 5 and 6. A regex that read characters
    INSIDE a parameter as structural merged ``t[value=1]`` with ``t[value=2]``;
    a whitespace split then merged ``t[foo] bar]`` with ``t[foo] baz]`` on their
    common balanced prefix. Both manufactured the repetition that marks a head
    deterministic and refuses its reruns forever.

    AN UNRESOLVED PARSE FALLS BACK TO THE WHOLE DESCRIPTION, never to partial
    ids — and it cannot do otherwise now, because ``Unresolved`` carries no id
    set to fall back TO. Exact text is the coarsest honest signal: two attempts
    whose descriptions are BYTE-IDENTICAL did repeat whatever they say, two that
    differ did not, and it can never merge two distinct parametrisations. A line
    that ``pytest_node_id.one_id_reading`` says could be one id or several falls
    back to its whole text for the same reason: ``t[foo] b.py::u[x]`` and
    ``t[foo] b.py::u[y]`` must not repeat on a shared ``t[foo]`` that may be a
    cut-off id. The exact text holds —
    UNLESS the identical bytes are themselves an ELISION (agent-review HIGH on
    this PR). ``ci-lane-fail-fast.sh`` caps every description at 140 characters
    with a trailing ``...``, so two DIFFERENT full ids that happen to share
    their first ~137 characters are truncated to the SAME text — the differing
    suffix is exactly what was cut off, so matching that truncated text proves
    nothing. An elided description therefore contributes NO signature at all:
    it can never self-corroborate, with itself or with anything else.
    ``ci_janitor_lane_evidence._classify_failures`` separately reports
    ``indeterminate`` — not a false ``single`` — when EVERY attempt's
    contribution is empty this way.
    """
    text = description or ""
    if pytest_node_id.elision_reason(text) is not None:
        return frozenset()
    parsed = pytest_node_id.parse(text)
    if (
        isinstance(parsed, pytest_node_id.Resolved)
        and parsed.ids
        and pytest_node_id.one_id_reading(text) is None
    ):
        return parsed.ids
    return frozenset({text.strip()}) - {""}


def description_readability(description: str) -> Readability:
    """Which ``Readability`` state ``description`` is in.

    ``UNPARSEABLE`` covers every fallback: elision (``signatures`` returns empty)
    AND a bracket-imbalance ``Unresolved`` or a line that could be one id or
    several (``signatures`` still returns the non-empty raw-text fallback, which
    legitimately corroborates -- "exact text is the coarsest honest signal" --
    but its single ids are not certain; agent-review MEDIUM). A blank description
    is unparseable too: it says nothing at all. A readable description that names
    no test is ``NO_NODE_ID``, a different state with a different meaning.
    """
    text = description or ""
    if not text.strip() or pytest_node_id.elision_reason(text) is not None:
        return Readability.UNPARSEABLE
    parsed = pytest_node_id.parse(text)
    if isinstance(parsed, pytest_node_id.Unresolved) or pytest_node_id.one_id_reading(text) is not None:
        return Readability.UNPARSEABLE
    return Readability.NODE_IDS if parsed.ids else Readability.NO_NODE_ID


def description_is_diagnostic(description: str) -> bool:
    """Is this description ``UNPARSEABLE``? ``group_by_attempt`` uses this,
    not ``not signatures(...)``, to decide whether an attempt had an
    unparseable LANE. A readable description naming no test is NOT diagnostic.
    """
    return description_readability(description) is Readability.UNPARSEABLE


def repeated_signature(observations: list[frozenset[str]]) -> str | None:
    """The signature seen on >= MIN_OBSERVATIONS SEPARATE attempts, if any.

    Counted per OBSERVATION, never per occurrence: one status naming the same
    test twice is still one attempt, and letting it self-corroborate would
    reintroduce the single-failure inference through the back door.
    """
    counts: Counter[str] = Counter()
    for observed in observations:
        counts.update(sorted(set(observed)))  # sorted: a tie names the same signature in every run
    for signature, seen in counts.most_common():
        if seen >= MIN_OBSERVATIONS:
            return signature
    return None
