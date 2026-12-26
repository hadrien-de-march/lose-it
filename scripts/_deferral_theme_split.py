"""The SPLIT of an over-cap theme deferral tracker: the moved-section and split shapes, and the seal-by-split proof.

OPERATOR RULING 2026-12-13 06:15 Paris (DECIDED on QuantTradingPoule#18222, c7666578944: grade first, then split, so
the count shows the truth), on top of the 16 KB cap (c7666382663, ``_deferral_theme_cap``): a theme
tracker filed before the cap with more than 16,000 bytes of OPEN sections is broken down. Its open sections move, in
order and verbatim, onto new trackers of the same theme, each holding at most ``BODY_BYTE_LIMIT`` bytes of open
sections (a section over the limit alone gets a tracker of its own), and the old tracker closes once emptied.
``deferral_theme_split.py`` is the command; this module is the ONE place its shapes are written and read.

* **Moved section.** A moved section is the source section byte for byte plus ONE provenance line,
  ``Moved from #<old> (section of parent #<pr>)``, written in its ``owner:`` block just before its
  ``**Source SHA:**`` line. Its heading, owner, Source SHA and findings (everything after the Source SHA line) are
  untouched, so every reader (the merge gate, the follow-up readers and the originals manifest, the watchdog's
  recovery and ticks) reads it exactly like a section the append path wrote. A section moved again keeps only its
  latest provenance line.
* **Split comment.** The old tracker then gets ONE comment whose first line is ``Split into #a, #b`` (the new
  trackers, in order), and is closed. Only a re-run after the operator reopened it posts another; the LAST one counts.
  Anyone can comment, so every reader first refuses a split comment, before or after a seal, whose author may not
  write to the repository (:func:`split_by_writers`), as sections and seals are.
* **Seal-by-split** (the closing rule): a CLOSED theme tracker is discharged by its split when its last
  ``Split into`` comment names trackers of the same title and EVERY open section of it (counted, no trusted done tick
  covering it, ``_deferral_theme_close.SectionState.open_sections``) is counted on one of them as its moved text
  (:func:`render_moved`), byte for byte. :func:`split_problems` names each gap; an empty list is the proof. The
  evidence is the moved sections themselves, read through each caller's writer check, never the comment's word.
  Sealed and ticked sections are not open, so they stay where they are and need no copy.

Stdlib only, like its siblings.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Callable  # noqa: UP035 -- TrackerView is evaluated at import, on the review runner's Python 3.8

from _deferral_theme_close import section_state
from _deferral_theme_fold_lines import findings_of
from _deferral_theme_sections import (
    SECTION_HEADING_RE,
    Section,
    ThemeSectionError,
    check_writer,
    counted_sections,
)

#: The citation every reader of the split names.
SPLIT_RULING = ("OPERATOR RULING 2026-12-13 (DECIDED on QuantTradingPoule#18222, c7666578944: grade first, then "
                "split, on top of the 16 KB cap c7666382663)")
MOVED_RE = re.compile(r"^Moved from #(\d+) \(section of parent #(\d+)\)[ \t]*$")
SPLIT_RE = re.compile(r"^Split into (#\d+(?:, #\d+)*)[ \t]*$")
_SHA_LINE_RE = re.compile(r"(?i)^\s*\*\*Source SHA:\*\*")

#: ``tracker number`` -> ``(its title, its comment bodies in posting order)``, read by the caller's writer check.
TrackerView = Callable[[int], "tuple[str, Sequence[str]]"]
#: ``(group number, the indexes it holds, the next index)`` -> whether the tracker of that group also takes the next.
Fits = Callable[[int, "Sequence[int]", int], bool]


def moved_line(old: int, parent: int) -> str:
    """The provenance line of parent #*parent*'s section moved off tracker #*old*."""
    return f"Moved from #{old} (section of parent #{parent})"


def split_marker(old: int) -> str:
    """The line in a split's new tracker body naming the split it belongs to: it lets a re-run find, and reuse, a
    target a crashed run filed before posting its first section."""
    return f"Split target of #{old}"


def render_moved(section: Section, old: int) -> str:
    """*section* of tracker #*old* as its moved comment: the same text plus :func:`moved_line` before its Source SHA
    line (an earlier provenance line replaced). Refused unless heading, owner block and findings come out verbatim."""
    text = section.body.replace("\r\n", "\n")
    parts = text.split("\n\n", 2)
    if len(parts) != 3 or SECTION_HEADING_RE.match(parts[0].strip()) is None:
        raise ThemeSectionError(f"the section of #{section.parent} (comment {section.index}) is not "
                                "`## Parent #<pr>`, a blank line, its owner block, a blank line and its findings")
    lines = [line for line in parts[1].split("\n") if MOVED_RE.match(line.strip()) is None]
    at = next((i for i, line in enumerate(lines) if _SHA_LINE_RE.match(line)), None)
    if at is None:
        raise ThemeSectionError(f"the section of #{section.parent} (comment {section.index}) carries no "
                                "**Source SHA:** line in its owner block")
    lines.insert(at, moved_line(old, section.parent))
    moved = f"{parts[0]}\n\n" + "\n".join(lines) + f"\n\n{parts[2]}"
    if findings_of(moved) != findings_of(text) or counted_sections([moved])[0][0].source_sha != section.source_sha:
        raise ThemeSectionError(f"the section of #{section.parent} at {section.source_sha[:12]} does not move verbatim")
    return moved


