"""The FOLD ledger of theme deferral trackers: one line per section moved between theme trackers (hstack#5594).

OPERATOR RULING 2026-12-01 (DECIDED on hadrien-de-march/lose-it#18222, comment 7301654304, "As applied"):
a new tracker opens only when no open one has room (the 16 KB cap since 2026-12-13), and the sections a tracker
still holds get follow-ups until each closes. A stale
tracker (sealed by a follow-up that fixed one section and posted no done tick) cannot simply be closed: a plain
``Closes #N`` would drop its open sections. It is FOLDED instead: ``deferral_theme_fold.py`` reposts each open section
verbatim on an open tracker of the theme with room, then a docs-ledger PR carries one line per moved section,

    ``#<src> folded into theme tracker #<dst>, section for #<parent> at SHA <sha>``

and ``Closes #<src>``. The close check (``_deferral_theme_close.follow_up_refusal``, through
:func:`fold_problems`) passes that PR only when every open section of the source has a line and each line names a
counted section of the destination with the same parent, Source SHA and findings; a missing or altered line is
refused, naming it. The originals grader scopes the source by the same lines, each verified against its
destination (``_theme_inventory_scope.verified_folded``), so a moved section is never graded on the ledger PR, and a
section with no valid line, or one its destination does not hold, stays in scope.

A legacy PER-PARENT tracker (``Deferred MEDIUM findings from #<parent>``, the ``per_parent`` mode's issue) folds
the same way once the base runs theme mode (hstack#5474): its whole body is ONE section of its parent at its
``**Source SHA:**`` (:func:`per_parent_source`), and the ledger line keeps the same shape. It needs no seal: it has
none, and nothing appends to it. A ledger PR closing one passes the close check only when that tracker's fold line
names its parent and exact SHA and the destination counts a section with its findings verbatim
(:func:`per_parent_problems`).

Stdlib only, like its siblings: the CI check loads it from ``scripts/``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache  # not functools.cache, which is 3.9+ (hstack#5520)
from typing import Callable, Sequence  # noqa: UP035 -- CountedFor is evaluated at import, on Python 3.8 (hstack#5520)

from _deferral_theme_sections import ORIGINALS_OPENER_PREFIX as _OPENER_PREFIX
from _deferral_theme_sections import Section, ThemeSectionError, counted_sections
from _deferral_tracker_grammar import PER_PARENT_TITLE_RE as PER_PARENT_TITLE_RE  # the one classifier (hstack#5769)
from _deferral_tracker_grammar import per_parent_number as per_parent_number
from _deferral_tracker_grammar import per_parent_records

#: One moved section. The SHA is the section's full Source SHA (7 to 40 lowercase hex digits accepted); closing
#: underscores of Markdown emphasis may follow it, any other word character makes it malformed.
FOLD_LINE_RE = re.compile(
    r"#(\d+) folded into theme tracker #(\d+), section for #(\d+) at SHA ([0-9a-f]{7,40})(?=_*(?:\W|$))")
#: The opening of a ledger ENTRY: a line (or list or task item, bold or in backticks) that starts as a fold line does.
#: Prose that mentions a fold mid-sentence is no entry, complete or not; a line that starts so and is no
#: :data:`FOLD_LINE_RE` line is malformed, whatever part of it was cut.
_FOLD_ENTRY_RE = re.compile(
    r"(?m)^[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+(?:\[[ xX]\][ \t]+)?)?[`*_]*(#\d+ folded into theme\b.*)$")
#: ``tracker number -> its counted sections``; refuses (``ThemeSectionError``) a destination that cannot take them.
CountedFor = Callable[[int], Sequence[Section]]


@dataclass(frozen=True)
class FoldLine:
    """Parent ``parent``'s section at ``source_sha``, moved from tracker ``source`` to tracker ``destination``."""

    source: int
    destination: int
    parent: int
    source_sha: str

    def render(self) -> str:
        """The ledger line, exactly as :data:`FOLD_LINE_RE` reads it."""
        return (f"#{self.source} folded into theme tracker #{self.destination}, section for #{self.parent} "
                f"at SHA {self.source_sha}")


