"""Close a THEME deferral tracker: seal, ticks, and the one-shot close (theme-medium-trackers PR 3, hstack#5572).

QTP DECIDED #18222 c7273961784 + c7273970531. A theme tracker holds one section per parent PR
(``_deferral_theme_sections``). OPERATOR RULING 2026-12-01, DECIDED on hadrien-de-march/lose-it#18222
(comment 7301654304): *"when a tracker issue is merged it closes, if there is no new deferral tracker around it it
does not open"*. So the tracker closes ONCE, when the follow-up naming it with ``Fixes #N`` merges, and is never
reopened (``docs/plans/theme-medium-trackers.md``); this module is the ONE place its closing shapes are read.

* **Seal.** The pickup of the follow-up that CLOSES a theme tracker (its ``Sections:`` line names every open
  section) posts ``**Sealed by:** #<follow-up PR>``: sections posted after the first seal never count, and the
  next deferral of the theme opens a new tracker. A PARTIAL follow-up never seals (hstack#5594; OPERATOR RULING
  2026-12-01, DECIDED on hadrien-de-march/lose-it#18222 c7301654304; 16 KB cap since 2026-12-13).
* **Sections a follow-up resolves.** A follow-up of a theme tracker names them in its PR body on a line
  of its own, ``Sections: #<parent>, #<parent>``: the parents whose sections it fixes.
* **Done.** When such a follow-up merges, the Medium Defer Watchdog posts a comment whose first line is
  ``**Sections done by:** #<follow-up PR>``, followed by one ``- Parent #<pr> at <sha> comment <i>`` line per
  ticked section: its parent, its Source SHA and its position ``i`` in the tracker's comment stream. A line covers
  exactly that section, and only when it was posted before the tick (:func:`covered_sections`), so a section a
  writer appends while the tick is posted, or a re-stamp section of the same parent, stays open; ticking an
  unsealed tracker is therefore safe, and a partial needs no seal (hstack#5594, hstack#5637). A parent is done
  when every counted section of it is covered. A legacy bare ``- Parent #<pr>`` line covers every section of that
  parent posted before it. The watchdog ticks only the sections the follow-up's last Agent Review verdict graded
  RESOLVED or validly DISMISSED (``_deferral_theme_tick_bound``); a line ends ``(dismissed: <n>)`` when it has some.
  Only a done comment posted under the watchdog's token counts (the Actions bot, a writer by the one lookup):
  anyone who can comment could otherwise post one and discharge a section nobody fixed. Every reader builds
  its comment stream with :func:`trusted_comment_bodies`: sections and seals through
  ``_deferral_theme_sections.writer_checked_bodies`` (THE writer check), any other author's tick blanked.
* **Superseded.** A writer's ``**Sections superseded by:**`` tick covers the earlier sections of a parent a later
  section carries or grades whole (``_deferral_theme_carry``; ``superseded_cover``); any other author's is blanked.
* **Close (one-shot, hstack#5572).** ``Fixes #<tracker>`` closes the issue at merge, so a follow-up may carry it
  only when the tracker is SEALED (an unsealed one still takes sections, which a close would drop; a partial that
  only TICKS needs no seal) and its ``Sections:`` line names counted sections there. Sections it does not name never
  hold the close back: its merge IS the close (the ruling above, which replaced "closes only when every section is
  done"). One that leaves the tracker open writes ``Refs #<tracker>``, ``Sections:`` and ``Partial:`` lines
  (``check_followup_closes_tracker``).
Stdlib only, like its sibling: the CI check and the watchdog load it from ``scripts/``."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Callable  # noqa: UP035 -- PermissionFor is evaluated at import, on the review runner's Python 3.8

from _deferral_theme_fold_lines import (
    SUPERSEDE_RE, CountedFor, FoldLine, counted_reader, fold_lines, fold_problems, ledger_problems, superseded_cover)
from _deferral_theme_sections import (
    ACTIONS_BOT_LOGINS,
    WRITE_PERMISSIONS,
    Section,
    ThemeSectionError,
    counted_sections,
    writer_checked_bodies,
)

DONE_RE = re.compile(r"^\*\*Sections done by:\*\* #(\d+)[ \t]*$")
#: A done line: ``- Parent #<p>``, optionally ``at <sha>`` and then ``comment <i>`` (the section's position).
_DONE_ITEM_RE = re.compile(
    r"(?m)^- Parent #(\d+)(?: at ([0-9a-f]{7,40})(?: comment (\d+))?)?(?: \(dismissed: \d+\))?[ \t]*$")
#: ``Sections: #12, #34`` on a line of its own in a follow-up's PR body (case of ``Sections`` ignored).
SECTIONS_LINE_RE = re.compile(r"(?i)[ \t]*Sections:[ \t]*(#\d+(?:[ \t]*,[ \t]*#\d+)*)[ \t]*")
_ANY_SECTIONS_LINE_RE = re.compile(r"(?i)^[ \t]*Sections:")
#: A CommonMark fence line: up to three spaces, then three or more backticks or tildes, then the rest (an info
#: string on an opener).
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
#: ``Refs #N``: the trackers a partial names without closing them, ONE matcher for the close check and the watchdog's
#: ticks (hstack#5496). ``#900abc`` names none; a wrap may part the two words, a blank line (a removed fence) not.
REFS_RE = re.compile(r"\brefs?:?(?:[^\S\n]+|[^\S\n]*\n[^\S\n]*)#(\d+)\b", re.IGNORECASE)
#: ``Partial: <what remains>`` at the start of a line: the other half of a ``Refs #N`` partial (the close check).
PARTIAL_LINE_RE = re.compile(r"^\s*partial\s*:\s*\S", re.IGNORECASE | re.MULTILINE)
#: ``login`` -> that author's permission on the tracker's repository (``_deferral_theme_sections.repo_permission``).
PermissionFor = Callable[[str], str]


@dataclass(frozen=True)
class SectionState:
    """A theme tracker's counted sections, its first seal and the parents ticked done."""

    tracker: int
    counted: tuple[Section, ...]
    sealed_by: int | None
    done: frozenset[int]
    #: ``(parent, comment index)`` of every counted section a trusted tick covers (:func:`covered_sections`).
    covered: frozenset[tuple[int, int]] = frozenset()

    @property
    def parents(self) -> tuple[int, ...]:
        """Every parent with a counted section, in posting order, each once."""
        return tuple(dict.fromkeys(section.parent for section in self.counted))

    @property
    def open_parents(self) -> tuple[int, ...]:
        """The parents whose counted sections no done comment has ticked yet."""
        return tuple(parent for parent in self.parents if parent not in self.done)

    @property
    def open_sections(self) -> tuple[Section, ...]:
        """The counted sections no trusted tick covers: a half-ticked parent keeps only its uncovered ones."""
        return tuple(s for s in self.counted if (s.parent, s.index) not in self.covered)


