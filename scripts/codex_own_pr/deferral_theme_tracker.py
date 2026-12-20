"""Append a parent's deferred MEDIUMs to its THEME tracker (theme-medium-trackers PR 1).

QTP DECIDED #18222 c7273961784 + c7273970531: under ``review.medium_trackers.mode: theme`` a MEDIUM-deferred merge
posts one section COMMENT on an open, unsealed ``Deferred MEDIUM findings, theme <theme>`` tracker. The format lives
in ``_deferral_theme_sections``, the theme map in ``_deferral_theme_map``; ``docs/plans/theme-medium-trackers.md``.

Lifecycle (OPERATOR RULING 2026-12-01, DECIDED on hadrien-de-march/lose-it#18222, hstack#5572): *"when a
tracker issue is merged it closes, if there is no new deferral tracker around it it does not open"*. A tracker is
filed only when no OPEN one can take the section; the follow-up naming it with ``Fixes #N`` closes it once
(``_deferral_theme_close``); a CLOSED tracker never takes, blocks or dedupes a later deferral, and nothing here
reopens an issue. Why comments: concurrent deferrals never lose a section (a body edit cannot be compare-and-swapped).
A local lock on (repo, theme) serialises the choice and the filing on one host.

The 16 KB cap (OPERATOR RULING 2026-12-13, DECIDED on lose-it#18222, c7666382663; ``_deferral_theme_cap``)
supersedes "a theme keeps ONE open tracker, whatever its size" (hstack#5669, hstack#5594; DECIDED c7301654304): a
section joins the NEWEST open, unsealed tracker whose open sections plus it stay within ``BODY_BYTE_LIMIT``, else a
new tracker is filed, so a theme may hold N open trackers; one over the limit alone is a tracker of its own (the
review limit still refuses a section whose OWN review material exceeds it, and a parent scope that would). A tracker
already past the cap takes no new section; only ``deferral_theme_split.py`` splits it (DECIDED c7666578944). A closing link counts as a seal only where the seal
order allows it (``_deferral_theme_sections.link_seals``, hstack#5572). Open trackers come from a REST listing
(:func:`open_numbers`), never the lagging search index (hstack#5721).

Bounded reads (hstack#6659): the pick reads the newest ``PICK_READS`` open trackers and finds a posted round with ONE
read of the parent's timeline; :func:`plan_append` reads before the lock, the locked pass re-reads only its choice.
After the post, :func:`run` ticks the earlier sections it supersedes (``_theme_supersede``, medium-followups row 2).

Every post is read back: the section must be COUNTED (before any seal, with this Source SHA) on the tracker the
caller cross-links; one that landed after a seal, or on a tracker closed or linked to an allowed closing PR
meanwhile, is retried on another tracker; after ``MAX_ATTEMPTS`` the CLI refuses. A round counted on ANY tracker of
the title, open or closed, is not posted twice, and must record the same findings (hstack#5481, QTP #23009, #23018).

CLI (``PYTHONPATH=scripts python3 -m codex_own_pr.deferral_theme_tracker``) prints ``{"number": N, "created": bool,
"theme": "<theme>", "posted": bool}``; exit 3: ``per_parent`` mode at the base (file with ``deferral_tracker_key``).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from _deferral_theme_map import ThemeMapError, TrackerPolicy, read_policy, theme_of
from _deferral_theme_sections import (
    ThemeSectionError,
    closing_prs,
    counted_sections,
    open_titled_numbers,
    render_header,
    render_section,
    theme_title,
)
from _deferral_theme_sections import (
    parent_section as parent_section,  # re-export: the daemon (_daemon_defer_bodies) and tests read it here
)
from _own_pr_review_state_chain import repo_permission
from _own_pr_review_state_manifest import BODY_BYTE_LIMIT, ManifestError
from _theme_inventory_scope import void_reader
from _theme_void_bodies import void_checked_bodies

from codex_own_pr import deferral_tracker_key as dtk
from codex_own_pr._closing_refs_row import view_issue_with_closing_refs
from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError
from codex_own_pr._theme_description_fixed import checked_lines as checked_lines  # re-export: the other writers
from codex_own_pr._theme_supersede import supersede_after_append
from codex_own_pr._theme_tracker_checks import LOCK_ROOT, ThemeResolution, changed_files, theme_lock
from codex_own_pr._theme_tracker_checks import counted_round as _counted
from codex_own_pr._theme_tracker_checks import has_room as _has_room
from codex_own_pr._theme_tracker_checks import is_sealed as is_sealed  # re-export: the split and fold tools
from codex_own_pr._theme_tracker_checks import prove_parent_scope as _prove_parent_scope
from codex_own_pr._theme_tracker_checks import prove_readable as _prove_readable
from codex_own_pr._theme_tracker_pick import PICK_READS, REPICK, AppendPlan, any_older_sealed, holder_numbers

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


def _closed_to_sections(
    run_gh: GhRunner, *, repo: str, title: str, number: int, row: Mapping[str, object], permission_for: PermissionFor
) -> bool:
    """Closed, or linked to a closing PR the one-successor rule allows (``link_seals``, hstack#5572): the older
    trackers are read oldest first, only until a sealed one (``any_older_sealed``, hstack#6659)."""
    try:
        links = closing_prs(row, f"theme tracker {repo}#{number}")
        return row.get("state") != "OPEN" or (bool(links) and not any_older_sealed(
            run_gh, repo=repo, title=title, tracker=number, permission_for=permission_for,
            void_of=void_reader(run_gh, repo)))
    except ThemeSectionError as exc:
        raise OrchestrateDeferError(str(exc)) from exc


def open_numbers(run_gh: GhRunner, *, repo: str, title: str) -> list[int]:
    """Every OPEN labelled tracker titled ``title``, oldest first, by REST (hstack#5721); unreadable refuses."""
    try:
        return open_titled_numbers(run_gh, repo=repo, title=title)
    except ThemeSectionError as exc:
        raise OrchestrateDeferError(f"cannot list the open '{title}' trackers, so none is filed: {exc}") from exc


def _destination(
    run_gh: GhRunner, *, repo: str, title: str, parent: int, source_sha: str, section: str,
    permission_for: PermissionFor, numbers: Sequence[int] | None = None, held_search: bool = True,
    reads: dict[int, Mapping[str, object]] | None = None,
) -> tuple[int, bool] | None:
    """The OPEN tracker (labelled) holding this round already (``True``), else the NEWEST open, unsealed one with room
    for it under the cap (``_has_room``) among the newest ``PICK_READS`` (hstack#6659); ``None`` files one. A round
    held on an older open tracker is found by ONE timeline read (*held_search*; made already by the append path); the
    chosen one must read as one manifest (#5519 round 1). *numbers* is a listing made already, *reads* rows read."""
    listed = sorted(open_numbers(run_gh, repo=repo, title=title) if numbers is None else numbers, reverse=True)
    held = [n for n in holder_numbers(run_gh, repo=repo, title=title, parent=parent) if n in listed] \
        if held_search else []
    pick = _Pick(run_gh, repo=repo, title=title, parent=parent, source_sha=source_sha, section=section,
                 permission_for=permission_for)
    for number in [*held, *(n for n in listed[:PICK_READS] if n not in held)]:
        found = pick.taken(number, (reads or {}).pop(number, None) or _view(run_gh, repo=repo, number=number))
        if found is not None:
            return found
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

    def verdict(self, number: int, row: Mapping[str, object]) -> tuple[str, list[str]]:
        """Tracker *number* for this round, with its writer-checked bodies: ``skip`` (retitled, closed or sealed by a
        closing link), ``held`` (it counts the round), ``sealed``, ``room`` or ``full`` (``_has_room``)."""
        if row.get("title") != self.title:
            return "skip", []
        bodies = _comment_bodies(row, repo=self.repo, number=number, run_gh=self.run_gh,
                                 permission_for=self.permission_for)
        if _closed_to_sections(self.run_gh, repo=self.repo, title=self.title, number=number, row=row,
                               permission_for=self.permission_for):
            return "skip", bodies
        if _counted(bodies, parent=self.parent, source_sha=self.source_sha, tracker=number, expected=self.section):
            return "held", bodies
        if counted_sections(bodies)[1] is not None:
            return "sealed", bodies
        return ("room" if _has_room(row, number, self.section) else "full"), bodies

    def taken(self, number: int, row: Mapping[str, object]) -> tuple[int, bool] | None:
        """Tracker *number* taken (``_take``) when it holds the round or has room for it, else ``None``."""
        state, bodies = self.verdict(number, row)
        if state not in ("held", "room"):
            return None
        return _take(self.run_gh, repo=self.repo, number=number, row=row, bodies=bodies, parent=self.parent,
                     added=None if state == "held" else self.section)


def _locked_destination(
    run_gh: GhRunner, *, repo: str, title: str, parent: int, source_sha: str, section: str,
    permission_for: PermissionFor, plan: AppendPlan,
) -> tuple[int, bool] | None:
    """Under the theme lock: ONE listing, then the *plan*'s choice re-read alone while no newer tracker was filed
    since the plan; a choice that changed (closed, sealed, full) or a newer tracker picks again (hstack#6659)."""
    numbers = open_numbers(run_gh, repo=repo, title=title)

    def again(reads: dict[int, Mapping[str, object]] | None = None) -> tuple[int, bool] | None:
        return _destination(run_gh, repo=repo, title=title, parent=parent, source_sha=source_sha, section=section,
                            permission_for=permission_for, numbers=numbers, held_search=False, reads=reads)

    if max(numbers, default=None) != plan.newest or (plan.chosen is not None and plan.chosen not in numbers):
        return again()
    if plan.chosen is None:
        return None
    row = _view(run_gh, repo=repo, number=plan.chosen)
    found = _Pick(run_gh, repo=repo, title=title, parent=parent, source_sha=source_sha, section=section,
                  permission_for=permission_for).taken(plan.chosen, row)
    return found if found is not None else again({plan.chosen: row})


def _take(run_gh: GhRunner, *, repo: str, number: int, row: Mapping[str, object], bodies: Sequence[str], parent: int,
          added: str | None) -> tuple[int, bool]:
    """Tracker *number* as this round's destination, once readable, its parent scope reviewable with *added* (the
    section to post; ``None`` when it holds the round already, proven too: a retry of a refused deferral must refuse
    again while the scope is oversized) and labelled."""
    _prove_readable(bodies, where=f"theme tracker {repo}#{number}")
    _prove_parent_scope(bodies if added is None else [*bodies, added], parent=parent, where=f"{repo}#{number}")
    dtk._ensure_reused_tracker_labelled(run_gh, repo=repo, row=dict(row))
    return number, added is None


def recorded_tracker(
    run_gh: GhRunner, *, repo: str, title: str, parent: int, source_sha: str, section: str,
    permission_for: PermissionFor, open_only: bool = False,
) -> int | None:
    """The newest exact-title tracker, OPEN or CLOSED, sealed or not, that already COUNTS this round's section.

    A retry after a failed cross-link must reuse that section even when a follow-up sealed or closed the tracker
    since: skipping a sealed tracker before this check filed the round twice (QTP #23018 MEDIUM 2, hstack#5481).
    ``open_only`` reuses an OPEN tracker only: a recovery that proved the closed section undischarged lands the round
    on an open tracker, never the closed one again (hstack#5712, from QTP #23225 and hstack#5572). Only the trackers
    ONE read of the parent's timeline names as holding a section of this parent are read (``holder_numbers``), never
    every tracker of the title (hstack#6659); the newest-first pick re-reads its choice, which covers a round whose
    reference GitHub has not recorded yet on that tracker."""
    for number in holder_numbers(run_gh, repo=repo, title=title, parent=parent):
        row = _view(run_gh, repo=repo, number=number)
        if row.get("title") != title or (open_only and row.get("state") != "OPEN"):
            continue
        bodies = _comment_bodies(row, repo=repo, number=number, run_gh=run_gh, permission_for=permission_for)
        if reuse_counted_round(run_gh, repo=repo, number=number, row=row, bodies=bodies, parent=parent,
                               source_sha=source_sha, section=section):
            return number
    return None


def reuse_counted_round(
    run_gh: GhRunner, *, repo: str, number: int, row: Mapping[str, object], bodies: Sequence[str], parent: int,
    source_sha: str, section: str,
) -> bool:
    """True when tracker *number* already counts this round with *section*'s findings; it is then proven readable
    (never cross-link an unreadable tracker) and labelled (the gate refuses an unlabelled one) for reuse (#5519)."""
    if not _counted(bodies, parent=parent, source_sha=source_sha, tracker=number, expected=section):
        return False
    _prove_readable(bodies, where=f"theme tracker {repo}#{number}")
    _prove_parent_scope(bodies, parent=parent, where=f"{repo}#{number}")
    dtk._ensure_reused_tracker_labelled(run_gh, repo=repo, row=dict(row))
    return True


def plan_append(
    run_gh: GhRunner, *, repo: str, theme: str, parent: int, source_sha: str, section: str,
    permission_for: PermissionFor | None = None, open_only: bool = False,
) -> AppendPlan:
    """Every read of an append but the re-read of its chosen tracker, made BEFORE the theme lock (hstack#6659): the
    round already counted under the title (:func:`recorded_tracker`, one timeline read), else the newest-first pick
    (:func:`_destination`) and the newest open tracker listed, which :func:`append_section` re-checks under the lock."""
    title = theme_title(theme)
    permission_for = permission_for or repo_permission(repo)
    _prove_readable([section], where=f"the section for parent #{parent}, alone,", limit=BODY_BYTE_LIMIT)
    recorded = recorded_tracker(run_gh, repo=repo, title=title, parent=parent, source_sha=source_sha,
                                section=section, permission_for=permission_for, open_only=open_only)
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
) -> ThemeResolution:
    """Post ``section`` on the theme's newest open unsealed tracker with room for it (filed if none) and prove it
    counts there, readable; every tracker read is writer-checked with *permission_for* (else
    ``repo_permission(repo)``, one per append). A round already counted anywhere under the title is reused, or
    with ``open_only`` only on an OPEN tracker (:func:`recorded_tracker`). *plan* is :func:`plan_append`'s, made
    before the caller took the theme lock: only its chosen tracker is re-read here. Without one, it is made here."""
    permission_for = permission_for or repo_permission(repo)
    fresh = plan is None  # made under the caller's lock: its choice stands without a re-read
    if plan is None:
        plan = plan_append(run_gh, repo=repo, theme=theme, parent=parent, source_sha=source_sha, section=section,
                           permission_for=permission_for, open_only=open_only)
    if plan.recorded is not None:
        return ThemeResolution(number=plan.recorded, created=False, theme=theme, posted=False)
    for _attempt in range(MAX_ATTEMPTS):
        number, how = _tracker_for_round(run_gh, repo=repo, theme=theme, parent=parent, source_sha=source_sha,
                                         section=section, permission_for=permission_for, plan=plan, fresh=fresh)
        if how == "held":  # another host posted this round since the plan
            return ThemeResolution(number=number, created=False, theme=theme, posted=False)
        run_gh(["issue", "comment", str(number), "--repo", repo, "--body", section])
        if _counted_after_post(run_gh, repo=repo, title=theme_title(theme), number=number, parent=parent,
                               source_sha=source_sha, section=section, permission_for=permission_for):
            return ThemeResolution(number=number, created=how == "filed", theme=theme, posted=True)
        plan, fresh = REPICK, False
    raise OrchestrateDeferError(
        f"the section for parent #{parent} (Source SHA {source_sha[:12]}) did not count on any "
        f"'{theme_title(theme)}' tracker after {MAX_ATTEMPTS} posts (each tracker was sealed, closed or linked to a "
        "closing PR before it landed); cross-link nothing and re-run"
    )


def _tracker_for_round(
    run_gh: GhRunner, *, repo: str, theme: str, parent: int, source_sha: str, section: str,
    permission_for: PermissionFor, plan: AppendPlan, fresh: bool,
) -> tuple[int, str]:
    """This attempt's tracker and how it was found: ``held`` (it counts the round already), ``open`` or ``filed``. A
    *fresh* plan's choice stands as read; any other is re-checked under the lock (:func:`_locked_destination`)."""
    title = theme_title(theme)
    found = (None if plan.chosen is None else (plan.chosen, False)) if fresh else _locked_destination(
        run_gh, repo=repo, title=title, parent=parent, source_sha=source_sha, section=section,
        permission_for=permission_for, plan=plan)
    if found is None:
        return dtk.create_tracker_issue(run_gh, repo=repo, title=title, body=render_header(theme)), "filed"
    return found[0], "held" if found[1] else "open"


def _counted_after_post(
    run_gh: GhRunner, *, repo: str, title: str, number: int, parent: int, source_sha: str, section: str,
    permission_for: PermissionFor,
) -> bool:
    """The read-back of a post: ``False`` (retry on another tracker) when the tracker was closed or a closing PR was
    linked meanwhile (QTP #23009 MEDIUM 2) or a seal landed before the section; a section that counts must read."""
    row = _view(run_gh, repo=repo, number=number)
    after = _comment_bodies(row, repo=repo, number=number, run_gh=run_gh, permission_for=permission_for)
    if _closed_to_sections(run_gh, repo=repo, title=title, number=number, row=row, permission_for=permission_for):
        return False
    if not _counted(after, parent=parent, source_sha=source_sha, tracker=number, expected=section):
        return False
    _prove_readable(after, where=f"theme tracker {repo}#{number}, holding the section just posted,")
    _prove_parent_scope(after, parent=parent, where=f"{repo}#{number} (a concurrent round of the parent landed)")
    return True


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--repo", required=True, help="owner/repo")
    parser.add_argument("--parent", required=True, type=int, help="the MEDIUM-deferred parent PR number")
    parser.add_argument("--base-ref", required=True, help="the parent's baseRefName, whose .hstack.yaml is read")
    parser.add_argument("--owner", required=True, help="who owns the follow-up (the section's owner: line)")
    parser.add_argument("--source-sha", required=True, help="the parent head the findings were captured on")
    parser.add_argument("--verdict-file", required=True, help="the parent's current-head Agent Review comment body")
    return parser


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
                                    permission_for=permission_for, plan=plan)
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
