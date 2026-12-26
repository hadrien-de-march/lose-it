"""The 16 KB cap on a theme deferral tracker's OPEN sections, so one follow-up PR can always fix and close it.

OPERATOR RULING 2026-12-13 (DECIDED on QuantTradingPoule#18222, c7666382663): a new deferral section rolls to a NEW
tracker of the same theme when adding it would push the open tracker's OPEN sections past 16,000 bytes, the
per-follow-up review limit (:data:`_deferral_theme_sections.BODY_BYTE_LIMIT`, reused here, never redefined). A single
section over the limit is a tracker of its own, so a theme may hold N open trackers. It supersedes ONE point of the
2026-12-01 rulings (hstack#5669, hstack#5594; DECIDED c7301654304): "a theme keeps ONE open tracker, whatever its
size". Everything else stays: sections are comments by a writer, a partial ticks only its sections, and only the
follow-up naming every open section seals and closes a tracker, whatever the order.

* **Open bytes** are the UTF-8 bytes of a tracker's open section comments: counted before the first seal, with no
  trusted done tick covering them (``_deferral_theme_close.SectionState.open_sections``). The ruling's basis was
  measured that way (451 sections: median 3,455 B, p90 7,463, max 18,360).
* **Two measures.** These bytes are the cap; the material a follow-up is reviewed on carries keys of its own and can be
  larger, so every writer also asks ``codex_own_pr._theme_tracker_checks.scope_fits`` before it adds a section.
* **New sections only.** The append path never splits a tracker already past the cap: it keeps draining through
  its follow-ups and takes no new section (:func:`takes_sections`); only ``deferral_theme_split.py`` breaks it down
  (OPERATOR RULING 2026-12-13, c7666578944, ``_deferral_theme_split``). :func:`cap_breaches` judges only sections posted at or after
  :data:`CAP_EFFECTIVE`, the instant of the ruling.
* Two hosts posting at once can both pass the choice and land past the cap (a comment cannot be compare-and-swapped):
  the section still counts, never lost, and :func:`cap_breaches` names it.

Stdlib only, like its siblings.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from _deferral_theme_close import DONE_RE, SectionState, covered_sections, section_state
from _deferral_theme_sections import (
    ACTIONS_BOT_LOGINS,
    BODY_BYTE_LIMIT,
    ThemeSectionError,
    comment_body,
    counted_sections,
)

#: The citation every reader of the cap names.
CAP_RULING = "OPERATOR RULING 2026-12-13 (DECIDED on QuantTradingPoule#18222, c7666382663)"
#: When the cap took effect: the ruling's DECIDED comment, 2026-12-13 06:02 Paris. Sections posted earlier are never
#: judged against it (ISO-8601 UTC strings of GitHub's ``createdAt`` order as text).
CAP_EFFECTIVE = "2026-12-13T05:02:43Z"


def section_bytes(text: str) -> int:
    """One section comment's size: its UTF-8 bytes."""
    return len(text.encode("utf-8"))


def open_bytes(state: SectionState) -> int:
    """The bytes of tracker *state*'s open sections (counted, no trusted tick covering them)."""
    return sum(section_bytes(section.body) for section in state.open_sections)


def takes_sections(state: SectionState, texts: Sequence[str]) -> bool:
    """Whether the tracker of *state* may take the new section comments *texts* under the cap: its open sections plus
    *texts* stay within :data:`BODY_BYTE_LIMIT`, or it holds no open section and *texts* is ONE section (a section
    over the limit alone is its own tracker)."""
    held = open_bytes(state)
    return held + sum(section_bytes(text) for text in texts) <= BODY_BYTE_LIMIT or (held == 0 and len(texts) == 1)


def _login(row: Mapping[str, object]) -> str:
    author = row.get("author")
    login = author.get("login") if isinstance(author, Mapping) else None
    return login if isinstance(login, str) else ""


def tick_trusted(comments: Sequence[Mapping[str, object]]) -> tuple[list[Mapping[str, object]], list[str]]:
    """The comment rows in posting order (``createdAt``, stable) and their bodies, a done tick blanked unless the
    Actions bot posted it (the watchdog's token, which the one permission lookup answers ``write`` without a call,
    ``_deferral_theme_sections.repo_permission``). Sections and seals are NOT writer-checked here: every
    caller (the append path, the fold, the board) reads them through ``writer_checked_bodies`` first."""
    ordered = [row for _at, row in sorted(enumerate(comments), key=lambda p: (str(p[1].get("createdAt") or ""), p[0]))]
    bodies = [comment_body(row) for row in ordered]  # with their ids: a tick names its section by it
    return ordered, ["" if DONE_RE.match(body.lstrip("\n").split("\n", 1)[0].strip())
                     and _login(row) not in ACTIONS_BOT_LOGINS else body for row, body in zip(ordered, bodies)]


def rows_state(comments: Sequence[Mapping[str, object]], checked: Sequence[str], *, tracker: int) -> SectionState:
    """The section state the cap measures of tracker *tracker*'s comment ROWS (:func:`tick_trusted`), read past its
    void seals: *checked* is the same rows' bodies as the append path read them (``_theme_void_bodies``'s
    ``void_checked_bodies``, a void seal blanked in place), and what is blank there is blank here. Before, a partial's
    void seal ended the count, so the sections after it weighed nothing and the tracker grew past the cap."""
    bodies = tick_trusted(comments)[1]
    if len(bodies) != len(checked):  # zip(strict=True) is 3.10+ (hstack#5520)
        raise ThemeSectionError(f"theme tracker #{tracker}: {len(checked)} checked bodies for {len(bodies)} comment "
                                "rows; its open bytes cannot be measured")
    return section_state([body if seen else "" for body, seen in zip(bodies, checked)], tracker=tracker)


def rows_take_sections(comments: Sequence[Mapping[str, object]], checked: Sequence[str], *, tracker: int,
                       texts: Sequence[str]) -> bool:
    """:func:`takes_sections` of tracker *tracker*'s comment rows and *checked* bodies (:func:`rows_state`)."""
    return takes_sections(rows_state(comments, checked, tracker=tracker), texts)


def cap_breaches(comments: Sequence[Mapping[str, object]], *, since: str = CAP_EFFECTIVE) -> list[str]:
    """Each counted section of a theme tracker's comment rows (``body``, ``createdAt``, ``author.login``) posted at or
    after *since* onto open sections that, with it, crossed :data:`BODY_BYTE_LIMIT`, one line naming it.

    A board read, never a gate (:func:`tick_trusted`). A section landing on a tracker with no open section is never a
    breach (it is its own tracker); nor is a section posted before *since* (existing trackers keep draining)."""
    ordered, bodies = tick_trusted(comments)
    counted, _sealed_by = counted_sections(bodies)
    found: list[str] = []
    for at, section in enumerate(counted):
        posted = str(ordered[section.index].get("createdAt") or "")
        earlier = counted[:at]
        covered = covered_sections(bodies[:section.index], earlier)
        held = sum(section_bytes(s.body) for s in earlier if (s.parent, s.index) not in covered)
        total = held + section_bytes(section.body)
        if posted >= since and held and total > BODY_BYTE_LIMIT:
            found.append(f"section for #{section.parent} (comment {section.index}, posted {posted}) took the open "
                         f"sections to {total} bytes, over the {BODY_BYTE_LIMIT}-byte cap")
    return found