def _first_line(text: str) -> str:
    return (text or "").lstrip("\n").split("\n", 1)[0].strip()


def render_seal(follow_up: int) -> str:
    """The seal comment a pickup posts for follow-up PR ``follow_up``."""
    if follow_up <= 0:
        raise ThemeSectionError(f"the sealing follow-up PR number must be positive, got {follow_up}")
    return (
        f"**Sealed by:** #{follow_up}\n\n"
        "The follow-up that closes this tracker took it: its `Sections:` line names every open section. "
        "Sections posted after this comment do not count; the next deferral of this theme opens a new "
        "tracker. When that follow-up (`Fixes #N`) merges, the issue closes and is never reopened.\n"
    )


def _done_line(item: int | Section, dismissed: Mapping[int, int]) -> str:
    """One done line: a Section by parent, Source SHA and comment position, with ``(dismissed: <n>)`` when *dismissed*
    counts some of its originals; a bare parent number is the legacy form (every earlier section of that parent)."""
    if not isinstance(item, Section):
        return f"- Parent #{item}"
    tail = f" (dismissed: {dismissed[item.index]})" if dismissed.get(item.index) else ""
    return f"- Parent #{item.parent} at {item.source_sha} comment {item.index}{tail}"


def render_done(follow_up: int, sections: Sequence[int | Section], dismissed: Mapping[int, int] | None = None) -> str:
    """The done comment for merged follow-up ``follow_up``. The watchdog passes Sections, so each line covers
    exactly that section and no other (hstack#5637); a bare parent number writes the legacy line. *dismissed* maps a
    section comment index to how many of its originals were graded DISMISSED (QTP tracker re-grade U1)."""
    numbers = [s.parent if isinstance(s, Section) else s for s in sections]
    if follow_up <= 0 or not sections or any(n <= 0 for n in numbers):
        raise ThemeSectionError(f"a done comment needs a positive follow-up PR and sections: #{follow_up}, {numbers}")
    items = "\n".join(dict.fromkeys(_done_line(item, dismissed or {}) for item in sections))
    return f"**Sections done by:** #{follow_up}\n\n{items}\n"