def moved_from(text: str) -> tuple[int, int] | None:
    """``(old tracker, parent)`` of a moved section's provenance line; ``None`` for a section never moved."""
    parts = text.replace("\r\n", "\n").split("\n\n", 2)
    found = [MOVED_RE.match(line.strip()) for line in (parts[1].split("\n") if len(parts) > 1 else [])]
    hits = [m for m in found if m is not None]
    return (int(hits[-1].group(1)), int(hits[-1].group(2))) if hits else None


def render_split(targets: Sequence[int]) -> str:
    """The ONE split comment of the old tracker, naming the new trackers in order."""
    if not targets or any(t <= 0 for t in targets) or len(set(targets)) != len(targets):
        raise ThemeSectionError(f"a split names distinct positive trackers, got {list(targets)}")
    named = ", ".join(f"#{t}" for t in targets)
    return (f"Split into {named}\n\n"
            "This tracker held more than 16,000 bytes of open sections. Each open section moved, verbatim and in "
            "order, onto the trackers above, with a `Moved from` line naming this tracker; follow-ups name those "
            "trackers. Sealed and ticked sections stay here. This tracker is closed by the split "
            f"(seal-by-split, {SPLIT_RULING}) and is never reopened.\n")


def split_targets(bodies: Sequence[str]) -> tuple[int, ...] | None:
    """The trackers the LAST ``Split into`` comment of *bodies* names; ``None`` when there is none."""
    for text in reversed(bodies):
        found = SPLIT_RE.match(text.lstrip("\n").split("\n", 1)[0].strip())
        if found is not None:
            return tuple(int(n) for n in re.findall(r"#(\d+)", found.group(1)))
    return None


def split_by_writers(comments: Sequence[Mapping[str, object]], permission_for: Callable[[str], str]) -> bool:
    """Whether ``gh issue view --json comments`` rows hold a split comment, once EVERY one is by an author
    *permission_for* reads as a writer: the last one decides, so a reader's own would replace the tool's. A refusal
    names the comment and its author (``check_writer``); rows with no split comment ask no permission."""
    found = False
    for position, row in enumerate(comments):
        if split_targets([str(row.get("body") or "")]) is not None:
            check_writer(position, row, permission_for, what="a `Split into` comment")
            found = True
    return found


def chunks(sizes: Sequence[int], *, held: int = 0, limit: int, fits: Fits | None = None) -> list[list[int]]:
    """Greedy, in order: the indexes of *sizes* per tracker, the first continuing one that already holds *held* open
    bytes (``held`` < 0: start on a new tracker). A tracker takes a section when *fits* (if given) accepts it beside the
    group and the bytes stay within *limit*, or it holds no open byte (a section over the limit alone is its own
    tracker). No open byte does not mean empty: the ticked sections of a continuing tracker can still weigh in the
    review, so *fits* is asked there too, as the live run asks it. With ``held`` >= 0 the first group is the continuing
    tracker's, empty when the first section does not fit there."""
    groups: list[list[int]] = [] if held < 0 else [[]]
    used = max(held, 0)
    for index, size in enumerate(sizes):
        if (groups and (used == 0 or used + size <= limit)
                and (fits is None or fits(len(groups) - 1, groups[-1], index))):
            groups[-1].append(index)
            used += size
        else:
            groups.append([index])
            used = size
    return groups


def split_problems(old: int, title: str, old_bodies: Sequence[str], view: TrackerView) -> list[str]:
    """Why closed tracker #*old* is NOT discharged by a split (the seal-by-split rule above); ``[]`` is the proof."""
    targets = split_targets(old_bodies)
    if targets is None:
        return [f"#{old} carries no `Split into` comment"]
    if old in targets:
        return [f"#{old}'s `Split into` comment names #{old} itself"]
    counted: list[Section] = []
    problems: list[str] = []
    for target in targets:
        target_title, bodies = view(target)
        if target_title != title:
            problems.append(f"#{old} is split into #{target}, titled {target_title!r}, not {title!r}")
        counted += counted_sections(bodies)[0]
    held = {(s.parent, s.source_sha, s.body.replace("\r\n", "\n").strip()) for s in counted}
    named = ", ".join(f"#{t}" for t in targets)
    for section in section_state(old_bodies, tracker=old).open_sections:
        moved = render_moved(section, old).strip()
        if (section.parent, section.source_sha, moved) not in held:
            problems.append(f"the open section of #{section.parent} at {section.source_sha[:12]} (comment "
                            f"{section.index}) of #{old} is not counted verbatim, with its `Moved from` line, on "
                            f"{named}")
    return problems