def fold_lines(prose: str) -> tuple[FoldLine, ...]:
    """Every ledger entry of *prose* that is a complete fold line (the caller passes ``body_prose``: a fenced or
    quoted example moves nothing, and neither does a mention inside a sentence)."""
    return tuple(FoldLine(int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4).lower())
                 for m in map(FOLD_LINE_RE.match, _FOLD_ENTRY_RE.findall(prose)) if m is not None)


def malformed_lines(prose: str) -> list[str]:
    """A refusal per ledger entry of *prose* that is no fold line (its SHA cut, upper case or over 40 digits, its
    parent or destination unreadable). Left out of :func:`fold_lines` in silence, the one entry of a per-parent ledger
    would turn every ledger check off and close its tracker as if fixed."""
    return [f"the fold ledger entry `{entry.strip(' `*_')}` is malformed; it must read `#<src> folded into theme "
            "tracker #<dst>, section for #<parent> at SHA <7 to 40 lowercase hex digits>`: copy the line "
            "deferral_theme_fold.py printed"
            for entry in _FOLD_ENTRY_RE.findall(prose) if FOLD_LINE_RE.match(entry) is None]


def findings_of(section_text: str) -> str:
    """A section's findings: what follows its ``owner:`` / ``**Source SHA:**`` block (``render_section``'s shape)."""
    return section_text.split("\n\n", 2)[-1].strip()


def _names(line: FoldLine, section: Section) -> bool:
    # The exact stored SHA: a shared prefix of two rounds of one parent must never cover both (round 1 MEDIUM).
    return line.parent == section.parent and section.source_sha == line.source_sha


def _same_section(a: Section, b: Section) -> bool:
    return a.parent == b.parent and a.source_sha == b.source_sha and findings_of(a.body) == findings_of(b.body)


def _line_problem(line: FoldLine, open_sections: Sequence[Section], counted_for: CountedFor) -> str | None:
    """Why one fold line of a source does not verify: it names no open section there, or its destination does not
    count EVERY section it names (same parent, Source SHA and findings: a section is moved verbatim, never edited).
    Two source comments may share a parent and SHA with different findings: one of them held never covers both."""
    named = [s for s in open_sections if _names(line, s)]
    if not named:
        return (f"the fold line `{line.render()}` names no open section of theme tracker #{line.source} (no open "
                f"section of #{line.parent} at that SHA; an altered SHA or parent moves nothing)")
    try:
        held = counted_for(line.destination)
    except ThemeSectionError as error:
        return f"the fold line `{line.render()}`: its destination cannot be read: {error}"
    lost = [s.index for s in named if not any(_same_section(s, d) for d in held)]
    if lost:
        return (f"the fold line `{line.render()}`: theme tracker #{line.destination} counts no section of "
                f"#{line.parent} at that SHA with the findings of source comment(s) "
                f"{', '.join(map(str, lost))}; run deferral_theme_fold.py first")
    return None


def fold_problems(
    source: int, open_sections: Sequence[Section], lines: Sequence[FoldLine], counted_for: CountedFor,
    *, closing: frozenset[int],
) -> list[str]:
    """Why the fold lines naming *source* do not discharge its open sections; ``[]`` when they all verify.

    Every open section of the source needs its own line, each line must verify (:func:`_line_problem`), and a
    destination this PR also closes would drop what it received."""
    mine = [line for line in lines if line.source == source]
    problems = [problem for line in mine if (problem := _line_problem(line, open_sections, counted_for))]
    problems += [f"the fold line `{line.render()}` moves a section into #{line.destination}, which this PR also "
                 "closes" for line in mine if line.destination in closing or line.destination == source]
    problems += [f"theme tracker #{source}: open section of #{s.parent} at SHA {s.source_sha} (comment {s.index}) "
                 "has no fold line; add "
                 f"`{FoldLine(source, (mine[0].destination if mine else 0), s.parent, s.source_sha).render()}`"
                 for s in open_sections if not any(_names(line, s) for line in mine)]
    return problems


def folded_sections(prose: str, tracker: int) -> frozenset[tuple[int, str]]:
    """``(parent, sha)`` of every fold line of *prose* whose source is *tracker*: what the lines CLAIM, unverified. The
    grader's scope drops only what ``_theme_inventory_scope.verified_folded`` finds on the destination."""
    return frozenset((line.parent, line.source_sha) for line in fold_lines(prose) if line.source == tracker)


