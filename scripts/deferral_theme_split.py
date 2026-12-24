#!/usr/bin/env python3
"""Split one over-cap THEME deferral tracker into same-theme trackers of at most 16 KB of open sections.

OPERATOR RULING 2026-12-13 06:15 Paris (DECIDED on lose-it#18222, c7666578944, "Grade first, then split";
*"splitting would show the truth, do it"*), on top of the 16 KB cap (c7666382663, ``_deferral_theme_cap``). The
shapes and the seal-by-split proof live in ``_deferral_theme_split``; this is the command.

* Reads the tracker's OPEN sections (counted, no trusted done tick covering them) through the one writer check
  (``_theme_void_bodies.void_checked_section_state``, past a partial's void seal): an unreadable section, or one
  by an author who is not a writer, REFUSES the whole split, naming it. A tracker with a genuine seal is refused (its
  follow-up is in flight), as is one within the cap (nothing to split).
* Re-posts them IN ORDER, each as its moved text (``render_moved``: verbatim plus one ``Moved from`` line), filling
  a new tracker of the theme while its open sections stay within ``BODY_BYTE_LIMIT`` as comments (the append path's
  own measure) and as one follow-up's review material (``scope_fits``, two rounds of one parent included), then
  filing the next; one over a limit alone gets its own (see ``name_unreviewable``). Each post is read back, verbatim.
* Posts ONE ``Split into #a, #b`` comment on the old tracker, proves the seal-by-split rule on a fresh read
  (``split_problems``: every open section counted verbatim on the named trackers), and only then closes it.
* ``--dry-run`` prints the plan (which section goes to which tracker, and the bytes) and writes nothing.
* Idempotent: a move is keyed by the old tracker and the section (parent, Source SHA, moved text) and found on the
  theme's open trackers by its ``Moved from`` line, so a re-run after a partial run posts nothing twice and continues
  on the tracker that holds the last moved section while it has room. A closed, proven split reports and exits 0.
* Writes are spaced by ``--pause`` seconds (default 1, GitHub's guidance for content-creating calls); the run holds
  the theme lock (``deferral_theme_tracker.theme_lock``), as every theme writer does.

    PYTHONPATH=scripts python3 scripts/deferral_theme_split.py --repo <owner/repo> --tracker <N> --dry-run
    PYTHONPATH=scripts python3 scripts/deferral_theme_split.py --repo <owner/repo> --tracker <N>
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from _deferral_theme_cap import open_bytes, rows_state, section_bytes
from _deferral_theme_close import section_state
from _deferral_theme_sections import (
    BODY_BYTE_LIMIT,
    THEME_TITLE_RE,
    Section,
    ThemeSectionError,
    counted_sections,
    render_header,
)
from _deferral_theme_split import (
    chunks,
    moved_from,
    render_moved,
    render_split,
    split_marker,
    split_problems,
    split_targets,
)
from _own_pr_review_state_chain import repo_permission
from _theme_void_bodies import void_checked_section_state, void_trusted_bodies
from _tracker_commit_close import CommitCloseError, commit_closing_prs
from codex_own_pr import deferral_theme_tracker as dtt
from codex_own_pr import deferral_tracker_key as dtk
from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError
from codex_own_pr._theme_tracker_checks import has_room_to_split, name_unreviewable, scope_grouping

GhRunner = Callable[[Sequence[str]], str]
PermissionFor = Callable[[str], str]
#: The pause between two writes, in seconds: GitHub asks for one second between content-creating requests.
WRITE_PAUSE = 1.0


class SplitError(ValueError):
    """A split that must not run, or did not land; the message names the trackers."""


@dataclass
class Split:
    """One split run: the old tracker, its theme title, its open sections and their moved texts."""

    run_gh: GhRunner
    repo: str
    old: int
    permission_for: PermissionFor
    pause: Callable[[], None]
    title: str = ""
    moves: list[tuple[Section, str]] = field(default_factory=list)
    #: ``(parent, Source SHA, moved text)`` -> the open tracker already counting that move.
    landed: dict[tuple[int, str, str], int] = field(default_factory=dict)
    #: Open, empty trackers marked as this split's target (a run crashed after filing one): reused before filing.
    pending: list[int] = field(default_factory=list)

    def bodies(self, number: int) -> tuple[Mapping[str, object], list[str]]:
        """Tracker *number*'s row and its writer-checked comment bodies."""
        row = dtt._view(self.run_gh, repo=self.repo, number=number)
        return row, dtt._comment_bodies(row, repo=self.repo, number=number, run_gh=self.run_gh,
                                        permission_for=self.permission_for)

    def trusted(self, number: int) -> list[str]:
        """Tracker *number*'s bodies through the writer check, every done tick not by the watchdog blanked: the old
        tracker's open sections, which the seal-by-split proof requires on the named trackers."""
        row = dtt._view(self.run_gh, repo=self.repo, number=number)
        return void_trusted_bodies(_comment_rows(row, number), self.permission_for, run_gh=self.run_gh,
                                   repo=self.repo, tracker=number)

    def view(self, number: int) -> tuple[str, Sequence[str]]:
        """``(title, writer-checked bodies)`` of tracker *number*, as ``split_problems`` reads a named tracker."""
        row, bodies = self.bodies(number)
        return str(row.get("title") or ""), bodies


