"""After a parent's section is posted: tick the earlier sections of that parent it supersedes (medium-followups row 2).

``_deferral_theme_carry`` holds the rule; this is the writer's half, run by every section writer (the CLI
``deferral_theme_tracker.run``, the daemon's ``_daemon_defer_bodies`` and the watchdog's ``_mdw_theme``) under the
theme lock, right after ``append_section``. It reads the parent's sections on every open tracker of the theme that
ONE read of the parent's timeline names as holding them (``holder_numbers``) plus the destination, through the
writer check, and posts one ``**Sections superseded by:**`` tick per tracker holding a superseded section. It is
idempotent: a section already ticked is no longer open, so a retry of the same round posts nothing. A section of the
parent it cannot read refuses the whole step before any tick, naming the comment (``originals_reader``): what the
section holds, and so what a later one carries, is unknown. An earlier section whose reference GitHub has not recorded
yet stays open: the "both stay open" side of the rule, never a lost original.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence

from _deferral_theme_carry import Placed, may_supersede, prior_grades, render_supersede, superseded_by
from _deferral_theme_sections import ACTIONS_BOT_LOGINS, Section, ThemeSectionError, theme_title
from _own_pr_review_state_manifest import ManifestError, section_originals
from _theme_void_bodies import void_checked_section_state

from codex_own_pr._closing_refs_row import view_issue_with_closing_refs
from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError
from codex_own_pr._theme_tracker_checks import ThemeResolution
from codex_own_pr._theme_tracker_pick import holder_numbers, refuse_closed_since

GhRunner = Callable[[Sequence[str]], str]
PermissionFor = Callable[[str], str]


def originals_reader() -> Callable[[Section], list[tuple[str, int | None, str]]]:
    """``section`` -> its originals as ``(file, line, text)``, read once per section; an unreadable one raises
    ``OrchestrateDeferError`` naming its parent, Source SHA and comment, never read as holding none."""
    seen: dict[tuple[int, int, str], list[tuple[str, int | None, str]]] = {}

    def read(section: Section) -> list[tuple[str, int | None, str]]:
        key = (section.parent, section.index, section.source_sha)
        if key not in seen:
            try:
                seen[key] = [(o["file"], o["line"], o["text"]) for o in section_originals(section, 1)]
            except ManifestError as exc:
                raise OrchestrateDeferError(
                    f"supersede: the originals of parent #{section.parent}'s section at {section.source_sha} (comment "
                    f"{section.index} of its tracker) cannot be read, so nothing was ticked: {exc}") from exc
        return seen[key]

    return read


def in_posting_order(found: Iterable[tuple[Placed, Sequence[Mapping[str, object]]]]) -> list[Placed]:
    """Sections of several trackers, each with its tracker's comment rows, in the order they were POSTED. A tracker's
    number says nothing about that order: a tracker freed of open bytes takes sections again after a newer one was
    filed (``_deferral_theme_cap``). Equal instants keep the tracker's, then the comment's order."""
    # A section's index counts its tracker's rows sorted by createdAt, as the writer check read them.
    keyed = [(sorted(str(row["createdAt"]) for row in rows)[p.section.index], p.tracker, p.section.index, p)
             for p, rows in found]
    return [p for *_key, p in sorted(keyed, key=lambda row: row[:3])]


def _with_actions_bot(permission_for: PermissionFor) -> PermissionFor:
    """*permission_for*, the Actions bot answered ``write`` without a call, as ``repo_permission`` answers it (its
    done ticks are read here; a caller's own lookup may not know the bot)."""
    return lambda login: "write" if login in ACTIONS_BOT_LOGINS else permission_for(login)


def parent_sections(run_gh: GhRunner, *, repo: str, title: str, trackers: Sequence[int], parent: int,
                    permission_for: PermissionFor) -> list[Placed]:
    """The parent's counted sections on the OPEN trackers titled *title* among *trackers*, in posting order
    (:func:`in_posting_order`), past a partial's void seal like the append path that placed them
    (QuantTradingPoule#26798)."""
    found: list[tuple[Placed, Sequence[Mapping[str, object]]]] = []
    writer = _with_actions_bot(permission_for)
    for number in sorted(set(trackers)):
        row = view_issue_with_closing_refs(run_gh, repo=repo, number=number)
        comments = row.get("comments")
        if row.get("title") != title or row.get("state") != "OPEN" or not isinstance(comments, list):
            continue
        try:
            state = void_checked_section_state(comments, writer, run_gh=run_gh, repo=repo, tracker=number)
        except ThemeSectionError as exc:
            raise OrchestrateDeferError(f"supersede: theme tracker {repo}#{number}: {exc}") from exc
        found += [(Placed(number, s, (s.parent, s.index) not in state.covered), comments)
                  for s in state.counted if s.parent == parent]
    return in_posting_order(found)


def supersede_after_append(
    run_gh: GhRunner, *, repo: str, theme: str, parent: int, source_sha: str, number: int, verdict: str,
    permission_for: PermissionFor,
) -> list[tuple[int, int]]:
    """Tick every earlier OPEN section of *parent* that the section at *source_sha* on tracker *number* supersedes;
    returns ``(tracker, comment index)`` of each section ticked (``[]`` when none, or the new one is not found). A
    verdict that carries and grades nothing (``may_supersede``) reads nothing: the plain deferral's reads stay bounded."""
    if not may_supersede(verdict):
        return []
    title = theme_title(theme)
    trackers = [*holder_numbers(run_gh, repo=repo, title=title, parent=parent), number]
    placed = parent_sections(run_gh, repo=repo, title=title, trackers=trackers, parent=parent,
                             permission_for=permission_for)
    mine = [at for at, p in enumerate(placed) if p.tracker == number and p.section.source_sha == source_sha.lower()]
    if not mine:
        return []
    found = superseded_by(placed, mine[-1], originals_reader(), prior_grades(verdict))
    new = placed[mine[-1]].section
    for tracker in sorted({item.earlier.tracker for item in found}):
        group = [item for item in found if item.earlier.tracker == tracker]
        tick = render_supersede(tracker=number, comment=new.index, new_sha=new.source_sha, superseded=group,
                                comment_id=new.comment_id)
        run_gh(["issue", "comment", str(tracker), "--repo", repo, "--body", tick])
    return [(item.earlier.tracker, item.earlier.section.index) for item in found]


def append_and_supersede(
    run_gh: GhRunner, *, repo: str, theme: str, parent: int, source_sha: str, section: str, verdict: str,
    permission_for: PermissionFor,
) -> ThemeResolution:
    """The watchdog's recovery append: under the theme lock, ``append_section`` on an OPEN tracker only (its
    ``open_only``, hstack#5712), then :func:`supersede_after_append`. A round the plan found on an open tracker that
    closed while this waited for the lock is refused (``refuse_closed_since``), never taken as landed."""
    from codex_own_pr import deferral_theme_tracker as dtt  # here, not at import: that module imports this one

    plan = dtt.plan_append(run_gh, repo=repo, theme=theme, parent=parent, source_sha=source_sha, section=section,
                           permission_for=permission_for, open_only=True)  # every holder read, BEFORE the lock
    with dtt.theme_lock(repo, theme):
        refuse_closed_since(run_gh, repo=repo, title=theme_title(theme), parent=parent, plan=plan)
        resolution = dtt.append_section(run_gh, repo=repo, theme=theme, parent=parent, source_sha=source_sha,
                                        section=section, permission_for=permission_for, open_only=True, plan=plan)
        supersede_after_append(run_gh, repo=repo, theme=theme, parent=parent, source_sha=source_sha,
                               number=resolution.number, verdict=verdict, permission_for=permission_for)
    return resolution
