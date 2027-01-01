"""One open deferral section per parent: carried originals and the supersede tick (medium-followups row 2).

A later verdict re-posts each unresolved MEDIUM of the previous round as ``Previous-round MEDIUM <n> (verdict on
<sha>) is unresolved on this head (...)``. Stored as a new original beside the one it re-posts, that copy made 272 of
1,872 open findings and 56 extra sections in one consumer on 2026-12-18. This module reads every carried line back to
its ORIGINAL (the earlier section's Source SHA, position, file, line and text), once, through any chain of rounds
(:func:`original_roots`), and decides which earlier sections of the parent a new section supersedes
(:func:`superseded_by`): an earlier OPEN section is superseded only when each of its originals is carried into the new
section, or graded resolved or withdrawn by the new verdict's ``### PREVIOUS ROUND`` rows (:func:`prior_grades`);
otherwise both stay open. The section TEXT stays the verdict's lines verbatim: the merge gate requires every MEDIUM
record of the verdict in the parent's section (hstack#1428), so the carry is resolved on read, never by rewriting.

The superseded section is ticked by a comment whose first line names the superseding comment,
``**Sections superseded by:** #<tracker> comment <j>``, then one ``- Parent #<p> at <sha> comment <i>`` line per
superseded section and, under each, its GitHub comment id and where every original went. It counts only from a writer
(``_deferral_theme_close.trusted_comment_bodies`` blanks any other author's); it covers a section only when posted
after it, and on the same tracker only when comment ``<j>`` is a later counted section of the same parent
(``superseded_cover``, which lives in ``_deferral_theme_fold_lines`` because every review overlay already stages
that module for the theme reader; this one is the writer's). Stdlib only, like its siblings.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Callable, Optional, Sequence, Tuple  # noqa: UP035 -- aliases evaluated at import, on Python 3.8

from _deferral_theme_fold_lines import SUPERSEDE_RE as SUPERSEDE_RE  # the reader half (staged for the review)
from _deferral_theme_fold_lines import id_line
from _deferral_theme_fold_lines import superseded_cover as superseded_cover
from _deferral_theme_sections import Section, ThemeSectionError

#: A carried record's statement (the citation already split off; a renderer may quote it in backticks).
CARRY_RE = re.compile(r"^`*\s*Previous-round MEDIUM (\d+) \(verdict on ([0-9a-f]{7,40})[);]")
_CARRY_ANYWHERE_RE = re.compile(r"Previous-round MEDIUM \d+ \(verdict on [0-9a-f]{7,40}")
_PRIOR_HEAD_RE = re.compile(r"(?m)^### PREVIOUS ROUND \(\d+\)[ \t]*$")
#: A review renderer writes the previous verdict's SHA in backticks or plain; an unclosed quote or a longer token is
#: no SHA.
_PRIOR_SHA_RE = re.compile(r"against the verdict on (`?)(?P<sha>[0-9a-f]{7,40})\1(?![\w`])")
_PRIOR_ROW_RE = re.compile(r"(?m)^- item (\d+) \(MEDIUM\): (resolved|withdrawn);")

#: The heading under which a writer posts the description-only MEDIUMs already fixed (``_theme_description_fixed``):
#: they left their place in the verdict's order, so a verdict's item number names no position of such a section.
_MOVED_OUT_RE = re.compile(r"(?m)^### Fixed in the description[ \t\r]*$")

#: (Position in posting order of the section that first recorded it, its 1-based position there): two sections of one
#: verdict share its SHA, never a position.
Key = Tuple[int, int]  # noqa: UP006
#: One section's originals as ``(file, line, text)``, in record order (``section_originals``, re-shaped).
OriginalsOf = Callable[[Section], Sequence[Tuple[str, Optional[int], str]]]  # noqa: UP006, UP045


@dataclass(frozen=True)
class Placed:
    """A counted section and the tracker holding it; ``open`` when no trusted tick covers it."""

    tracker: int
    section: Section
    open: bool


def carry_ref(text: str) -> tuple[int, str] | None:
    """``(item, verdict sha)`` of a carried record's statement, ``None`` for a finding of its own round."""
    found = CARRY_RE.match(text.strip())
    return (int(found.group(1)), found.group(2).lower()) if found else None


def _same_sha(a: str, b: str) -> bool:
    return bool(a) and bool(b) and (a.startswith(b) or b.startswith(a))


def _earlier_with(placed: Sequence[Placed], before: int, sha: str) -> int | None:
    """The position of the section before position *before* (in *placed*) whose Source SHA is *sha*; ``None`` too when
    two sections share that verdict, or it holds records moved out of the verdict's order: an item number could then
    name the wrong original."""
    hits = [at for at, p in enumerate(placed[:before]) if _same_sha(p.section.source_sha, sha)]
    return hits[0] if len(hits) == 1 and _MOVED_OUT_RE.search(placed[hits[0]].section.body) is None else None