def counted_reader(comments_for: Callable[[int], Sequence[str]]) -> CountedFor:
    """A :data:`CountedFor` over trusted comment bodies (the close check's own reader), read ONCE per destination
    for the whole check, so every line verifies against one snapshot. A SEALED destination is refused: it takes no
    section, and a theme tracker closes only once sealed (``_deferral_theme_close``), so a destination closed since
    the fold reads as sealed here."""

    @lru_cache(maxsize=None)  # noqa: UP033 -- functools.cache is 3.9+
    def read(tracker: int) -> Sequence[Section]:
        sections, sealed_by = counted_sections(comments_for(tracker))
        if sealed_by is not None:
            raise ThemeSectionError(f"theme tracker #{tracker} is sealed by #{sealed_by}, so it takes no section; "
                                    "fold into an open tracker of the theme instead")
        return tuple(sections)

    return read


@dataclass(frozen=True)
class PerParentSource:
    """A legacy per-parent tracker ``Deferred MEDIUM findings from #<parent>`` read as a fold source (hstack#5474):
    its ONE round, at its current ``**Source SHA:**``, and its findings verbatim."""

    number: int
    parent: int
    source_sha: str
    owner: str | None
    findings: str


def _refuse_manifest(text: str, number: int) -> None:
    """A per-parent tracker carrying an originals manifest (``review.grades_originals: true``) is refused: the
    Agent Review grader would still grade its originals on the ledger PR that closes it, as UNRESOLVED (a HIGH),
    because that grader does not read fold lines for a per-parent tracker. hstack writes none (its base sets
    ``grades_originals: false``); folding such a tracker needs that grader to learn the fold first."""
    if any(line.startswith(_OPENER_PREFIX) for line in text.split("\n")):
        raise ThemeSectionError(f"per-parent tracker #{number} carries an originals manifest; the ledger PR would "
                                "be graded on its originals, so it is not folded (fix it with a follow-up instead)")


def per_parent_source(number: int, title: str, body: str) -> PerParentSource:
    """Tracker *number* read as a fold source; refused (``ThemeSectionError`` naming it) unless its title is a
    per-parent one (:func:`per_parent_number`, the classifier a consumer's review verifier imports too) and its body
    carries one ``**Source SHA:**`` line, at most one ``owner:`` line before it, and a record. A per-parent tracker
    has no seal and no sections: the whole tracker is one section, whose findings are EVERY line of the body but
    that header, verbatim (``per_parent_records``): a record line above the header moves too (hstack#5769)."""
    parent = per_parent_number(title)
    if parent is None:
        raise ThemeSectionError(f"#{number} is titled {title!r}, not a per-parent tracker")
    text = body.replace("\r\n", "\n")
    try:
        owner, sha, findings = per_parent_records(text)
    except ValueError as error:
        raise ThemeSectionError(f"per-parent tracker #{number} {error}") from error
    _refuse_manifest(text, number)
    return PerParentSource(number, parent, sha, owner, findings)


def _per_parent_line_problem(src: PerParentSource, line: FoldLine, counted_for: CountedFor) -> str | None:
    """Why one fold line of a per-parent source does not verify (its parent, its exact SHA, then the findings)."""
    if (line.parent, line.source_sha) != (src.parent, src.source_sha):
        return (f"the fold line `{line.render()}` does not name per-parent tracker #{src.number}'s section (#"
                f"{src.parent} at SHA {src.source_sha}); an altered SHA or parent moves nothing")
    try:
        held = counted_for(line.destination)
    except ThemeSectionError as error:
        return f"the fold line `{line.render()}`: its destination cannot be read: {error}"
    if not any(d.parent == src.parent and d.source_sha == src.source_sha and findings_of(d.body) == src.findings
               for d in held):
        return (f"the fold line `{line.render()}`: theme tracker #{line.destination} counts no section of #"
                f"{src.parent} at that SHA with per-parent tracker #{src.number}'s findings verbatim; run "
                "deferral_theme_fold.py first")
    return None


