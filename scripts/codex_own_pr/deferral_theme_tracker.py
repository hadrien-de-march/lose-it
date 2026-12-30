"""Append a parent's deferred MEDIUMs to its THEME tracker (theme-medium-trackers PR 1).

QTP DECIDED #18222 c7273961784 + c7273970531: under ``review.medium_trackers.mode: theme`` a MEDIUM-deferred merge
posts one section COMMENT on an open, unsealed ``Deferred MEDIUM findings, theme <theme>`` tracker. The format lives
in ``_deferral_theme_sections``, the theme map in ``_deferral_theme_map``; ``docs/plans/theme-medium-trackers.md``.

Lifecycle (OPERATOR RULING 2026-12-01, DECIDED on hadrien-de-march/QuantTradingPoule#18222, hstack#5572): a tracker
closes when its follow-up merges, and none opens while no new deferral needs one. A tracker is
filed only when no OPEN one can take the section; the follow-up naming it with ``Fixes #N`` closes it once
(``_deferral_theme_close``); a CLOSED tracker never takes, blocks or dedupes a later deferral, and nothing here
reopens an issue. Why comments: concurrent deferrals never lose a section (a body edit cannot be compare-and-swapped).
A local lock on (repo, theme) serialises the choice and the filing on one host.

The 16 KB cap (OPERATOR RULING 2026-12-13, DECIDED on QuantTradingPoule#18222, c7666382663; ``_deferral_theme_cap``)
supersedes the one-open-tracker-per-theme rule of any size (hstack#5669, hstack#5594; DECIDED c7301654304): a
section joins the NEWEST open, unsealed tracker whose open sections plus it stay within ``BODY_BYTE_LIMIT``, as comments
and as one review's material (``scope_fits``), else a new one is filed; one over the limit alone is its own tracker (the
review limit still refuses a section whose OWN review material exceeds it, and a parent scope that would). A tracker
already past the cap takes no new section; only ``deferral_theme_split.py`` splits it (DECIDED c7666578944).
Any closing link counts as a seal (``link_seals``): the trackers of a theme seal in any order (founders' decision,
2026-12-22, hstack#5728). Open trackers come from REST (:func:`open_numbers`), never the search index (hstack#5721).

Bounded reads (hstack#6659): the pick reads past sealed trackers until ``PICK_READS`` full ones or ``PICK_LISTED`` in
all; ONE read of the parent's timeline finds a posted round; :func:`plan_append` reads before the lock, the locked pass
re-reads only its choice, or a bounded list once a tracker was filed since (``lock_candidates``).
After the post, :func:`run` ticks the earlier sections it supersedes (``_theme_supersede``, medium-followups row 2).

Every post is read back: the section must be COUNTED (before any seal, with this Source SHA) on the tracker the
caller cross-links; one SEEN after a seal, or on a tracker closed or linked to a closing PR meanwhile, is
retried on another tracker, ``MAX_ATTEMPTS`` times; one no read shows is refused, never re-posted, and a re-run on
this host reads that tracker before any post (``PostRecord``). A round counted on ANY tracker of the title is not
posted twice and must record the same findings (hstack#5481).

CLI (``PYTHONPATH=scripts python3 -m codex_own_pr.deferral_theme_tracker``) prints ``{"number": N, "created": bool,
"theme": "<theme>", "posted": bool}``; exit 3: ``per_parent`` mode at the base (file with ``deferral_tracker_key``).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from _deferral_theme_map import ThemeMapError, TrackerPolicy, read_policy, theme_of
from _deferral_theme_sections import (
    ThemeSectionError,
    counted_sections,
    render_header,
    render_section,
    theme_title,
)
from _deferral_theme_sections import (
    parent_section as parent_section,  # re-export: the daemon (_daemon_defer_bodies) and tests read it here
)
from _own_pr_review_state_chain import repo_permission
from _own_pr_review_state_manifest import BODY_BYTE_LIMIT, ManifestError
from _theme_void_bodies import void_checked_bodies

from codex_own_pr import deferral_tracker_key as dtk
from codex_own_pr._closing_refs_row import view_issue_with_closing_refs
from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError
from codex_own_pr._theme_description_fixed import checked_lines as checked_lines  # re-export: the other writers
from codex_own_pr._theme_supersede import supersede_after_append
from codex_own_pr._theme_tracker_checks import LOCK_ROOT, PostRecord, ThemeResolution, changed_files, shown, theme_lock
from codex_own_pr._theme_tracker_checks import argument_parser as _parser
from codex_own_pr._theme_tracker_checks import counted_round as _counted
from codex_own_pr._theme_tracker_checks import has_room as _has_room
from codex_own_pr._theme_tracker_checks import is_sealed as is_sealed  # re-export: the split and fold tools
from codex_own_pr._theme_tracker_checks import prove_parent_scope as _prove_parent_scope
from codex_own_pr._theme_tracker_checks import prove_readable as _prove_readable
from codex_own_pr._theme_tracker_checks import reuse_counted_round as reuse_counted_round  # re-export: the re-stamp
from codex_own_pr._theme_tracker_checks import take as _take
from codex_own_pr._theme_tracker_pick import (
    PICK_LISTED,
    PICK_READS,
    REPICK,
    AppendPlan,
    FiledRecord,
    closed_to_sections,
    holder_numbers,
    lock_candidates,
    refuse_other_choice,
    refuse_unread,
)
from codex_own_pr._theme_tracker_pick import open_numbers as open_numbers  # re-export: the split and fold tools

GhRunner = Callable[[Sequence[str]], str]
#: ``login`` -> that author's permission on the tracker's repository (``repo_permission(repo)``).
PermissionFor = Callable[[str], str]

#: Posts retried when a seal lands before the section; more means something keeps sealing.
MAX_ATTEMPTS = 3


def _view(run_gh: GhRunner, *, repo: str, number: int) -> Mapping[str, object]:
    return view_issue_with_closing_refs(run_gh, repo=repo, number=number)


def _comment_bodies(
    row: Mapping[str, object], *, repo: str, number: int, run_gh: GhRunner, permission_for: PermissionFor | None = None
) -> list[str]:
    """The comment bodies in posting order, writer-checked (*permission_for*, else ``repo_permission(repo)``) up to
    the first seal NOT void: a partial's void seal (*run_gh* reads it) is blanked (``_theme_void_bodies``, #25379)."""
    comments = row.get("comments")
    if not isinstance(comments, list) or not all(isinstance(c, dict) for c in comments):
        raise OrchestrateDeferError(f"gh issue view {repo}#{number} returned no comment list: {comments!r:.160}")
    try:
        return void_checked_bodies(comments, permission_for or repo_permission(repo), run_gh=run_gh, repo=repo,
                                   tracker=number)
    except (ThemeSectionError, ManifestError) as exc:
        raise OrchestrateDeferError(f"theme tracker {repo}#{number}: {exc}") from exc


