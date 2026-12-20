"""Where each moved section of a theme fold lands, proven for EVERY section before the first post.

``deferral_theme_fold.fold`` places all sections first (:func:`place`, no write, a tracker still to be filed is a
negative placeholder), then files and posts (:func:`post`). A section a later check refuses therefore leaves nothing
posted. Both the placement and the fresh read before each post prove what the follow-up review will read: the
tracker's room under the 16 KB cap, not sealed or linked to a closing PR, and the parent's COMBINED review scope
(``dtt._prove_parent_scope``), which raw comment bytes alone do not bound (two rounds of one parent).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from _deferral_theme_cap import rows_take_sections
from _deferral_theme_sections import Section, ThemeSectionError, theme_title
from _own_pr_review_state_manifest import BODY_BYTE_LIMIT
from codex_own_pr import deferral_theme_tracker as dtt
from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError

GhRunner = Callable[[Sequence[str]], str]
PermissionFor = Callable[[str], str]


class FoldError(ValueError):
    """A fold that must not run, or did not land; the message names the trackers."""


def has_room(rows: object, number: int, texts: Sequence[str]) -> bool:
    """Whether tracker *number*, whose comment rows are *rows*, takes all of *texts* together under the cap."""
    try:
        return rows_take_sections(rows if isinstance(rows, list) else [], tracker=number, texts=list(texts))
    except ThemeSectionError as exc:
        raise OrchestrateDeferError(str(exc)) from exc


def post(run_gh: GhRunner, *, repo: str, destination: int, section: Section, text: str,
         permission_for: PermissionFor) -> bool:
    """Post *text* unless the destination already counts it; ``True`` when this call posted. The fresh read re-proves
    what :func:`place` proved, since a writer on another host may have posted, sealed or linked a closing PR since."""
    row = dtt._view(run_gh, repo=repo, number=destination)
    bodies = dtt._comment_bodies(row, repo=repo, number=destination, run_gh=run_gh, permission_for=permission_for)
    if dtt.is_sealed(row, bodies):
        raise FoldError(f"destination #{destination} was closed, sealed or linked to a closing PR since the choice: "
                        f"nothing was posted for the section of #{section.parent}, rerun the fold")
    if dtt._counted(bodies, parent=section.parent, source_sha=section.source_sha, tracker=destination, expected=text):
        dtt._prove_parent_scope(bodies, parent=section.parent, where=f"{repo}#{destination}")
        return False
    if not dtt._has_room(row, destination, text):
        raise FoldError(f"destination #{destination} no longer has room under the 16 KB cap for the section of "
                        f"#{section.parent} (a concurrent writer posted); nothing was posted for it, rerun the fold")
    dtt._prove_parent_scope([*bodies, text], parent=section.parent, where=f"{repo}#{destination}")
    run_gh(["issue", "comment", str(destination), "--repo", repo, "--body", text])
    return True


def precheck(run_gh: GhRunner, *, repo: str, placed: Sequence[tuple[Section, str, int]],
             permission_for: PermissionFor) -> None:
    """The fresh-read checks of :func:`post`, run for EVERY existing target with all of its sections together, before
    the first write: a tracker sealed, linked to a closing PR, out of room or over the parent's review scope since
    :func:`place` read it refuses the whole fold with nothing posted. Two hosts cannot be made atomic (a comment
    cannot be compare-and-swapped): a change landing between this pass and a later post is still caught by
    :func:`post` and :func:`read_back`, and a rerun finds the posted sections counted."""
    by_target: dict[int, list[tuple[Section, str]]] = {}
    for section, text, target in placed:
        if target > 0:
            by_target.setdefault(target, []).append((section, text))
    for target, items in by_target.items():
        row = dtt._view(run_gh, repo=repo, number=target)
        bodies = dtt._comment_bodies(row, repo=repo, number=target, run_gh=run_gh, permission_for=permission_for)
        if dtt.is_sealed(row, bodies):
            raise FoldError(f"destination #{target} was closed, sealed or linked to a closing PR since the choice: "
                            "nothing was posted, rerun the fold")
        new = [(s, t) for s, t in items if not dtt._counted(
            bodies, parent=s.parent, source_sha=s.source_sha, tracker=target, expected=t)]
        if new and not has_room(row.get("comments"), target, [t for _s, t in new]):
            raise FoldError(f"destination #{target} no longer has room under the 16 KB cap for its sections of this "
                            "fold (a concurrent writer posted); nothing was posted, rerun the fold")
        for parent in dict.fromkeys(s.parent for s, _t in items):
            dtt._prove_parent_scope([*bodies, *(t for s, t in new if s.parent == parent)], parent=parent,
                                    where=f"{repo}#{target}")


def read_back(run_gh: GhRunner, *, repo: str, destination: int, moved: Sequence[tuple[Section, str]],
              permission_for: PermissionFor) -> None:
    """Every moved section counts on the still-open destination, which still reads as one manifest."""
    row = dtt._view(run_gh, repo=repo, number=destination)
    bodies = dtt._comment_bodies(row, repo=repo, number=destination, run_gh=run_gh, permission_for=permission_for)
    if dtt.is_sealed(row, bodies):
        raise FoldError(f"destination #{destination} was sealed or closed during the fold; rerun against the theme's "
                        "open tracker (the sections already posted there are counted, or are not, as read)")
    missing = [f"#{s.parent} at {s.source_sha[:12]}" for s, text in moved if not dtt._counted(
        bodies, parent=s.parent, source_sha=s.source_sha, tracker=destination, expected=text)]
    if missing:
        raise FoldError(f"destination #{destination} does not count the moved section(s) {', '.join(missing)}")
    dtt._prove_readable(bodies, where=f"theme tracker {repo}#{destination}, after the fold,")
    for parent in dict.fromkeys(s.parent for s, _text in moved):
        dtt._prove_parent_scope(bodies, parent=parent, where=f"{repo}#{destination}")


def _virtual_for(parent: int, text: str, pending: Mapping[int, list[str]]) -> int | None:
    """The newest tracker still to be filed (a negative key of *pending*) that takes *text* with the parent's scope."""
    for key in sorted(k for k in pending if k < 0):
        if has_room([], key, [*pending[key], text]):
            dtt._prove_parent_scope([*pending[key], text], parent=parent, where="a tracker to be filed")
            return key
    return None