def _key(section: Section, text: str) -> tuple[int, str, str]:
    return section.parent, section.source_sha, text.replace("\r\n", "\n").strip()


def _comment_rows(row: Mapping[str, object], number: int) -> list[Mapping[str, object]]:
    comments = row.get("comments")
    if not isinstance(comments, list) or not all(isinstance(c, dict) for c in comments):
        raise SplitError(f"#{number}: gh answered no list of comment objects; nothing was posted")
    return comments


def load(split: Split) -> Mapping[str, object]:
    """Read the old tracker; fill *split*'s title and moves. Refused: not a theme tracker, sealed, within the cap, or
    any section that cannot be read or attributed to a writer (named)."""
    row = dtt._view(split.run_gh, repo=split.repo, number=split.old)
    split.title = str(row.get("title") or "")
    if THEME_TITLE_RE.match(split.title) is None:
        raise SplitError(f"#{split.old} is titled {split.title!r}: only a theme tracker is split")
    state = void_checked_section_state(_comment_rows(row, split.old), split.permission_for, run_gh=split.run_gh,
                                       repo=split.repo, tracker=split.old)  # a partial's seal is void
    if row.get("state") == "OPEN" and state.sealed_by is not None:
        raise SplitError(f"#{split.old} is sealed by #{state.sealed_by}: that follow-up closes it; nothing to split")
    links = row.get("closedByPullRequestsReferences")
    if row.get("state") == "OPEN" and links:
        prs = [link.get("number") for link in links if isinstance(link, dict)] if isinstance(links, list) else links
        raise SplitError(f"#{split.old} is linked to closing PR(s) {prs}: that follow-up closes it; nothing to split")
    split.moves = [(section, render_moved(section, split.old)) for section in state.open_sections]
    if row.get("state") == "OPEN":
        _refuse_unsplittable(split, open_bytes(state), len(state.open_sections))
    return row


def _refuse_unsplittable(split: Split, held: int, count: int) -> None:
    """Refuse an OPEN tracker a split cannot make smaller: within the cap, or holding ONE open section (it would only
    move whole to a new tracker as large as this one, again over the cap, forever). Whatever else the plan is, a split
    must strictly reduce the open bytes of every tracker it names, or refuse; nothing is posted."""
    if held <= BODY_BYTE_LIMIT:
        raise SplitError(f"#{split.old} holds {held} bytes of open sections, within the {BODY_BYTE_LIMIT}-byte cap: "
                         "nothing to split")
    if count < 2:
        raise SplitError(f"#{split.old} holds ONE open section ({held} bytes, over the {BODY_BYTE_LIMIT}-byte cap): it "
                         "is a tracker of its own already and a split would only move it whole to a new tracker as "
                         "large as this one; nothing to split, nothing was posted")
    sizes = [section_bytes(text) for _s, text in split.moves]
    biggest = max(sum(sizes[i] for i in group) for group in chunks(sizes, held=-1, limit=BODY_BYTE_LIMIT))
    if biggest >= sum(sizes):
        raise SplitError(f"#{split.old}: a split would leave a tracker with all {sum(sizes)} bytes of its open "
                         "sections, so it reduces nothing; nothing was posted")