def _destination(
    run_gh: GhRunner, *, repo: str, title: str, parent: int, source_sha: str, section: str,
    permission_for: PermissionFor, numbers: Sequence[int] | None = None, held_search: bool = True,
    reads: dict[int, Mapping[str, object]] | None = None, retry: bool = False,
) -> tuple[int, bool] | None:
    """The OPEN tracker (labelled) holding this round already (``True``), else the NEWEST open, unsealed one with room
    for it under the cap (``_has_room``); ``None`` files one, after ``PICK_READS`` full trackers or ``PICK_LISTED`` read
    in all (hstack#6659); a sealed one never counts as full. A round held on an older open tracker is found by ONE
    timeline read (*held_search*; the append path made it already); the chosen one must read as one manifest (#5519).
    *numbers* is a listing made already, *reads* rows read."""
    listed = sorted(open_numbers(run_gh, repo=repo, title=title) if numbers is None else numbers, reverse=True)
    held = [n for n in holder_numbers(run_gh, repo=repo, title=title, parent=parent) if n in listed] \
        if held_search else []
    pick = _Pick(run_gh, repo=repo, title=title, parent=parent, source_sha=source_sha, section=section,
                 permission_for=permission_for, retry=retry)
    full = 0
    for number in [*held, *(n for n in listed[:PICK_LISTED] if n not in held)]:
        row = (reads or {}).pop(number, None) or _view(run_gh, repo=repo, number=number)
        state, bodies = pick.verdict(number, row)
        if state in ("held", "room"):
            return pick.take(number, row, state, bodies)
        full += state == "full" and number not in held
        if full == PICK_READS:
            break
    return None