def _author_login(row: Mapping[str, object]) -> str:
    author = row.get("author")
    login = author.get("login") if isinstance(author, Mapping) else None
    return login if isinstance(login, str) else ""


def _watchdog_tick(row: Mapping[str, object], permission_for: PermissionFor) -> bool:
    """Whether a done comment was posted under the watchdog's token: the Actions bot, a writer by the one lookup."""
    login = _author_login(row)
    return login in ACTIONS_BOT_LOGINS and permission_for(login) in WRITE_PERMISSIONS


def trusted_comment_bodies(comments: Sequence[Mapping[str, object]], permission_for: PermissionFor,
                           void: Iterable[int] = ()) -> list[str]:
    """Comment rows as bodies in posting order, through ``writer_checked_bodies`` (a non-writer's section or seal
    refuses; a *void* seal is read past), every done comment not posted by the watchdog's token blanked."""
    bodies = writer_checked_bodies(comments, permission_for, void)
    # The same posting order writer_checked_bodies sorts by (it has validated every row's createdAt).
    rows = [row for _at, row in sorted(enumerate(comments), key=lambda pair: (str(pair[1]["createdAt"]), pair[0]))]
    if len(bodies) != len(rows):  # zip(strict=True) is 3.10+, and the review runner may run Python 3.8 (hstack#5520)
        raise ThemeSectionError(f"{len(bodies)} checked bodies for {len(rows)} comment rows; refusing to pair them")
    return ["" if (DONE_RE.match(_first_line(body)) and not _watchdog_tick(row, permission_for)) or (SUPERSEDE_RE.match(
        _first_line(body)) and permission_for(_author_login(row)) not in WRITE_PERMISSIONS) else body
        for body, row in zip(bodies, rows)]


def _item_covers(item: tuple[str, str, str], section: Section) -> bool:
    """Whether one done line ``(parent, sha, index)`` names *section*: its parent, then its Source SHA and its
    comment position when the line carries them (a bare legacy line names every section of the parent)."""
    parent, sha, index = item
    if int(parent) != section.parent or (index and int(index) != section.index):
        return False
    return not sha or section.source_sha.startswith(sha.lower()) or sha.lower().startswith(section.source_sha)


def covered_sections(comment_bodies: Sequence[str], counted: Sequence[Section],
                     tracker: int | None = None) -> frozenset[tuple[int, int]]:
    """``(parent, index)`` of each counted section a LATER ``**Sections done by:**`` line names, or a later supersede
    tick of tracker *tracker* (``superseded_cover``). A tick never covers a section posted after it (hstack#5594)."""
    ticks = [(at, _DONE_ITEM_RE.findall(text))
             for at, text in enumerate(comment_bodies) if DONE_RE.match(_first_line(text)) is not None]
    return superseded_cover(comment_bodies, counted, tracker) | frozenset(
        (s.parent, s.index) for s in counted
        if any(at > s.index and any(_item_covers(item, s) for item in items) for at, items in ticks))


