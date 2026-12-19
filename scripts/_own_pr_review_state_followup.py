"""When a deferral's follow-up PR may defer its OWN new MEDIUM findings (hstack#4702).

OPERATOR RULING 2026-11-23 (DECIDED on lose-it#18222, then its
amendment "eventually make the review safe to avoid issues"): a follow-up PR —
one that fixes a ``deferred-medium`` tracker — follows the SAME deferral
workflow as any parent. Rounds 1-2 of a MEDIUM-only verdict file a tracker plus
the cross-link and merge; from round 3 the MEDIUMs are fixed in the PR. The
classifier used to return ``medium_only_in_followup`` ("no recursive deferral")
whatever the round, so a follow-up whose review kept finding new MEDIUMs never
merged.

Three safeguards come with the ruling, and this module is the one place the
classifier (``_own_pr_review_state_medium.py``) and the merge gate
(``followup_deferral_gate.py``) read them from:

1. **The originals cannot be re-deferred.** Agent Review is given the
   tracker's findings on a follow-up and grades each one, against the code at
   the PR head, in a ``### Deferred originals`` section of the verdict. An
   UNRESOLVED original blocks the merge as a HIGH does. The originals are the
   entries of the tracker's machine-written manifest
   (``_own_pr_review_state_manifest``, round 5 of #4704), never its Markdown;
   the runner names each ``<owner>/<repo>#<n>.<round>.<k>`` and the section is
   COMPLETE only when each of them carries exactly one grade: a missing,
   duplicated or unknown identifier, an oversized tracker or a tracker that
   lists no original renders an ``- INCOMPLETE`` row (and, since round 3 of
   #4704, a blocking HIGH), and an incomplete or absent section (an older
   reviewer, one that graded nothing) cannot defer: it fails closed. The
   heading carries the digest of the inventory it graded
   (:func:`inventory_digest`: every tracker identity and its FULL body); a
   deferral is authorized only while the CURRENT trackers hash to the same
   digest, so ANY edit to a tracker after the review needs a fresh review,
   whatever the verdict (:func:`inventory_stale`, clean PASS included). A
   tracker without a manifest has nothing to grade: its follow-up cannot
   defer. Which trackers a PR addresses is decided ONCE, by the resolver in
   ``_own_pr_review_state_chain`` (its ``is_followup_by`` reads the result).
2. **The chain is bounded.** A follow-up of a follow-up (depth 2 or more) fixes
   in place at review rounds 1-2; from review round :data:`DEPTH_DEFER_ROUND`
   it defers like any follow-up (operator 2026-11-26, hstack#4959; applied in
   ``_own_pr_review_state_bound``). An unknown depth fails closed at every round.
3. **Nothing is lost.** The board rows for ageing trackers and deep chains live
   in check-platform (QTP Platform session), not here.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import NamedTuple

from _deferral_original_dismissal import has_acceptance_line
from _deferral_theme_close import unfenced_lines as unfenced_lines  # the one CommonMark fence reader, re-exported
from _own_pr_review_state_manifest import ManifestError, parse_manifest

#: The verdict section Agent Review renders on a follow-up (``agent-review.sh``).
ORIGINALS_HEADING = "### Deferred originals"
#: A follow-up at this depth or deeper fixes its MEDIUMs in place before :data:`DEPTH_DEFER_ROUND`.
MAX_FOLLOWUP_DEPTH = 2
#: The review round from which ``depth_limit`` no longer refuses (OPERATOR RULING
#: 2026-11-26, "Why not [...] medium deferral", DECIDED on hstack#4959 comment
#: 7185702906): hstack#4891's round, counted the same way.
DEPTH_DEFER_ROUND = 3

UNRESOLVED_ORIGINAL = "unresolved_original"
ORIGINALS_UNGRADED = "originals_ungraded"
DEPTH_UNKNOWN = "depth_unknown"
DEPTH_LIMIT = "depth_limit"
ORIGINALS_STALE = "originals_stale"
TRACKER_UNMANIFESTED = "tracker_unmanifested"
#: hstack#4915: the review round is unprovable, and the round decides this route.
ROUND_UNKNOWN = "round_unknown"

#: ``graded <G> of <M>``: G distinct inventory identifiers graded, M originals
#: the runner numbered; the trackers are ``<owner>/<repo>#<n>`` identities and
#: ``inventory`` the :func:`inventory_digest` of what was graded.
_HEADING_RE = re.compile(
    r"^### Deferred originals \(graded (\d+) of (\d+); trackers? ([^();\n]+); inventory ([0-9a-f]{64})\)\s*$"
)
#: ``DISMISSED``: NOT WORTH FIXING under an operator acceptance (``_deferral_original_dismissal``).
_GRADE_RE = re.compile(r"^- (RESOLVED|UNRESOLVED|DISMISSED) \[([^\]\s]+)\] ")
_INCOMPLETE_RE = re.compile(r"^- INCOMPLETE\b")
#: The key ``_fetch_pr_data`` writes the CURRENT trackers' inventory digest under.
INVENTORY_KEY = "deferralInventoryDigest"
#: The key the verified trackers that carry NO originals manifest are listed under.
UNMANIFESTED_KEY = "deferralUnmanifestedTrackers"
#: The key ``own_pr_review_state._fetch_pr_data`` writes a follow-up's chain depth
#: under: 1 for a follow-up of a parent, 2 when a parent is itself a follow-up,
#: ``None`` when no parent could be named. Absent reads as unknown (fails closed).
CHAIN_DEPTH_KEY = "deferralChainDepth"
_TRACKER_PARENT_RE = re.compile(r"\bfindings from #(\d+)", re.IGNORECASE)
_TITLE_PARENT_RE = re.compile(r"^Follow-up .+? from #(\d+)", re.IGNORECASE)

_EXPLANATIONS = {
    UNRESOLVED_ORIGINAL: (
        "safeguard 1 (hstack#4702): Agent Review graded at least one of the tracker's ORIGINAL "
        "findings UNRESOLVED; an original is never re-deferred, so fix it in this PR (it blocks "
        "like a HIGH)"
    ),
    ORIGINALS_UNGRADED: (
        "safeguard 1 (hstack#4702): the verdict carries no COMPLETE `### Deferred originals` "
        "section (every numbered tracker original graded exactly once), so nothing proves the "
        "tracker's originals are fixed (a tracker filed without the originals manifest has none "
        "to grade); this follow-up cannot defer and fixes its MEDIUMs in place (fails closed)"
    ),
    TRACKER_UNMANIFESTED: (
        "safeguard 1 (hstack#4702): a tracker this follow-up resolves carries no originals "
        "manifest (it was filed before the manifest existed, or by a path that does not write "
        "it), so its originals cannot be graded; this follow-up cannot defer and fixes its "
        "MEDIUMs in place"
    ),
    DEPTH_UNKNOWN: (
        "safeguard 2 (hstack#4702): the deferral chain depth of this follow-up could not be "
        "established (no parent PR named by its tracker or title); it cannot defer and fixes "
        "its MEDIUMs in place (fails closed)"
    ),
    DEPTH_LIMIT: (
        f"safeguard 2 (hstack#4702): this follow-up is at deferral depth >= {MAX_FOLLOWUP_DEPTH} "
        f"(a follow-up of a follow-up) and before review round {DEPTH_DEFER_ROUND}, so its MEDIUMs "
        f"are fixed in place (from review round {DEPTH_DEFER_ROUND} it defers them: operator "
        "2026-11-26, hstack#4959)"
    ),
    ORIGINALS_STALE: (
        "safeguard 1 (hstack#4702): the tracker inventory the review graded differs from the "
        "CURRENT trackers (a tracker replaced, added or removed, or an original appended or "
        "edited since; or a manifest tracker linked after a verdict that graded none), or the "
        "current inventory could not be read; the old grades authorize "
        "neither a deferral nor closing the tracker, so a fresh review is needed (fails closed)"
    ),
    ROUND_UNKNOWN: (
        f"the review round, which decides this route (review round {DEPTH_DEFER_ROUND} lifts the "
        "bound), cannot be proven: a trusted Agent Review comment does not read (named in "
        "review_round_unprovable), so this follow-up fixes its MEDIUMs in place (fails closed)"
    ),
}


class TrackerRef(NamedTuple):
    """ONE tracker or parent identity, ``(owner/repo, number)``, whatever route named it.

    The repository is lower-cased (GitHub names are case-insensitive), so two
    routes naming the same issue deduplicate, and the same number in two
    repositories never does.
    """

    repo: str
    number: int

    @classmethod
    def of(cls, repo: str, number: int) -> TrackerRef:
        return cls(repo.strip("/").lower(), number)

    def __str__(self) -> str:
        return f"{self.repo}#{self.number}"


class OriginalGrades(NamedTuple):
    """What the verdict's ``### Deferred originals`` section says, read fence-aware."""

    present: bool
    resolved: int
    unresolved: int
    inventory: str | None = None
    dismissed: int = 0

    @property
    def graded(self) -> int:
        return self.resolved + self.unresolved + self.dismissed