@dataclass(frozen=True)
class _Pick:
    """One round's tracker choice: what a tracker read means for it (:meth:`verdict`) and taking one (:meth:`taken`)."""

    run_gh: GhRunner
    repo: str
    title: str
    parent: int
    source_sha: str
    section: str
    permission_for: PermissionFor
    retry: bool = False  #: a post of this append did not count: a tracker a closing link took never holds it
    only: int | None = None  #: the one tracker the caller takes: any other choice refuses before a write

    def verdict(self, number: int, row: Mapping[str, object]) -> tuple[str, list[str]]:
        """Tracker *number* for this round, with its writer-checked bodies: ``skip`` (retitled, closed or sealed by a
        closing link), ``held`` (counts it; linked but OPEN too, unless *retry*), ``sealed``, ``room``, ``full``."""
        if row.get("title") != self.title:
            return "skip", []
        bodies = _comment_bodies(row, repo=self.repo, number=number, run_gh=self.run_gh,
                                 permission_for=self.permission_for)
        closed = closed_to_sections(repo=self.repo, number=number, row=row)
        if (not closed or (row.get("state") == "OPEN" and not self.retry)) and _counted(
                bodies, parent=self.parent, source_sha=self.source_sha, tracker=number, expected=self.section):
            return "held", bodies
        if closed:
            return "skip", bodies
        if counted_sections(bodies)[1] is not None:
            return "sealed", bodies
        return ("room" if _has_room(row, bodies, number, self.section) else "full"), bodies

    def taken(self, number: int, row: Mapping[str, object], *, held_only: bool = False) -> tuple[int, bool] | None:
        """Tracker *number* taken (``_take``) when it holds the round or (not *held_only*) has room, else ``None``."""
        state, bodies = self.verdict(number, row)
        return None if state != "held" and (held_only or state != "room") else self.take(number, row, state, bodies)

    def take(self, number: int, row: Mapping[str, object], state: str, bodies: list[str]) -> tuple[int, bool]:
        """Tracker *number*, ``held`` or with ``room`` by its :meth:`verdict`, taken for this round."""
        return _take(self.run_gh, repo=self.repo, number=number, row=row, bodies=bodies, parent=self.parent,
                     added=None if state == "held" else self.section)


def _locked_destination(
    run_gh: GhRunner, *, repo: str, title: str, parent: int, source_sha: str, section: str,
    permission_for: PermissionFor, plan: AppendPlan,
) -> tuple[int, bool] | None:
    """Under the theme lock: ONE listing, then the *plan*'s choice re-read alone while no newer tracker was filed
    since the plan (hstack#6659). Else the ``lock_candidates`` are first asked whether they HOLD the round, which a
    roomy newer one never hides (hstack#6660); with some left unread it refuses, else it picks again."""
    numbers = open_numbers(run_gh, repo=repo, title=title)
    if plan.chosen is None and max(numbers, default=None) == plan.newest:
        return None
    pick = _Pick(run_gh, repo=repo, title=title, parent=parent, source_sha=source_sha, section=section,
                 permission_for=permission_for, retry=plan is REPICK)
    asked, unread = lock_candidates(run_gh, repo=repo, title=title, parent=parent, numbers=numbers, plan=plan)
    since = any(plan.newest is None or n > plan.newest for n in numbers)
    reads: dict[int, Mapping[str, object]] = {}
    for number in asked:
        reads[number] = _view(run_gh, repo=repo, number=number)
        found = pick.taken(number, reads[number], held_only=since)
        if found is not None:
            return found
    refuse_unread(unread, repo=repo, title=title, parent=parent)
    return _destination(run_gh, repo=repo, title=title, parent=parent, source_sha=source_sha, section=section,
                        permission_for=permission_for, numbers=numbers, held_search=False, reads=reads,
                        retry=plan is REPICK)