def done_parents(comment_bodies: Sequence[str], counted: Sequence[Section], tracker: int | None = None
                 ) -> frozenset[int]:
    """The parents EVERY counted section of which a trusted tick covers (:func:`covered_sections`)."""
    covered = covered_sections(comment_bodies, counted, tracker)
    return frozenset(s.parent for s in counted) - {s.parent for s in counted if (s.parent, s.index) not in covered}


def checked_section_state(
    comments: Sequence[Mapping[str, object]], permission_for: PermissionFor, *, tracker: int, void: Iterable[int] = ()
) -> SectionState:
    """:func:`section_state` of tracker ``tracker``'s comment ROWS, read through :func:`trusted_comment_bodies`;
    a refused row, section or seal raises ``ThemeSectionError`` naming the tracker. *void*: the seals read past."""
    try:
        bodies = trusted_comment_bodies(comments, permission_for, voided := frozenset(void))
    except ThemeSectionError as exc:
        raise ThemeSectionError(f"theme tracker #{tracker}: {exc}") from exc
    return section_state(bodies, tracker=tracker, void=voided)


def section_state(comment_bodies: Sequence[str], *, tracker: int, void: Iterable[int] = ()) -> SectionState:
    """The counted sections (before the first seal not in *void*), the seal and the ticks of tracker ``tracker``."""
    try:
        counted, sealed_by = counted_sections(comment_bodies, void)
    except ThemeSectionError as exc:
        raise ThemeSectionError(f"theme tracker #{tracker}: {exc}") from exc
    return SectionState(tracker, tuple(counted), sealed_by, done_parents(comment_bodies, counted, tracker),
                        covered_sections(comment_bodies, counted, tracker))


def _closes(line: str, opener: str) -> bool:
    """CommonMark: the same character, at least as long, nothing after it but spaces."""
    match = _FENCE_RE.match(line)
    return (match is not None and match.group(1)[0] == opener[0]
            and len(match.group(1)) >= len(opener) and not match.group(2).strip())


def unfenced_lines(body: str, *, keep_block_boundaries: bool = False) -> list[str]:
    """The lines of *body* outside every fenced code block (CommonMark fences).

    Inside a fence every line is content until a valid closer; an unclosed fence runs to the end. A backtick
    opener whose info string holds a backtick is not a fence. (``_own_pr_review_state_followup`` re-exports it.)
    With *keep_block_boundaries*, each fence leaves one blank line where it stood: a fence ends the paragraph
    (a lazy blockquote continuation included) before it, so a reader of blocks still sees that end (hstack#5651).
    """
    kept: list[str] = []
    opener: str | None = None
    for line in body.splitlines():
        if opener is not None:
            opener = None if _closes(line, opener) else opener
            continue
        match = _FENCE_RE.match(line)
        if match is not None and not (match.group(1)[0] == "`" and "`" in match.group(2)):
            opener = match.group(1)
            if keep_block_boundaries:
                kept.append("")
        else:
            kept.append(line)
    return kept


def body_prose(body: str) -> str:
    """*body* outside every fenced code block and every blockquote: an example or a quote declares nothing.

    A blockquote runs from a ``>`` line to the next blank line: a later line without its own ``>`` is a LAZY
    continuation of the quoted paragraph (CommonMark), so it stays quoted (hstack#5642). THE prose every
    declaration of a follow-up's body is read from: its ``Sections:`` line (grading AND ticking, #5647 round 2)
    and its partial tracker references (``_theme_inventory_scope.partial_tracker_numbers``). A fenced block ends
    a quote too (``keep_block_boundaries``, hstack#5651): the prose after a fenced example is never quoted."""
    kept: list[str] = []
    quoted = False
    for line in unfenced_lines(body, keep_block_boundaries=True):
        if line.lstrip().startswith(">"):
            quoted = True
        elif not line.strip():
            quoted = False
            kept.append(line)
        elif not quoted:
            kept.append(line)
    return "\n".join(kept)


