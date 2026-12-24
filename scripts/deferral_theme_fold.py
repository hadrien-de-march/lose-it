#!/usr/bin/env python3
"""Fold one THEME deferral tracker into an open tracker of its theme, section by section (hstack#5594).

OPERATOR RULING 2026-12-01 (DECIDED on hadrien-de-march/lose-it#18222, comment 7301654304, "As applied"):
a theme keeps ONE open tracker, and the sections a tracker still holds get follow-ups until each closes. A stale
SEALED tracker whose open sections nobody ticked cannot be closed with a plain ``Closes #N`` (it would drop them):
this tool reposts every OPEN section of the source (counted, no trusted done tick covering it) VERBATIM as a
``## Parent #<pr>`` section comment of the destination, through the hstack section writer (``render_section``:
same owner, same Source SHA, same findings), under the theme lock, and reads each one back as counted there.

It prints one ledger line per moved section on stdout,
``#<src> folded into theme tracker #<dst>, section for #<parent> at SHA <sha>``
(``_deferral_theme_fold_lines``). A docs-ledger PR whose body carries those lines and ``Closes #<src>`` then passes
the close check, which verifies every line against the destination (a missing or altered line is refused, named).

A theme source that is not sealed yet is sealed by its ledger PR, through the ONE sealing path, the pickup
(hstack#5740): ``check_deferral_duplicate.py --resolving <src> --pr <a parent of src> --head <its Source SHA, all 40
digits> --seal-pr <ledger PR>`` posts ``**Sealed by:** #<ledger PR>`` and reads it back, only when every open section
of the source has a fold line the destination counts (``_deferral_pickup_partial.folded_parents``). A partial fold (a
section left unmoved, or one the destination does not count) is NOT sealed, each problem named on stderr, and the
close check keeps refusing the ledger PR. Before hstack#5740 the pickup read only a ``Sections:`` line, which a ledger
PR has none of, so each unsealed source needed a hand seal. This tool posts no seal: it cannot know the ledger PR.

Refused (exit 1, named on stderr): a source and destination of different themes, the same tracker twice, a closed
source, a destination that is closed, sealed or linked to a closing PR, and a source section the writer cannot
reproduce byte for byte, and a theme source with no open section left (nothing to fold, so no ledger line: its
ledger PR would carry neither a fold line nor a ``Sections:`` line). Since the 16 KB cap of open sections (OPERATOR
RULING 2026-12-13, DECIDED c7666382663) a theme may hold N open trackers, and any of them may be the destination.
A theme-to-theme fold NEVER overflows a destination (the cap's purpose: one follow-up PR can always fix and close a
tracker): each section goes to ``--destination`` while it has room (``has_room``), else to another open tracker of the
theme with room (the newest first, never the source), else to a new tracker (a section over the limit goes alone); the
ledger line names the tracker each section landed on.
Idempotent: a section the destination already counts (same parent, Source SHA and findings) is not posted again.

A legacy PER-PARENT tracker (``Deferred MEDIUM findings from #<parent>``) is a source too, once the base runs
``review.medium_trackers.mode: theme`` (hstack#5474). Its theme is ``theme_of`` over the parent PR's changed files
under the base config (``--source-theme`` must agree, or the fold is refused). Its body is ONE section: its
``**Source SHA:**``, its ``owner:`` line (else ``--owner``) and its findings verbatim
(``_deferral_theme_fold_lines.per_parent_source``); an unreadable or malformed body is refused before anything is
posted. The section goes through the canonical writer (``codex_own_pr.deferral_theme_tracker.append_section``),
which posts it on the theme's newest open tracker with room for it, files one when none has room, and reads it
back. ``--destination`` is then optional; when given it must be the tracker the writer chooses. A per-parent
source needs no seal: it has none, and no writer appends to it. The ledger line keeps the same shape.

    PYTHONPATH=scripts python3 scripts/deferral_theme_fold.py --repo <owner/repo> --source <N> --destination <M>
    PYTHONPATH=scripts python3 scripts/deferral_theme_fold.py --repo <owner/repo> --source <per-parent N> [--base-ref B]
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from _deferral_theme_cap import CAP_RULING
from _deferral_theme_fold_lines import FoldLine, PerParentSource, findings_of, per_parent_number, per_parent_source
from _deferral_theme_fold_place import FoldError, GhRunner, PermissionFor, precheck
from _deferral_theme_fold_place import place as _place
from _deferral_theme_fold_place import post as _post
from _deferral_theme_fold_place import read_back as _read_back
from _deferral_theme_map import ThemeMapError, TrackerPolicy, read_policy, theme_of
from _deferral_theme_sections import (
    THEME_TITLE_RE,
    Section,
    ThemeSectionError,
    render_header,
    render_section,
    repo_permission,
    theme_title,
)
from _theme_void_bodies import void_checked_section_state
from codex_own_pr import deferral_theme_tracker as dtt
from codex_own_pr import deferral_tracker_key as dtk
from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError
from codex_own_pr._theme_tracker_pick import AppendPlan

_OWNER_RE = re.compile(r"(?m)^owner: (.+)$")


@dataclass(frozen=True)
class Moved:
    """One open section of the source and whether this run posted it (``False``: the destination held it)."""

    line: FoldLine
    posted: bool


def tracker_kind(row: Mapping[str, object], number: int) -> str:
    """THE classifier of a fold tracker (hstack#5756): ``theme`` (``THEME_TITLE_RE``) or ``per-parent``
    (``per_parent_number``, either title shape); any other title is refused. Both paths of :func:`_run` and the
    theme check of :func:`plan` read it, so one tracker is never a theme tracker on one path and not on the other."""
    title = str(row.get("title") or "")
    if THEME_TITLE_RE.match(title):
        return "theme"
    if per_parent_number(title) is not None:
        return "per-parent"
    raise FoldError(f"#{number} is titled {title!r}: neither a theme tracker nor a per-parent tracker")


def _theme(row: Mapping[str, object], number: int) -> str:
    found = THEME_TITLE_RE.match(str(row.get("title") or "")) if tracker_kind(row, number) == "theme" else None
    if found is None:
        raise FoldError(f"#{number} is a per-parent tracker ({row.get('title')!r}), not a theme tracker: fold it "
                        f"with --source {number}, and --destination only to name the theme tracker the writer chooses")
    return found.group(1)


def resend(section: Section) -> str:
    """The source section rewritten by the hstack section writer; refused unless the findings and Source SHA come
    out identical (a section is moved verbatim, never edited)."""
    owner = _OWNER_RE.search(section.body)
    if owner is None:
        raise FoldError(f"the section of #{section.parent} (comment {section.index}) carries no `owner:` line")
    text = render_section(parent=section.parent, owner=owner.group(1).strip(), source_sha=section.source_sha,
                          medium_lines=findings_of(section.body).splitlines())
    if findings_of(text) != findings_of(section.body):
        raise FoldError(f"the section of #{section.parent} at {section.source_sha} does not re-render verbatim")
    return text


def _check_destination(
    run_gh: GhRunner, *, repo: str, destination: int, row: Mapping[str, object], permission_for: PermissionFor,
) -> None:
    """The destination must be an OPEN, unsealed, unlinked tracker of the theme (any of its N open trackers since the
    16 KB cap); room is not checked here: :func:`_place` sends a section that does not fit elsewhere."""
    bodies = dtt._comment_bodies(row, repo=repo, number=destination, run_gh=run_gh, permission_for=permission_for)
    if dtt.is_sealed(row, bodies):
        raise FoldError(f"destination #{destination} is closed, sealed or linked to a closing PR: it takes no section")


def _check_writer_choice(ahead: AppendPlan, *, theme: str, src: PerParentSource, destination: int) -> None:
    """A per-parent fold's ``--destination`` must be the tracker the writer's plan *ahead* posts the section on (or
    finds it on). It reads nothing more, so it runs before the theme lock; under the lock the writer refuses any
    other choice before it posts (``append_section``'s ``only``)."""
    chosen = ahead.chosen if ahead.recorded is None else ahead.recorded
    if chosen != destination:
        where = "a new tracker (none open has room)" if chosen is None else f"#{chosen}"
        raise FoldError(f"destination #{destination} is not the theme {theme} tracker the writer chooses for the "
                        f"section of #{src.parent} ({where}, under the 16 KB cap of open sections, {CAP_RULING}, "
                        "and the review scope of its open sections)")


def _refuse_closed_holder(run_gh: GhRunner, *, repo: str, theme: str, src: PerParentSource, text: str,
                          destination: int, permission_for: PermissionFor) -> None:
    """Under the theme lock: refuse a ``--destination`` the plan found holding the section already, unless it is still
    OPEN and still counts it. The writer reuses a closed holder; a named fold never prints a ledger line for one."""
    held = dtt._destination(run_gh, repo=repo, title=theme_title(theme), parent=src.parent, source_sha=src.source_sha,
                            section=text, permission_for=permission_for, numbers=[destination], held_search=False)
    if held != (destination, True):
        raise FoldError(f"destination #{destination} held the section of #{src.parent} and is no longer an open "
                        "tracker that counts it; nothing was posted")


@dataclass(frozen=True)
class PerParentFold:
    """How to fold one per-parent source: the base policy, the asserted theme, the owner fallback, the destination."""

    policy: TrackerPolicy
    source_theme: str | None = None
    owner: str | None = None
    destination: int | None = None


def per_parent_plan(run_gh: GhRunner, *, repo: str, source: int, row: Mapping[str, object],
                    how: PerParentFold) -> tuple[str, PerParentSource, str]:
    """``(theme, the source, its section text)``; refused before anything is posted unless the source is open and
    readable, the base runs theme mode, and ``--source-theme`` (when given) agrees with ``theme_of``."""
    if row.get("state") != "OPEN":
        raise FoldError(f"source #{source} is {row.get('state')}: only an open tracker is folded before its close")
    try:
        src = per_parent_source(source, str(row.get("title") or ""), _text(row.get("body"), source))
    except ThemeSectionError as exc:
        raise FoldError(f"{exc}; nothing was posted") from exc
    if how.policy.mode != "theme":
        raise FoldError(f"the base runs review.medium_trackers.mode {how.policy.mode}: there is no theme tracker to "
                        f"fold per-parent tracker #{source} into")
    theme = theme_of(dtt.changed_files(run_gh, repo=repo, parent=src.parent), how.policy)
    if how.source_theme is not None and how.source_theme != theme:
        raise FoldError(f"--source-theme {how.source_theme} disagrees with theme {theme}, which theme_of reads from "
                        f"#{src.parent}'s changed files under the base config; nothing was posted")
    owner = src.owner or how.owner
    if owner is None:
        raise FoldError(f"per-parent tracker #{source} carries no `owner:` line; pass --owner; nothing was posted")
    lines = src.findings.split("\n")
    text = render_section(parent=src.parent, owner=owner, source_sha=src.source_sha, medium_lines=lines)
    if findings_of(text) != src.findings:
        raise FoldError(f"the findings of per-parent tracker #{source} do not re-render verbatim; nothing was posted")
    return theme, src, text


def _text(value: object, number: int) -> str:
    if not isinstance(value, str):
        raise FoldError(f"source #{number}: gh answered {type(value).__name__} for its body, not a string")
    return value


def fold_per_parent(
    run_gh: GhRunner, *, repo: str, source: int, row: Mapping[str, object], how: PerParentFold,
    permission_for: PermissionFor, lock_root: Path = dtt.LOCK_ROOT,
) -> Moved:
    """Repost per-parent tracker *source* as one section of its theme tracker the canonical writer chooses (filed when
    none has room), under the theme lock; a rerun finds the section counted and posts nothing."""
    theme, src, text = per_parent_plan(run_gh, repo=repo, source=source, row=row, how=how)
    if how.destination is not None:
        dst = dtt._view(run_gh, repo=repo, number=how.destination)
        if dst.get("title") != theme_title(theme):
            raise FoldError(f"destination #{how.destination} is titled {dst.get('title')!r}, not the theme "
                            f"{theme} tracker per-parent tracker #{source} belongs to")
    ahead = dtt.plan_append(run_gh, repo=repo, theme=theme, parent=src.parent, source_sha=src.source_sha, section=text,
                            permission_for=permission_for)
    if how.destination is not None:
        _check_writer_choice(ahead, theme=theme, src=src, destination=how.destination)
    with dtt.theme_lock(repo, theme, root=lock_root):
        if how.destination is not None and ahead.recorded is not None:
            _refuse_closed_holder(run_gh, repo=repo, theme=theme, src=src, text=text, destination=how.destination,
                                  permission_for=permission_for)
        landed = dtt.append_section(run_gh, repo=repo, theme=theme, parent=src.parent, source_sha=src.source_sha,
                                    section=text, permission_for=permission_for, lock_root=lock_root, plan=ahead,
                                    only=how.destination)
        if not landed.posted:  # the writer reuses a counted section even past a close or a seal: no line for that
            held = dtt._view(run_gh, repo=repo, number=landed.number)
            _check_destination(run_gh, repo=repo, destination=landed.number, row=held, permission_for=permission_for)
    if how.destination is not None and landed.number != how.destination:
        raise FoldError(f"the section of #{src.parent} landed on #{landed.number}, not destination "
                        f"#{how.destination}; print no ledger line and rerun")
    return Moved(FoldLine(source, landed.number, src.parent, src.source_sha), landed.posted)


def plan(
    run_gh: GhRunner, *, repo: str, source: int, destination: int, permission_for: PermissionFor
) -> tuple[str, list[Section]]:
    """``(theme, the source's open sections)`` once every refusal above is checked."""
    if source == destination:
        raise FoldError(f"#{source} cannot be folded into itself")
    src, dst = dtt._view(run_gh, repo=repo, number=source), dtt._view(run_gh, repo=repo, number=destination)
    theme = _theme(src, source)
    if _theme(dst, destination) != theme:
        raise FoldError(f"#{source} is theme {theme} and #{destination} is theme {_theme(dst, destination)}: a fold "
                        "stays inside one theme")
    if src.get("state") != "OPEN":
        raise FoldError(f"source #{source} is {src.get('state')}: only an open tracker is folded before its close")
    rows = _rows(src, source)  # a partial's seal is void (OPERATOR RULING 2026-12-01; hstack#5756): read past it
    state = void_checked_section_state(rows, permission_for, run_gh=run_gh, repo=repo, tracker=source)
    _check_destination(run_gh, repo=repo, destination=destination, row=dst, permission_for=permission_for)
    return theme, list(state.open_sections)


def _rows(row: Mapping[str, object], number: int) -> list[Mapping[str, object]]:
    """The source's comment rows, refused whole when gh answered no list or any non-object row (never filtered)."""
    comments = row.get("comments")
    if not isinstance(comments, list):
        raise FoldError(f"source #{number}: gh answered {type(comments).__name__} for its comments, not a list")
    bad = [index for index, item in enumerate(comments) if not isinstance(item, dict)]
    if bad:
        raise FoldError(f"source #{number}: comment row(s) {bad} are not objects; nothing was posted")
    return comments


def _locked_texts(
    run_gh: GhRunner, *, repo: str, theme: str, source: int, destination: int, permission_for: PermissionFor,
) -> list[tuple[Section, str]]:
    """Under *theme*'s lock: each open section of *source* with its text to post (:func:`plan`, :func:`resend`).
    Refused when the source was retitled to another theme since the lock was chosen, or holds no open section."""
    current, sections = plan(run_gh, repo=repo, source=source, destination=destination, permission_for=permission_for)
    if current != theme:
        raise FoldError(f"source #{source} moved from theme {theme} to {current} while the fold waited for the lock; "
                        "nothing was posted, rerun the fold")
    if not sections:
        raise FoldError(f"source #{source} has no open section to fold into #{destination}: every counted section "
                        "already has a trusted done tick, so there is no ledger line to print and nothing was posted")
    return [(section, resend(section)) for section in sections]


def fold(
    run_gh: GhRunner, *, repo: str, source: int, destination: int, permission_for: PermissionFor,
    lock_root: Path = dtt.LOCK_ROOT,
) -> list[Moved]:
    """Move every open section of *source* onto the theme's trackers under the theme lock (*destination* while it has
    room, else another tracker with room, else a new one); one :class:`Moved` each, naming where it landed.

    Only the theme is read before the lock (it names the lock): every section and destination check runs under it, so
    a fold that waited never posts from a snapshot another writer changed meanwhile."""
    theme = _theme(dtt._view(run_gh, repo=repo, number=source), source)
    with dtt.theme_lock(repo, theme, root=lock_root):
        texts = _locked_texts(run_gh, repo=repo, theme=theme, source=source, destination=destination,
                              permission_for=permission_for)
        pending: dict[int, list[str]] = {}
        targets = [_place(run_gh, repo=repo, theme=theme, source=source, destination=destination, text=text,
                          section=section, permission_for=permission_for, pending=pending)
                   for section, text in texts]  # every section is placed before the first write: all or nothing
        precheck(run_gh, repo=repo, placed=[(s, t, n) for (s, t), n in zip(texts, targets)],
                 permission_for=permission_for)  # the fresh-read checks for every target, before the first write
        filed: dict[int, int] = {}
        placed: list[tuple[Section, str, int, bool]] = []
        for (section, text), target in zip(texts, targets):
            if target < 0 and target not in filed:
                filed[target] = dtk.create_tracker_issue(run_gh, repo=repo, title=theme_title(theme),
                                                         body=render_header(theme))
            real = filed.get(target, target)
            posted = _post(run_gh, repo=repo, destination=real, section=section, text=text,
                           permission_for=permission_for)
            placed.append((section, text, real, posted))
        for target in dict.fromkeys(number for _s, _t, number, _p in placed):
            _read_back(run_gh, repo=repo, destination=target, permission_for=permission_for,
                       moved=[(s, t) for s, t, number, _p in placed if number == target])
    return [Moved(FoldLine(source, target, s.parent, s.source_sha), was) for s, _t, target, was in placed]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/repo of both trackers")
    parser.add_argument("--source", required=True, type=int,
                        help="the theme tracker whose open sections move, or a per-parent tracker")
    parser.add_argument("--destination", type=int,
                        help="an open tracker of the theme (required for a theme source)")
    parser.add_argument("--source-theme", help="per-parent source: the expected theme; refused unless theme_of agrees")
    parser.add_argument("--owner", help="per-parent source: the owner when its body carries no `owner:` line")
    parser.add_argument("--base-ref", default="main", help="per-parent source: the branch whose .hstack.yaml is read")
    return parser


def _run(args: argparse.Namespace, run_gh: GhRunner, permission_for: PermissionFor,
         read_tracker_policy: Callable[[str], TrackerPolicy], lock_root: Path) -> list[Moved]:
    """Dispatch on the source's title: a per-parent tracker, else a theme tracker (``--destination`` required)."""
    row = dtt._view(run_gh, repo=args.repo, number=args.source)
    if tracker_kind(row, args.source) == "per-parent":
        how = PerParentFold(read_tracker_policy(args.base_ref), args.source_theme, args.owner, args.destination)
        return [fold_per_parent(run_gh, repo=args.repo, source=args.source, row=row, how=how,
                                permission_for=permission_for, lock_root=lock_root)]
    if args.destination is None:
        raise FoldError(f"#{args.source} is a theme tracker: pass --destination, an open tracker of its theme")
    return fold(run_gh, repo=args.repo, source=args.source, destination=args.destination,
                permission_for=permission_for, lock_root=lock_root)


def main(
    argv: Sequence[str] | None = None, *, run_gh: GhRunner = dtk._default_run_gh,
    permission_reader: Callable[[str], PermissionFor] = repo_permission, lock_root: Path = dtt.LOCK_ROOT,
    read_tracker_policy: Callable[[str], TrackerPolicy] = read_policy,
) -> int:
    """CLI: exit 0 with one ledger line per open section on stdout; 1 on any refusal (named on stderr)."""
    args = _parser().parse_args(argv)
    try:
        moved = _run(args, run_gh, permission_reader(args.repo), read_tracker_policy, lock_root)
    except (OSError, FoldError, ThemeSectionError, ThemeMapError, OrchestrateDeferError) as exc:
        print(f"deferral_theme_fold: {args.repo} #{args.source} -> #{args.destination}: {exc}", file=sys.stderr)
        return 1
    for item in moved:
        print(item.line.render())
    print(f"deferral_theme_fold: {len(moved)} open section(s) of #{args.source} moved "
          f"({sum(m.posted for m in moved)} posted now); the ledger PR carries the lines above and "
          f"`Closes #{args.source}`; an unsealed theme source is then sealed by python3 "
          f"scripts/check_deferral_duplicate.py --repo {args.repo} --resolving {args.source} --pr <a parent above> "
          "--head <its full SHA> --seal-pr <the ledger PR>", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