def recorded_tracker(
    run_gh: GhRunner, *, repo: str, title: str, parent: int, source_sha: str, section: str,
    permission_for: PermissionFor, open_only: bool = False, holder_limit: int | None = None,
) -> int | None:
    """The newest exact-title tracker, OPEN or CLOSED, sealed or not, that already COUNTS this round's section.

    A retry after a failed cross-link must reuse that section even when a follow-up sealed or closed the tracker
    since: skipping a sealed tracker before this check filed the round twice (QTP #23018, hstack#5481).
    ``open_only`` reuses an OPEN tracker only: a recovery that proved the closed section undischarged lands the round
    on an open tracker, never the closed one again (hstack#5712, from QTP #23225 and hstack#5572). Only the trackers
    ONE read of the parent's timeline names as holding a section of this parent are read (``holder_numbers``), never
    every tracker of the title (hstack#6659); the newest-first pick re-reads its choice, which covers a round whose
    reference GitHub has not recorded yet on that tracker. *holder_limit* bounds them (:func:`refuse_unread`)."""
    holders = holder_numbers(run_gh, repo=repo, title=title, parent=parent)
    for number in holders[:holder_limit]:
        row = _view(run_gh, repo=repo, number=number)
        if row.get("title") != title or (open_only and row.get("state") != "OPEN"):
            continue
        bodies = _comment_bodies(row, repo=repo, number=number, run_gh=run_gh, permission_for=permission_for)
        if reuse_counted_round(run_gh, repo=repo, number=number, row=row, bodies=bodies, parent=parent,
                               source_sha=source_sha, section=section):
            return number
    refuse_unread(len(holders) - (holder_limit or len(holders)), repo=repo, title=title, parent=parent)
    return None


def plan_append(
    run_gh: GhRunner, *, repo: str, theme: str, parent: int, source_sha: str, section: str,
    permission_for: PermissionFor | None = None, open_only: bool = False, under_lock: bool = False,
) -> AppendPlan:
    """Every read of an append but the re-read of its chosen tracker, made BEFORE the theme lock (hstack#6659): the
    round already counted under the title (:func:`recorded_tracker`, one timeline read), else the newest-first pick
    (:func:`_destination`) and the newest open tracker listed, which :func:`append_section` re-checks under the lock.
    *under_lock*: made under the lock after all (:func:`append_section`), its holder reads are bounded."""
    title = theme_title(theme)
    permission_for = permission_for or repo_permission(repo)
    _prove_readable([section], where=f"the section for parent #{parent}, alone,", limit=BODY_BYTE_LIMIT)
    recorded = recorded_tracker(run_gh, repo=repo, title=title, parent=parent, source_sha=source_sha,
                                section=section, permission_for=permission_for, open_only=open_only,
                                holder_limit=PICK_READS if under_lock else None)
    if recorded is not None:
        return AppendPlan(recorded=recorded, chosen=None, newest=None)
    numbers = open_numbers(run_gh, repo=repo, title=title)
    found = _destination(run_gh, repo=repo, title=title, parent=parent, source_sha=source_sha, section=section,
                         permission_for=permission_for, numbers=numbers, held_search=False)
    if found is not None and found[1]:
        return AppendPlan(recorded=found[0], chosen=None, newest=None)
    return AppendPlan(recorded=None, chosen=None if found is None else found[0], newest=max(numbers, default=None))