def find_landed(split: Split) -> list[int]:
    """Fill ``split.landed`` from the theme's open trackers (their ``Moved from #<old>`` sections); a moved copy that
    differs from the moved text refuses. The trackers a ``Split into`` comment names are read too, the old tracker
    open or closed: a run can crash between that comment and the close, and a named tracker a PR closed meanwhile
    keeps its moves (never posted twice). Returns the trackers read."""
    texts = {(s.parent, s.source_sha): text for s, text in split.moves}
    numbers = [n for n in dtt.open_numbers(split.run_gh, repo=split.repo, title=split.title) if n != split.old]
    named = split_targets(split.bodies(split.old)[1]) or ()
    numbers += [n for n in named if n != split.old and n not in numbers]
    for number in numbers:
        row, bodies = split.bodies(number)
        if row.get("title") != split.title or not _live(split, row, number):
            continue
        here = counted_sections(bodies)[0]
        marked = split_marker(split.old) in str(row.get("body") or "").split("\n")
        if marked and not here and not dtt.is_sealed(row, bodies):
            split.pending.append(number)
        for counted in here:
            source = moved_from(counted.body)
            if source != (split.old, counted.parent) or (counted.parent, counted.source_sha) not in texts:
                continue
            expected = texts[(counted.parent, counted.source_sha)]
            if _key(counted, counted.body) != _key(counted, expected):
                raise SplitError(f"#{number} holds a moved section of #{counted.parent} at {counted.source_sha[:12]} "
                                 f"from #{split.old} whose text differs from the source; nothing was posted")
            split.landed.setdefault(_key(counted, expected), number)
    return numbers


def _live(split: Split, row: Mapping[str, object], number: int) -> bool:
    """Whether tracker *number* still stands as a home for moved sections: OPEN, linked to a closing PR, or closed by
    a merged PR's closing COMMIT (the shared ``_tracker_commit_close`` reading the watchdog's ``_discharged`` uses, so
    a target closed through a commit message is never skipped and its section re-posted). A hand close is not live."""
    if row.get("state") == "OPEN" or row.get("closedByPullRequestsReferences"):
        return True
    try:
        return bool(commit_closing_prs(split.run_gh, repo=split.repo, issue_number=number))
    except CommitCloseError as exc:
        raise SplitError(f"#{number}: its closing commit cannot be read: {exc}") from exc


def _last_target(split: Split) -> int | None:
    """The tracker holding the last section (in order) already moved: a re-run continues on it while it has room."""
    found = [split.landed[_key(s, t)] for s, t in split.moves if _key(s, t) in split.landed]
    return found[-1] if found else None


def plan_lines(split: Split) -> list[str]:
    """The dry run: each section to move, the tracker it goes to (an existing number or ``new-<k>``), the bytes."""
    todo = [(s, t) for s, t in split.moves if _key(s, t) not in split.landed]
    current, held, bodies, state = _last_target(split), -1, list[str](), section_state([], tracker=split.old)
    if current is not None:
        row, found = split.bodies(current)
        if not dtt.is_sealed(row, found):
            bodies, state = found, rows_state(_comment_rows(row, current), found, tracker=current)
            held = open_bytes(state)
    lines = [f"#{split.old}: {len(split.moves)} open section(s), {sum(section_bytes(t) for _s, t in split.moves)} "
             f"bytes moved; {len(split.moves) - len(todo)} already moved"]
    groups = chunks([section_bytes(t) for _s, t in todo], held=held, limit=BODY_BYTE_LIMIT,
                    fits=scope_grouping(state, bodies, [t for _s, t in todo]))
    pending, created = iter(split.pending), 0
    for k, group in enumerate(groups):
        if not group:
            continue
        reuse = current if k == 0 and held >= 0 else next(pending, None)
        created += reuse is None
        name = f"#{reuse}" if reuse is not None else f"new-{created}"
        size = sum(section_bytes(todo[i][1]) for i in group)
        lines.append(f"tracker {name}: {len(group)} section(s), {size} bytes: "
                     + ", ".join(f"#{todo[i][0].parent}@{todo[i][0].source_sha[:8]}" for i in group))
    return lines