def titled_partial_declared(number: int | None, body: str) -> bool:
    """Does the PROSE of *body* (:func:`body_prose`) carry both halves of the partial a follow-up titled after
    tracker *number* declares, ``Refs #<number>`` and a ``Partial: <what remains>`` line? A fenced or quoted
    example declares neither (hstack#5664), as for the ``Sections:`` line."""
    prose = body_prose(body)  # each line on its own: a bare `Partial:` never borrows the next line as its remainder
    refs = {int(ref) for ref in REFS_RE.findall(prose)}
    return number in refs and any(PARTIAL_LINE_RE.match(line) for line in prose.splitlines())


def declared_sections(pr_body: str) -> frozenset[int] | None:
    """The parents a PR body's PROSE ``Sections:`` line names (:func:`body_prose`); ``None`` when it has none.

    A ``Sections:`` line this grammar cannot read is refused, never read as absent: a typo must not
    turn a follow-up that meant to resolve two sections into one that resolves none. A fenced or quoted
    ``Sections:`` example is not a declaration, so the parents graded and the parents ticked are one set.
    """
    parents: set[int] = set()
    for line in body_prose(pr_body or "").splitlines():
        if _ANY_SECTIONS_LINE_RE.match(line) is None:
            continue
        found = SECTIONS_LINE_RE.fullmatch(line)
        if found is None:
            raise ThemeSectionError(
                f"the PR body's line {line!r} is not `Sections: #<parent>, #<parent>` (bare PR numbers, "
                "comma-separated, nothing else on the line)"
            )
        parents.update(int(number) for number in re.findall(r"#(\d+)", found.group(1)))
    return frozenset(parents) if parents else None


def has_sections_line(pr_body: str) -> bool:
    """Whether any PROSE line of ``pr_body`` (:func:`body_prose`) opens with ``Sections:`` (well formed or not)."""
    return any(_ANY_SECTIONS_LINE_RE.match(line) for line in body_prose(pr_body or "").splitlines())


def unknown_sections(state: SectionState, declared: Iterable[int]) -> tuple[int, ...]:
    """Declared parents with no counted section on the tracker (a typo, or a section after the seal)."""
    return tuple(sorted(set(declared) - set(state.parents)))


def _trackers_text(trackers: Iterable[int]) -> str:
    return ", ".join(f"#{t}" for t in sorted(trackers))


def _tracker_problems(state: SectionState, declared: frozenset[int], *, closing: bool) -> list[str]:
    """An unsealed tracker this PR closes. Ticking an unsealed one is no problem: a tick covers only the sections it
    names, posted before it (:func:`covered_sections`), so a partial never seals and the next deferral of the theme
    still lands on this tracker (hstack#5594). Sections a CLOSE leaves unticked are no problem either: the close is
    one-shot (OPERATOR RULING 2026-12-01, DECIDED on hadrien-de-march/lose-it#18222, hstack#5572), but
    each tracker a PR closes must hold at least one of its declared sections: the union check of
    :func:`follow_up_refusal` alone would let a PR close a second tracker it names no section of (#5573 round 1)."""
    if state.sealed_by is None and closing:
        # An unsealed tracker still takes sections: one appended after this check passed would be closed unseen.
        return [f"theme tracker #{state.tracker} is not sealed, so it still accepts sections and closing it could "
                "drop one posted after this check; name every open section on your `Sections:` line, run the "
                "pickup with `--seal-pr <this PR>` (it posts `**Sealed by:**`) and rerun this check, or keep the "
                "tracker open as a partial (`Refs #<tracker>` and a `Partial:` line)"]
    if closing and declared.isdisjoint(state.parents):
        return [f"this PR closes theme tracker #{state.tracker} but its `Sections:` line names no counted parent "
                f"there (counted: {_trackers_text(state.parents) or 'none'}); name the sections it fixes there, or "
                "drop the closing reference to it"]
    return []