MISSING = OriginalGrades(present=False, resolved=0, unresolved=0)


def current_inventory(trackers: Iterable[tuple[str, str]]) -> tuple[str, list[str]]:
    """The digest of the trackers that carry a manifest, and the ones that carry none.

    The reviewer seals, numbers and hashes only manifest trackers, so both
    sides hash the same set. A malformed manifest is a :class:`ManifestError`
    naming its tracker.
    """
    manifested: list[tuple[str, str]] = []
    unmanifested: list[str] = []
    for tracker, body in trackers:
        try:
            found = parse_manifest(body)
        except ManifestError as exc:
            raise ManifestError(f"tracker {tracker}: originals manifest refused: {exc}") from exc
        if found is None:
            unmanifested.append(tracker)
        else:
            manifested.append((tracker, body))
    return inventory_digest(manifested), sorted(unmanifested)


def inventory_digest(trackers: Iterable[tuple[str, str]]) -> str:
    """sha256 of every ``(tracker identity, FULL tracker body)``, one deterministic encoding.

    The canonical JSON of the ``[identity, body]`` pairs sorted by identity, so
    any edit to a tracker (a continuation line, an original added or removed)
    changes it. ``agent-review.sh`` hashes the bodies it sealed the same way
    (``test_followup_r4_one_resolver_digest_items`` pins the agreement).
    """
    pairs = sorted([str(tracker), body] for tracker, body in trackers)
    encoded = json.dumps(pairs, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class _SectionScan:
    """Accumulates the ``### Deferred originals`` section, one unfenced line at a time."""

    def __init__(self) -> None:
        self.headings = 0
        self.declared = -1
        self.inventory = -1
        self.digest: str | None = None
        self.counts = {"RESOLVED": 0, "UNRESOLVED": 0, "DISMISSED": 0}
        self.ids: set[str] = set()
        self.flawed = False
        self.in_section = False

    def feed(self, line: str) -> None:
        heading = _HEADING_RE.match(line)
        if heading is not None:
            self.headings += 1
            self.declared, self.inventory = int(heading.group(1)), int(heading.group(2))
            self.digest = heading.group(4)
            self.in_section = True
            return
        if line.startswith("#"):
            self.in_section = False
        if not self.in_section:
            return
        if _INCOMPLETE_RE.match(line):
            self.flawed = True
        grade = _GRADE_RE.match(line)
        if grade is not None:
            self.counts[grade.group(1)] += 1
            self.flawed = self.flawed or grade.group(2) in self.ids
            self.ids.add(grade.group(2))

    def complete(self) -> bool:
        graded = sum(self.counts.values())
        return (
            self.headings == 1
            and not self.flawed
            and 0 < self.inventory == self.declared == len(self.ids) == graded
        )


def parse_original_grades(body: str, *, pr_body: str = "") -> OriginalGrades:
    """Read the section. ``present`` only for a COMPLETE one: one heading, every
    numbered original graded exactly once, no ``- INCOMPLETE`` row. The grade
    counts are kept even for an incomplete section, so an UNRESOLVED original
    still refuses first. A DISMISSED row counts as dismissed only while *pr_body*
    names one ``Dismissal acceptance:``; otherwise it counts as UNRESOLVED (fails closed)."""
    scan = _SectionScan()
    for line in unfenced_lines(body):
        scan.feed(line)
    dismissed = scan.counts["DISMISSED"] if has_acceptance_line(pr_body) else 0
    return OriginalGrades(
        present=scan.complete(), resolved=scan.counts["RESOLVED"], inventory=scan.digest, dismissed=dismissed,
        unresolved=scan.counts["UNRESOLVED"] + scan.counts["DISMISSED"] - dismissed,
    )


#: The digest of an inventory with no manifest tracker: only legacy trackers (or none).
EMPTY_INVENTORY = inventory_digest([])
#: The header line of every verdict of a reviewer that seals no follow-up tracker (hstack's own
#: ``scripts/agent-review.sh``). A THEME tracker always carries a manifest (built from its sections), and
#: ``review.grades_originals`` cannot say who grades it (lose-it sets it false and its reviewer
#: grades its theme trackers), so the reviewer says it: such a verdict graded no tracker, and every tracker of
#: the follow-up reads as unmanifested (hstack#4891), never as stale grades. No canonical copy writes it.
#: The one accepted text, matched whole: ``scripts/agent-review.sh`` exports it as AGENT_REVIEW_UNGRADED_DECLARATION.
UNGRADED_LINE = "**Deferred originals:** not graded (this reviewer seals no follow-up tracker; hstack#4891)"


def reviewer_grades_none(verdict: str) -> bool:
    """Whether *verdict* carries exactly :data:`UNGRADED_LINE` as a line of its header (before its first ``###``
    heading, outside fences) and no ``### Deferred originals`` section: a graded section always wins over it."""
    in_header, declared = True, False
    for line in unfenced_lines(verdict):
        if line.startswith(ORIGINALS_HEADING):
            return False
        in_header = in_header and not line.startswith("###")
        declared = declared or (in_header and line == UNGRADED_LINE)
    return declared


def inventory_stale(grades: OriginalGrades, inventory: str | None) -> bool:
    """Whether the verdict's grades are not about the CURRENT inventory (``None`` = unread).

    ONE rule for EVERY verdict of a follow-up, a clean PASS included (round 6
    of #4704): grades authorize closing a tracker only while it is the
    inventory they graded, and a verdict with no section graded nothing, so a
    current inventory holding a manifest tracker (one linked after the
    review) needs a fresh review. Only legacy trackers keep the clean path.
    """
    if grades.inventory is not None:
        return grades.inventory != inventory
    return inventory is not None and inventory != EMPTY_INVENTORY


def deferral_block(
    grades: OriginalGrades, depth: int | None, inventory: str | None, unmanifested: Sequence[str] = ()
) -> str | None:
    """``None`` when a follow-up MAY defer its new MEDIUMs, else the safeguard that refuses.

    *inventory* is the CURRENT trackers' :func:`inventory_digest` (``None`` =
    unread, fails closed); the grades authorize only the inventory they graded.
    *unmanifested* lists the trackers that carry no originals manifest.
    """
    if grades.unresolved > 0:
        return UNRESOLVED_ORIGINAL
    if unmanifested:
        return TRACKER_UNMANIFESTED
    if not grades.present or grades.graded == 0:
        return ORIGINALS_UNGRADED
    if inventory is None or grades.inventory != inventory:
        return ORIGINALS_STALE
    if depth is None:
        return DEPTH_UNKNOWN
    if depth >= MAX_FOLLOWUP_DEPTH:
        return DEPTH_LIMIT
    return None


def explain(reason: str) -> str:
    """The operator-facing sentence for a :func:`deferral_block` reason."""
    return _EXPLANATIONS[reason]


def parent_refs(own_repo: str | None, title: str, trackers: list[tuple[TrackerRef, str]]) -> list[TrackerRef]:
    """The parent PRs a follow-up names, each in the repository that names it.

    A tracker's ``from #<parent>`` is a PR of the TRACKER's repository; only
    with no tracker does the follow-up's own legacy title name a parent, in
    the PR's own repository. Deduplicated by ``(repo, number)``.
    """
    found = {TrackerRef.of(ref.repo, int(m.group(1))) for ref, t in trackers if (m := _TRACKER_PARENT_RE.search(t))}
    if not found and own_repo and (m := _TITLE_PARENT_RE.match(title)) is not None:
        found.add(TrackerRef.of(own_repo, int(m.group(1))))
    return sorted(found)


def followup_depth(pr_data: Mapping[str, object]) -> int | None:
    """The resolved chain depth under :data:`CHAIN_DEPTH_KEY`, or ``None`` (unknown)."""
    value = pr_data.get(CHAIN_DEPTH_KEY)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def followup_inventory(pr_data: Mapping[str, object]) -> str | None:
    """The CURRENT trackers' digest under :data:`INVENTORY_KEY`, or ``None`` (unread)."""
    value = pr_data.get(INVENTORY_KEY)
    return value if isinstance(value, str) else None


def followup_unmanifested(pr_data: Mapping[str, object]) -> tuple[str, ...]:
    """The verified trackers with no originals manifest, under :data:`UNMANIFESTED_KEY`."""
    value = pr_data.get(UNMANIFESTED_KEY)
    return tuple(str(item) for item in value) if isinstance(value, list) else ()


class FollowupContext(NamedTuple):
    """What the readers resolved for a follow-up (``_own_pr_review_state_chain.annotate_followup``).

    The chain depth (``None`` = unknown, fails closed), the CURRENT trackers'
    inventory digest (``None`` = unread, fails closed) and the verified
    trackers that carry no originals manifest; the PR body, whose ``Dismissal acceptance:`` line
    lets a DISMISSED grade count (``parse_original_grades``).
    """

    depth: int | None = None
    inventory: str | None = None
    unmanifested: tuple[str, ...] = ()
    pr_body: str = ""

    def block(self, grades: OriginalGrades) -> str | None:
        """:func:`deferral_block` for *grades* in this context."""
        return deferral_block(grades, self.depth, self.inventory, self.unmanifested)


def followup_context(pr_data: Mapping[str, object]) -> FollowupContext:
    """The :class:`FollowupContext` the readers wrote into *pr_data* (absent keys read as unknown)."""
    return FollowupContext(followup_depth(pr_data), followup_inventory(pr_data), followup_unmanifested(pr_data),
                           str(pr_data.get("body") or ""))


def chain_depth(parents: list[TrackerRef], parent_is_followup: Callable[[TrackerRef], bool]) -> int | None:
    """1 for a follow-up of a parent, 2 when any parent is itself a follow-up, ``None`` if unnamed."""
    if not parents:
        return None
    return MAX_FOLLOWUP_DEPTH if any(parent_is_followup(p) for p in parents) else 1