def _room(split: Split, number: int | None, text: str) -> bool:
    if number is None:
        return False
    row, bodies = split.bodies(number)
    return not dtt.is_sealed(row, bodies) and has_room_to_split(row, bodies, number, text)


def _new_target(split: Split) -> int:
    """A marked empty tracker a crashed run filed, else a newly filed one whose body carries ``split_marker``, so a
    crash before its first section leaves nothing the re-run cannot find."""
    if split.pending:
        return split.pending.pop(0)
    split.pause()
    theme = THEME_TITLE_RE.match(split.title)
    assert theme is not None  # load() refused any other title
    body = f"{render_header(theme.group(1)).rstrip()}\n\n{split_marker(split.old)}\n"
    return dtk.create_tracker_issue(split.run_gh, repo=split.repo, title=split.title, body=body)


def post_move(split: Split, section: Section, text: str, current: int | None) -> int:
    """Post one moved section on *current* while it has room, else on a newly filed tracker; read it back."""
    target = current if _room(split, current, text) else None
    if target is None:
        target = _new_target(split)
    split.pause()
    split.run_gh(["issue", "comment", str(target), "--repo", split.repo, "--body", text])
    if _key(section, text) not in {_key(s, s.body) for s in counted_sections(split.bodies(target)[1])[0]}:
        raise SplitError(f"the moved section of #{section.parent} at {section.source_sha[:12]} does not count "
                         f"verbatim on #{target}; re-run (a counted move is never posted twice)")
    split.landed[_key(section, text)] = target
    return target


def close_old(split: Split, *, already_closed: bool = False) -> list[int]:
    """Post the ``Split into`` comment (unless the last one names these trackers already), prove seal-by-split on a
    fresh read, then close (a tracker already closed by its split is only repaired, never reopened or closed again)."""
    targets = list(dict.fromkeys(split.landed[_key(s, t)] for s, t in split.moves))
    posted = split_targets(split.bodies(split.old)[1])
    if posted is None or list(posted) != targets:
        split.pause()
        split.run_gh(["issue", "comment", str(split.old), "--repo", split.repo, "--body", render_split(targets)])
    problems = split_problems(split.old, split.title, split.trusted(split.old), split.view)
    if problems:
        status = "remains CLOSED after the repair" if already_closed else "is NOT closed"
        raise SplitError(f"#{split.old} {status}, seal-by-split is not proven: " + "; ".join(problems))
    if already_closed:
        return targets
    split.pause()
    split.run_gh(["issue", "close", str(split.old), "--repo", split.repo, "--reason", "not planned"])
    return targets


def _post_all(split: Split) -> int:
    """Post every move not yet landed, in order; the number posted."""
    current, posted = _last_target(split), 0
    for section, text in split.moves:
        if _key(section, text) in split.landed:
            continue
        current, posted = post_move(split, section, text, current), posted + 1
    return posted


def run_split(split: Split, *, dry_run: bool, lock_root: Path = dtt.LOCK_ROOT) -> dict[str, object]:
    """The whole split of ``split.old`` (or its plan), as a JSON-ready summary. A CLOSED tracker that carries a
    ``Split into`` comment but is not proven (a move lost) is REPAIRED: the missing moves are re-posted on a marked
    open tracker and the proof re-read; it is never reopened. A closed tracker with no split comment refuses."""
    row = load(split)
    closed = row.get("state") != "OPEN"
    if closed:
        problems = split_problems(split.old, split.title, split.trusted(split.old), split.view)
        if not problems and _moves_live(split):
            return {"tracker": split.old, "targets": list(split_targets(split.bodies(split.old)[1]) or ()),
                    "posted": 0, "closed": True, "already": True}
        if split_targets(split.bodies(split.old)[1]) is None:
            raise SplitError(f"#{split.old} is {row.get('state')} and not proven split: " + "; ".join(problems))
    theme = THEME_TITLE_RE.match(split.title)
    assert theme is not None  # load() refused any other title
    with dtt.theme_lock(split.repo, theme.group(1), root=lock_root):
        find_landed(split)
        name_unreviewable(split.moves, where=f"#{split.old}")
        if dry_run:
            return {"tracker": split.old, "plan": plan_lines(split), "posted": 0, "closed": closed}
        posted = _post_all(split)
        targets = close_old(split, already_closed=closed)
    return {"tracker": split.old, "targets": targets, "posted": posted, "closed": True}