def original_roots(placed: Sequence[Placed], originals_of: OriginalsOf) -> dict[Key, Key]:
    """Every record of one parent's sections (*placed*, posting order) mapped to the original it carries, through
    any chain: a carried line whose verdict has a section of the parent maps to that section's record's root; any
    other record (its own round's finding, or a carry of a verdict :func:`_earlier_with` finds no section for) is its
    own root."""
    roots: dict[Key, Key] = {}
    for at, item in enumerate(placed):
        for n, (_file, _line, text) in enumerate(originals_of(item.section), start=1):
            ref = carry_ref(text)
            source = _earlier_with(placed, at, ref[1]) if ref else None
            key = (source, ref[0]) if source is not None and ref is not None else None
            roots[(at, n)] = roots[key] if key is not None and key in roots else (at, n)
    return roots


def prior_grades(verdict: str) -> tuple[str, frozenset[int]] | None:
    """``(previous verdict sha, items graded resolved or withdrawn)`` from the verdict's ``### PREVIOUS ROUND``
    MEDIUM rows; ``None`` when it graded no previous round. A HIGH is never graded away here."""
    head = _PRIOR_HEAD_RE.search(verdict or "")
    if head is None:
        return None
    block = verdict[head.end():]
    end = re.search(r"(?m)^#{1,3} ", block)
    block = block[: end.start()] if end else block
    sha = _PRIOR_SHA_RE.search(block)
    if sha is None:
        return None
    return sha["sha"].lower(), frozenset(int(m.group(1)) for m in _PRIOR_ROW_RE.finditer(block))


def _graded_roots(placed: Sequence[Placed], roots: Mapping[Key, Key], grades: tuple[str, frozenset[int]] | None,
                  before: int) -> set[Key]:
    """The roots the new verdict graded resolved or withdrawn: its previous verdict's section, item by item."""
    if grades is None:
        return set()
    source = _earlier_with(placed, before, grades[0])
    if source is None:
        return set()
    return {roots[(source, n)] for n in grades[1] if (source, n) in roots}


@dataclass(frozen=True)
class Supersede:
    """An earlier open section the new one supersedes, and where each of its originals went."""

    earlier: Placed
    fates: tuple[str, ...]


def superseded_by(placed: Sequence[Placed], new_at: int, originals_of: OriginalsOf,
                  grades: tuple[str, frozenset[int]] | None) -> list[Supersede]:
    """The OPEN sections before ``placed[new_at]`` it supersedes: each original carried into it or graded resolved
    or withdrawn by its verdict. Any original neither carried nor graded keeps that section open."""
    roots = original_roots(placed, originals_of)
    new = placed[new_at].section
    carried = {roots[(new_at, k)]: k for k in range(1, len(originals_of(new)) + 1)}
    graded = _graded_roots(placed, roots, grades, new_at)
    out: list[Supersede] = []
    for at, earlier in enumerate(placed[:new_at]):
        if not earlier.open or earlier.section.parent != new.parent or _same_sha(
                earlier.section.source_sha, new.source_sha):  # two sections of one verdict hold different records
            continue
        own = [roots[(at, n)] for n in range(1, len(originals_of(earlier.section)) + 1)]
        if own and all(root in carried or root in graded for root in own):
            out.append(Supersede(earlier, tuple(
                f"carried as record {carried[root]}" if root in carried else "graded resolved or withdrawn"
                for root in own)))
    return out


def render_supersede(*, tracker: int, comment: int, new_sha: str, superseded: Sequence[Supersede],
                     comment_id: int | None = None) -> str:
    """The tick for *superseded* (all on one tracker), naming the superseding comment ``#tracker comment <j>`` and,
    when the read named them, its GitHub *comment_id* and each superseded section's."""
    if not superseded or tracker <= 0 or comment < 0:
        raise ThemeSectionError(f"a supersede tick needs sections and a superseding comment: #{tracker} {comment}")
    lines = [f"**Sections superseded by:** #{tracker} comment {comment}", ""]
    lines += [f"- superseding section comment id: {comment_id}"] if comment_id is not None else []
    for item in superseded:
        s = item.earlier.section
        lines.append(f"- Parent #{s.parent} at {s.source_sha} comment {s.index}{id_line(s)}")
        lines += [f"  - original {n}: {fate} of the section at {new_sha[:12]}"
                  for n, fate in enumerate(item.fates, start=1)]
    return "\n".join(lines) + "\n"


def may_supersede(verdict: str) -> bool:
    """Whether a verdict can supersede anything: it carries a previous-round MEDIUM or grades one resolved or
    withdrawn. Without either, no earlier original is accounted for, so the writer reads nothing more (hstack#6659)."""
    grades = prior_grades(verdict)
    return bool(_CARRY_ANYWHERE_RE.search(verdict or "")) or (grades is not None and bool(grades[1]))