def _untracked_sections(body: str) -> str | None:
    """A ``Sections:`` line with no theme tracker to tick is refused before merge, as the watchdog refuses it after
    (``references no tracker``); a PR with no such line is not a theme follow-up (hstack#5521 round 1)."""
    if not has_sections_line(body):
        return None
    return ("this PR declares `Sections:` but references no theme tracker, so the watchdog could tick none of its "
            "sections: add `Refs #<tracker>` (a partial) or a closing reference (`Fixes #<tracker>`) to the tracker")


def follow_up_refusal(
    body: str, *, closed: Iterable[int], referenced: Iterable[int], comments_for: Callable[[int], Sequence[str]],
    per_parent: Mapping[int, tuple[str, str]] | None = None,
) -> str | None:
    """Why a PR that closes theme trackers ``closed`` and names ``referenced`` ones as a partial is refused;
    ``None`` when it may merge.

    Its ``Sections:`` line must exist, and each parent it names must have a counted section on one of those
    trackers TOGETHER (a follow-up may span two trackers, as the watchdog's tick does, hstack consumer syncs of
    0.15.19); each tracker it closes or ticks must be sealed. A tracker it closes may keep sections it does not
    name: the close is one-shot (hstack#5572). A FOLDED tracker's ledger PR carries fold lines (``fold_problems``),
    and so does one closing legacy *per_parent* trackers (number -> ``(title, body)``, ``ledger_problems``)."""
    closing = frozenset(closed)
    trackers = sorted(closing | frozenset(referenced))
    folds = fold_lines(prose := body_prose(body))  # a docs-ledger PR's lines (_deferral_theme_fold_lines)
    counted_for = counted_reader(comments_for)  # one snapshot per destination for every line
    ledger = ledger_problems(prose, closing, per_parent or {}, counted_for)  # a per-parent source needs no seal
    if not trackers:
        return "\n  ".join([*ledger, *filter(None, [_untracked_sections(body)])]) or None
    try:
        declared = declared_sections(body)
    except ThemeSectionError as error:
        return str(error)
    states, problems = _read_states(trackers, comments_for)
    problems += ledger
    if declared is None and not folds:
        return "\n  ".join(problems + [
            f"this PR {'closes' if t in closing else 'references'} theme tracker #{t} but names no sections: add a "
            f"line `Sections: #<parent>, ...` naming the parents whose sections it fixes (open: "
            f"{_trackers_text(s.open_parents) or 'none'})" for t, s in states.items()])
    declared = declared or frozenset()
    known = {parent for state in states.values() for parent in state.parents}
    problems += [f"`Sections:` names #{p}, which has no counted section on theme tracker(s) {_trackers_text(states)} "
                 "(a typo, or a section posted after the seal)" for p in sorted(declared - known)]
    for state in states.values():
        problems += _state_problems(state, declared, folds, counted_for, closing=closing)
    return "\n  ".join(problems) if problems else None


def _read_states(
    trackers: Sequence[int], comments_for: Callable[[int], Sequence[str]]
) -> tuple[dict[int, SectionState], list[str]]:
    """Each tracker's :func:`section_state`, and a problem naming each one that cannot be read."""
    states: dict[int, SectionState] = {}
    problems: list[str] = []
    for tracker in trackers:
        try:
            states[tracker] = section_state(comments_for(tracker), tracker=tracker)
        except ThemeSectionError as error:
            problems.append(f"{error}; fix the tracker's section comment before closing or ticking it")
    return states, problems


def _state_problems(state: SectionState, declared: frozenset[int], folds: Sequence[FoldLine],
                    counted_for: CountedFor, *, closing: frozenset[int]) -> list[str]:
    """:func:`_tracker_problems`; a closed tracker's open sections no ``Sections:`` names need fold lines."""
    tracker = state.tracker
    moved = frozenset(f.parent for f in folds if f.source == tracker) if tracker in closing else frozenset()
    unfixed = [s for s in state.open_sections if s.parent not in declared]
    problems = fold_problems(tracker, unfixed, folds, counted_for, closing=closing) if moved else []
    return problems + _tracker_problems(state, declared | moved, closing=tracker in closing)