def append_section(
    run_gh: GhRunner, *, repo: str, theme: str, parent: int, source_sha: str, section: str,
    permission_for: PermissionFor | None = None, open_only: bool = False, plan: AppendPlan | None = None,
    lock_root: Path | None = None, only: int | None = None,
) -> ThemeResolution:
    """Post ``section`` on the theme's newest open unsealed tracker with room for it (filed if none) and prove it
    counts there, readable; every tracker read is writer-checked with *permission_for* (else
    ``repo_permission(repo)``, one per append). A round already counted anywhere under the title is reused, or
    with ``open_only`` only on an OPEN tracker (:func:`recorded_tracker`). *plan* is :func:`plan_append`'s, made
    before the caller took the theme lock: only its chosen tracker is re-read here. Without one, it is made here.
    *lock_root* is the root of the caller's theme lock (default :data:`LOCK_ROOT`), where the post is recorded.
    *only* is the one tracker the caller takes: another choice refuses before anything is filed or posted."""
    permission_for = permission_for or repo_permission(repo)
    pick = _Pick(run_gh, repo=repo, title=theme_title(theme), parent=parent, source_sha=source_sha, section=section,
                 permission_for=permission_for, only=only)
    record = PostRecord.of(lock_root or LOCK_ROOT, repo=repo, theme=theme, parent=parent, sha=source_sha)
    fresh = plan is None  # made under the caller's lock: its choice stands without a re-read
    if plan is None:
        plan = plan_append(run_gh, repo=repo, theme=theme, parent=parent, source_sha=source_sha, section=section,
                           permission_for=permission_for, open_only=open_only, under_lock=True)
    held, plan = _held_round(pick, record, plan=plan, open_only=open_only)
    if held is not None:
        return ThemeResolution(number=held, created=False, theme=theme, posted=False)
    for _attempt in range(MAX_ATTEMPTS):
        number, how = _tracker_for_round(pick, record.path.parent, theme=theme, plan=plan, fresh=fresh)
        if how == "held":  # another host posted this round since the plan
            return ThemeResolution(number=number, created=False, theme=theme, posted=False)
        run_gh(["issue", "comment", str(number), "--repo", repo, "--body", section])
        record.write(number)
        if record.settle(number, lambda: _counted_after_post(pick, number)):
            return ThemeResolution(number=number, created=how == "filed", theme=theme, posted=True)
        plan = REPICK
    raise OrchestrateDeferError(
        f"the section for parent #{parent} (Source SHA {source_sha[:12]}) did not count on any '{pick.title}' tracker "
        f"after {MAX_ATTEMPTS} posts (each tracker was sealed, closed or linked to a closing PR before it landed); "
        "cross-link nothing and re-run")


def _tracker_for_round(pick: _Pick, root: Path, *, theme: str, plan: AppendPlan, fresh: bool) -> tuple[int, str]:
    """This attempt's tracker and how it was found: ``held`` (it counts the round already), ``open`` or ``filed``. A
    *fresh* plan's choice stands as read; any other, and :data:`REPICK` always, is re-checked under the lock
    (:func:`_locked_destination`). None is filed before this host's last one (``FiledRecord``) was read."""
    stands, last = fresh and plan is not REPICK, FiledRecord.of(root, repo=pick.repo, theme=theme)
    found = (None if plan.chosen is None else (plan.chosen, False)) if stands else _locked_destination(
        pick.run_gh, repo=pick.repo, title=pick.title, parent=pick.parent, source_sha=pick.source_sha,
        section=pick.section, permission_for=pick.permission_for, plan=plan)
    if found is None and (number := last.number()) is not None and pick.only in (None, number):
        found = replace(pick, retry=plan is REPICK).taken(number, _view(pick.run_gh, repo=pick.repo, number=number))
    refuse_other_choice(pick.only, None if found is None else found[0], repo=pick.repo, parent=pick.parent)
    if found is None:
        return last.write(dtk.create_tracker_issue(pick.run_gh, repo=pick.repo, title=pick.title,
                                                   body=render_header(theme))), "filed"
    return found[0], "held" if found[1] else "open"


def _held_round(pick: _Pick, record: PostRecord, *, plan: AppendPlan, open_only: bool) -> tuple[int | None, AppendPlan]:
    """The tracker already holding this round, with the plan to go on with: the *plan*'s, else the one an earlier run
    posted to (*record*), unseen until now or counted a short time ago, which is read before any post."""
    pending = record.pending()
    if plan.recorded is not None:
        if pending == plan.recorded:
            record.write(plan.recorded, counted=True)
        return plan.recorded, plan
    if pending is None:
        return None, plan
    counted = record.settle(pending, lambda: _counted_after_post(pick, pending, reuse_open_only=open_only))
    return (pending if counted else None), REPICK