def _reuse_counted(row: Mapping[str, object], bodies: Sequence[str], *, number: int, section: Section, where: str,
                   pending: Mapping[int, list[str]]) -> int:
    """Tracker *number* already counts the section: refused when it is closed, sealed or linked to a closing PR, and
    when the parent's scope there (with the sections this fold placed on it) is over the review limit, so a retry of
    a refused deferral refuses again."""
    if dtt.is_sealed(row, bodies):
        raise FoldError(
            f"the section of #{section.parent} at {section.source_sha[:12]} is counted on #{number}, which "
            "is closed, sealed or linked to a closing PR: it is neither reused nor posted twice; nothing was posted")
    dtt._prove_parent_scope([*bodies, *pending.get(number, [])], parent=section.parent, where=f"{where}#{number}")
    return number


def place(
    run_gh: GhRunner, *, repo: str, theme: str, source: int, destination: int, text: str, section: Section,
    permission_for: PermissionFor, pending: dict[int, list[str]],
) -> int:
    """The open tracker one moved section lands on, never overflowing the 16 KB cap of open sections nor the review
    scope of its parent (the writer's own measures): one that already counts it, else *destination* when it takes it,
    else the newest other open tracker of the theme that does (never the source), else one still to be filed (a
    negative key). *pending* holds the texts already placed on each tracker by this fold and is updated here."""
    title, room, room_bodies = theme_title(theme), None, []
    others = {*dtt.open_numbers(run_gh, repo=repo, title=title)} - {source, destination}
    for number in [destination, *sorted(others, reverse=True)]:
        row = dtt._view(run_gh, repo=repo, number=number)
        if row.get("title") != title:
            continue
        bodies = dtt._comment_bodies(row, repo=repo, number=number, run_gh=run_gh, permission_for=permission_for)
        if dtt._counted(bodies, parent=section.parent, source_sha=section.source_sha, tracker=number, expected=text):
            return _reuse_counted(row, bodies, number=number, section=section, where=repo, pending=pending)
        if room is None and not dtt.is_sealed(row, bodies) and has_room(
                row.get("comments"), number, [*pending.get(number, []), text]):
            room, room_bodies = number, bodies
    dtt._prove_readable([text], where=f"the section for parent #{section.parent}, alone,", limit=BODY_BYTE_LIMIT)
    target = _prove_choice(room, room_bodies, section=section, text=text, where=repo, pending=pending)
    pending.setdefault(target, []).append(text)
    return target


def _prove_choice(room: int | None, room_bodies: Sequence[str], *, section: Section, text: str, where: str,
                  pending: Mapping[int, list[str]]) -> int:
    """*room* (a real tracker with room, whose bodies are *room_bodies*), else a tracker still to be filed; the
    parent's combined review scope with the sections placed so far is proven before it is accepted."""
    if room is not None:
        dtt._prove_parent_scope([*room_bodies, *pending.get(room, []), text], parent=section.parent,
                                where=f"{where}#{room}")
        return room
    virtual = _virtual_for(section.parent, text, pending)
    if virtual is not None:
        return virtual
    dtt._prove_parent_scope([text], parent=section.parent, where="a tracker to be filed")
    return min([0, *pending]) - 1