def _per_parent_problems(number: int, title: str, body: str, lines: Sequence[FoldLine], counted_for: CountedFor,
                         closing: frozenset[int]) -> list[str]:
    """Why per-parent tracker *number*, which a docs-ledger PR closes, is not folded by its lines."""
    try:
        src = per_parent_source(number, title, body)
    except ThemeSectionError as error:
        return [f"{error}; it cannot be closed as folded"]
    mine = [line for line in lines if line.source == number]
    if not mine:
        return [f"this ledger PR closes per-parent tracker #{number} but carries no fold line for it; run "
                f"deferral_theme_fold.py --source {number} and add the line it prints"]
    problems = [p for line in mine if (p := _per_parent_line_problem(src, line, counted_for))]
    return problems + [f"the fold line `{line.render()}` moves a section into #{line.destination}, which this PR "
                       "also closes" for line in mine if line.destination in closing]


def ledger_problems(
    prose: str, closing: frozenset[int], per_parent: Mapping[int, tuple[str, str]], counted_for: CountedFor,
) -> list[str]:
    """The fold-ledger checks the fold lines of a PR body's *prose* need beyond each THEME source's own
    (``fold_problems``): no ledger entry is malformed (:func:`malformed_lines`), every line's source is a tracker this
    PR closes (*closing* theme trackers or *per_parent* ones, number -> ``(title, body)``), and, once the PR carries
    any fold line, every per-parent tracker it closes is folded: one line naming its parent and exact Source SHA, whose
    destination counts that section with the same findings. No seal is asked of a per-parent source: it has none, and
    no writer appends to it (hstack#5474). A PR with no fold line closes per-parent trackers as before (a real fix).
    One ledger PR may close many sources."""
    closed, lines = closing | frozenset(per_parent), fold_lines(prose)
    problems = malformed_lines(prose) + unclosed(lines, closed)
    if lines:
        for number, (title, body) in sorted(per_parent.items()):
            problems += _per_parent_problems(number, title, body, lines, counted_for, closed)
    return problems


def unclosed(lines: Sequence[FoldLine], closing: frozenset[int]) -> list[str]:
    """A fold line whose source this PR does not close is refused: only a closed source may drop its sections from
    the originals grader's scope (``verified_folded``), so a partial can never hide an original with one."""
    return [f"the fold line `{line.render()}` names source #{line.source}, which this PR does not close (a fold "
            f"ledger PR carries `Closes #{line.source}`)" for line in lines if line.source not in closing]


# The supersede tick's READER (medium-followups row 2; the rule and the writer are ``_deferral_theme_carry``). It lives
# here because ``_deferral_theme_close`` reads it and every review overlay already stages this module with it.
#: The first line of a supersede tick: the superseding section, by tracker and comment position.
SUPERSEDE_RE = re.compile(r"^\*\*Sections superseded by:\*\* #(\d+) comment (\d+)[ \t]*$")
_SUPERSEDED_ITEM_RE = re.compile(r"(?m)^- Parent #(\d+) at ([0-9a-f]{7,40}) comment (\d+)[ \t]*$")


def _same_sha(a: str, b: str) -> bool:
    return bool(a) and bool(b) and (a.startswith(b) or b.startswith(a))


def superseded_cover(comment_bodies: Sequence[str], counted: Sequence[Section], tracker: int | None = None
                     ) -> frozenset[tuple[int, int]]:
    """``(parent, index)`` of each counted section a LATER supersede tick names by parent, Source SHA and position.
    A tick naming a comment of THIS tracker (*tracker*) covers only when that comment is a later counted section of
    the same parent; one naming another tracker's comment is trusted as its writer-checked author posted it."""
    by_index = {s.index: s for s in counted}
    covered: set[tuple[int, int]] = set()
    for at, text in enumerate(comment_bodies):
        head = SUPERSEDE_RE.match((text or "").lstrip("\n").split("\n", 1)[0].strip())
        if head is None:
            continue
        same, new = int(head.group(1)) == tracker, by_index.get(int(head.group(2)))
        for parent, sha, index in _SUPERSEDED_ITEM_RE.findall(text):
            old = by_index.get(int(index))
            if old is None or old.parent != int(parent) or not _same_sha(old.source_sha, sha) or old.index >= at:
                continue
            if same and (new is None or new.parent != old.parent or new.index <= old.index):
                continue
            covered.add((old.parent, old.index))
    return frozenset(covered)