def _counted_after_post(pick: _Pick, number: int, *, reuse_open_only: bool | None = None) -> bool | None:
    """One read-back of a post: ``False`` (retry on another tracker) when it was closed or linked to a closing PR
    (QTP #23009) or shows the section after a seal; ``None`` when it does not show the post at all. For an
    earlier run's post, *reuse_open_only* is the append's ``open_only``: a round counted there is reused as
    :func:`recorded_tracker` reuses it, on a tracker sealed or closed since too unless only an open one will do."""
    run_gh, repo, parent, sha = pick.run_gh, pick.repo, pick.parent, pick.source_sha
    row = _view(run_gh, repo=repo, number=number)
    after = _comment_bodies(row, repo=repo, number=number, run_gh=run_gh, permission_for=pick.permission_for)
    if reuse_open_only is not None and (row.get("state") == "OPEN" or not reuse_open_only) and reuse_counted_round(
            run_gh, repo=repo, number=number, row=row, bodies=after, parent=parent, source_sha=sha,
            section=pick.section):
        return True
    if closed_to_sections(repo=repo, number=number, row=row):
        return False
    if not _counted(after, parent=parent, source_sha=sha, tracker=number, expected=pick.section):
        return False if shown(after, pick.section) else None
    _prove_readable(after, where=f"theme tracker {repo}#{number}, holding the section just posted,")
    _prove_parent_scope(after, parent=parent, where=f"{repo}#{number} (a concurrent round of the parent landed)")
    return True


def run(
    args: argparse.Namespace, *, run_gh: GhRunner, policy: TrackerPolicy, lock_root: Path = LOCK_ROOT
) -> ThemeResolution:
    """Choose the theme, render the section from the verdict verbatim, read the trackers (:func:`plan_append`), then
    append it under the lock, which re-reads only the chosen tracker (hstack#6659), and tick what it supersedes."""
    verdict = Path(args.verdict_file).read_text(encoding="utf-8")
    repo, parent, sha = args.repo, args.parent, args.source_sha.lower()
    section = render_section(parent=parent, owner=args.owner, source_sha=sha,  # medium-followups row 6: the lines
                             medium_lines=checked_lines(run_gh, repo, parent, verdict))  # see _theme_description_fixed
    theme = theme_of(changed_files(run_gh, repo=repo, parent=parent), policy)
    permission_for = repo_permission(repo)  # one reader for the plan and the locked pass: each author asked once
    plan = plan_append(run_gh, repo=repo, theme=theme, parent=parent, source_sha=sha, section=section,
                       permission_for=permission_for)  # every read but the chosen tracker's, BEFORE the lock
    with theme_lock(repo, theme, root=lock_root):
        resolution = append_section(run_gh, repo=repo, theme=theme, parent=parent, source_sha=sha, section=section,
                                    permission_for=permission_for, plan=plan, lock_root=lock_root)
        supersede_after_append(run_gh, repo=repo, theme=theme, parent=parent, source_sha=sha,
                               number=resolution.number, verdict=verdict, permission_for=permission_for)
        return resolution


def main(
    argv: Sequence[str] | None = None, *, run_gh: GhRunner = dtk._default_run_gh,
    read_tracker_policy: Callable[[str], TrackerPolicy] = read_policy, lock_root: Path = LOCK_ROOT,
) -> int:
    """CLI: exit 0 with the resolution JSON, 3 in per_parent mode, 1 on any refusal (named on stderr)."""
    args = _parser().parse_args(argv)
    where = f"deferral_theme_tracker: {args.repo} parent #{args.parent}"
    try:
        policy = read_tracker_policy(args.base_ref)
        if policy.mode != "theme":
            print(f"{where}: origin/{args.base_ref} review.medium_trackers.mode is {policy.mode}; "
                  "file a per-parent tracker with codex_own_pr.deferral_tracker_key", file=sys.stderr)
            return 3
        resolution = run(args, run_gh=run_gh, policy=policy, lock_root=lock_root)
    except (OSError, ThemeMapError, ThemeSectionError, OrchestrateDeferError) as exc:
        print(f"{where}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({
        "number": resolution.number, "created": resolution.created,
        "theme": resolution.theme, "posted": resolution.posted,
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