def _moves_live(split: Split) -> bool:
    """Whether every open section of the closed old tracker sits on a LIVE named target (the rule of
    :func:`_holds_live`, the watchdog's own predicate): a destination closed by hand fails it, and the run repairs
    instead of reporting done. Each target is read, and judged live, ONCE for all the sections: a read per section
    spent GitHub calls that grew with sections times targets (WealthVibeManager#181)."""
    targets = split_targets(split.bodies(split.old)[1]) or ()
    read = functools.cache(split.bodies)
    held = functools.cache(lambda target: {_key(s, s.body) for s in counted_sections(read(target)[1])[0]})
    live = functools.cache(lambda target: _live(split, read(target)[0], target))
    return all(any(_key(s, text) in held(target) and live(target) for target in targets) for s, text in split.moves)


def split_discharges(run_gh: GhRunner, *, repo: str, number: int, row: Mapping[str, object], parent: int,
                     source_sha: str, permission_for: PermissionFor) -> bool:
    """Seal-by-split, for a reader of a CLOSED theme tracker *row* (the Medium Defer Watchdog's recovery): ``True``
    only when its ``Split into`` comment holds, every open section is counted verbatim on the named trackers
    (``split_problems``), and the moved section of parent #*parent* at *source_sha* (never another round of the
    parent) sits on one that is OPEN or closed by a PR, by link or by its closing commit (a moved section closed by
    hand is judged on its own tracker, never hidden behind the split). A row with no ``Split into``
    comment (the caller has read its comment list already) reads ``False`` with no call; an unreadable read refuses."""
    comments = row.get("comments")
    texts = [str(c.get("body") or "") for c in comments if isinstance(c, dict)] if isinstance(comments, list) else []
    if row.get("state") != "CLOSED" or split_targets(texts) is None:
        return False
    split = Split(run_gh, repo, number, permission_for, lambda: None, title=str(row.get("title") or ""))
    try:
        bodies = void_trusted_bodies(_comment_rows(row, number), permission_for, run_gh=run_gh, repo=repo,
                                     tracker=number)
        targets = split_targets(bodies)
        if targets is None or split_problems(number, split.title, bodies, split.view):
            return False
        open_here = [s for s in section_state(bodies, tracker=number).open_sections
                     if s.parent == parent and s.source_sha == source_sha]
        return bool(open_here) and any(_holds_live(split, target, open_here[-1]) for target in targets)
    except (SplitError, ThemeSectionError) as exc:
        raise OrchestrateDeferError(f"theme tracker #{number}: its split cannot be read: {exc}") from exc


def _holds_live(split: Split, target: int, section: Section) -> bool:
    """Whether *target* counts *section* (parent AND Source SHA) moved off ``split.old`` verbatim and is OPEN or
    closed by a PR."""
    row, bodies = split.bodies(target)
    expected = _key(section, render_moved(section, split.old))
    held = any(_key(s, s.body) == expected for s in counted_sections(bodies)[0])
    return held and _live(split, row, target)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/repo of the tracker")
    parser.add_argument("--tracker", required=True, type=int, help="the over-cap theme tracker to split")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and write nothing")
    parser.add_argument("--pause", type=float, default=WRITE_PAUSE, help="seconds between two writes (default 1)")
    return parser


def main(
    argv: Sequence[str] | None = None, *, run_gh: GhRunner = dtk._default_run_gh,
    permission_reader: Callable[[str], PermissionFor] = repo_permission, lock_root: Path = dtt.LOCK_ROOT,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """CLI: exit 0 with the summary JSON (the plan under ``--dry-run``); 1 on any refusal, named on stderr."""
    args = _parser().parse_args(argv)
    split = Split(run_gh, args.repo, args.tracker, permission_reader(args.repo), lambda: sleep(args.pause))
    try:
        summary = run_split(split, dry_run=args.dry_run, lock_root=lock_root)
    except (OSError, SplitError, ThemeSectionError, OrchestrateDeferError) as exc:
        print(f"deferral_theme_split: {args.repo} #{args.tracker}: {exc}", file=sys.stderr)
        return 1
    plan = summary.get("plan")
    for line in plan if isinstance(plan, list) else []:
        print(line)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
