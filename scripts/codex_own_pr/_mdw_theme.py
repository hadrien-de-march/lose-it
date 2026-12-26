"""The Medium Defer Watchdog in THEME mode: recover a dropped deferral as a SECTION, tick sections done.

theme-medium-trackers PR 3 (QTP DECIDED #18222 c7273961784 + c7273970531). Under
``review.medium_trackers.mode: theme`` at a merged PR's pre-merge base, a MEDIUM-only deferral lives
as a section comment on ``Deferred MEDIUM findings, theme <theme>``, never as a per-parent tracker. So:

* **Recovery keys on the section.** The watchdog looks for a COUNTED section of this (parent, Source
  SHA) on the parent's theme trackers, OPEN or CLOSED, and never for the per-parent title: a per-parent
  tracker filed beside a theme section would be a duplicate deferral. A section on a CLOSED tracker
  counts only when it was discharged (ticked done, or the tracker was closed by a pull request); else
  the section is filed again through the append path (``deferral_theme_tracker``).
* **Ticks.** When a follow-up merges whose body names ``Sections: #<parent>, ...`` and references a
  theme tracker (``Refs #N`` or ``Partially addresses #N (tracker stays open: ...)`` in the body's prose, read by
  ``_theme_inventory_scope.partial_tracker_numbers``, or an issue GitHub lists among the PR's closing references,
  sidebar links included, exactly what ``check_followup_closes_tracker`` judged; never a bare ``#N`` of the title
  or body, a quote or a fenced example, hstack#5520), the watchdog posts
  ``**Sections done by:** #<pr>`` naming the named parents' open sections the last verdict on the merged head
  graded RESOLVED or validly DISMISSED (``_deferral_theme_tick_bound``, hstack#5637), and reads the tick back. A tracker is a theme tracker by its title OR its body's ``**Theme:**``
  marker. It ticks a tracker sealed or not: a tick covers only the sections it names, posted before it
  (``_deferral_theme_close.covered_sections``), so a partial follow-up needs no seal and the tracker stays open
  (hstack#5594, which retires hstack#5496's seal-before-tick rule). A verdict it cannot map to sections
  fails the step naming the PR, nothing ticked. It never reopens the issue: a follow-up that names it with
  ``Fixes #N`` closes it at merge, once, whatever sections are left unticked (OPERATOR RULING 2026-12-01, DECIDED on
  hadrien-de-march/QuantTradingPoule#18222, hstack#5572), and the watchdog itself closes an open tracker once every
  counted section reads ticked (founders' decision 2026-12-21). ``PROVEN`` fixed-on-main ledger rows of a PASS verdict
  count as RESOLVED grades, and stand alone where the reviewer grades no original (``_deferral_original_main_fix``).

In ``per_parent`` mode neither path runs: recovery is unchanged and the tick step reports a no-op.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, NamedTuple

import _deferral_original_main_fix as main_fix
import _deferral_theme_tick_bound as bound
from _deferral_original_dismissal import gh_comment_reader
from _deferral_theme_close import (
    PermissionFor,
    SectionState,
    declared_sections,
    has_sections_line,
    render_done,
)
from _deferral_theme_map import ThemeMapError, TrackerPolicy, read_policy, theme_of
from _deferral_theme_sections import (
    ThemeSectionError,
    is_theme_tracker,
    render_section,
    repo_permission,
    theme_title,
)
from _theme_inventory_scope import partial_tracker_numbers
from _theme_void_bodies import void_checked_section_state
from _tracker_commit_close import CommitCloseError, commit_closing_prs
from deferral_theme_split import split_discharges

from codex_own_pr import deferral_theme_tracker as dtt
from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError, build_defer_comment_body
from codex_own_pr._mdw_config import _WATCHDOG_DEFERRER_PHRASE, GhRunner, WatchdogResult, _gh_json
from codex_own_pr._mdw_records import _premerge_base_sha
from codex_own_pr._theme_supersede import append_and_supersede
from codex_own_pr._theme_tracker_pick import holder_rows

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_modes import _ModeSpec

#: More closing references than one page of ``gh pr view`` is unprovable as complete, so it refuses.
_CLOSING_PAGE = 100
_UNOWNED = "unowned (filed by the Medium Defer Watchdog)"


def theme_policy_at_merge(run_gh: GhRunner, *, repo: str, pr_number: int, merge_commit_sha: str) -> TrackerPolicy:
    """``review.medium_trackers`` of the merged PR's PRE-MERGE base, never of today's default branch."""
    base_sha = _premerge_base_sha(run_gh, repo=repo, pr_number=pr_number, merge_commit_sha=merge_commit_sha)
    where = f"{repo}@{base_sha}"
    text = run_gh(["api", "-H", "Accept: application/vnd.github.raw+json",
                   f"repos/{repo}/contents/.hstack.yaml?ref={base_sha}"])
    try:
        return read_policy(where, show_base=lambda _ref: text)
    except ThemeMapError as exc:
        raise OrchestrateDeferError(f"PR #{pr_number}: {exc}") from exc


def _theme_numbers(run_gh: GhRunner, *, repo: str, title: str, parent: int) -> list[int]:
    """Every issue titled exactly ``title`` that references parent #``parent`` (a section of it), OPEN first then
    CLOSED, oldest first in each: one read of the parent's timeline (``holder_rows``), never a search."""
    rows = sorted(holder_rows(run_gh, repo=repo, title=title, parent=parent))
    return [n for n, state in rows if state == "OPEN"] + [n for n, state in rows if state != "OPEN"]


def _same_commit(a: str, b: str) -> bool:
    """Prefix match either way, as the gate reads a Source SHA (7 hex at least, both sides)."""
    a, b = a.lower(), b.lower()
    return len(a) >= 7 and len(b) >= 7 and (a.startswith(b) or b.startswith(a))


def _state(row: Mapping[str, object], number: int, permission_for: PermissionFor, run_gh: GhRunner, repo: str
           ) -> SectionState:
    """A theme tracker row's writer-checked sections, seal and watchdog ticks, read past a partial's void seal
    (``void_checked_section_state``, QuantTradingPoule#26798); a refusal or an unreadable sealer names the tracker."""
    comments = row.get("comments")
    if not isinstance(comments, list) or not all(isinstance(c, dict) for c in comments):
        raise OrchestrateDeferError(f"theme tracker #{number}: `gh issue view` returned no comment list")
    try:
        return void_checked_section_state(comments, permission_for, run_gh=run_gh, repo=repo, tracker=number)
    except ThemeSectionError as exc:
        raise OrchestrateDeferError(str(exc)) from exc


def _discharged(
    run_gh: GhRunner, *, repo: str, row: Mapping[str, object], number: int, parent: int, done: frozenset[int],
    permission_for: PermissionFor, source_sha: str,
) -> bool:
    """Live (OPEN) or discharged (ticked, closed by a proven split, or closed by a PR: linked, else by a merged PR's
    closing commit, the shared ``_tracker_commit_close`` reading). An unreadable state or read is refused."""
    state = row.get("state")
    if state not in ("OPEN", "CLOSED"):
        raise OrchestrateDeferError(f"theme tracker #{number}: `gh issue view` returned no readable state: {state!r}")
    if state == "OPEN" or parent in done or bool(row.get("closedByPullRequestsReferences")):
        return True
    if split_discharges(run_gh, repo=repo, number=number, row=row, parent=parent, source_sha=source_sha,
                        permission_for=permission_for):
        return True  # seal-by-split (_deferral_theme_split): every open section lives on, verbatim, where it names
    try:
        return bool(commit_closing_prs(run_gh, repo=repo, issue_number=number))
    except CommitCloseError as exc:
        raise OrchestrateDeferError(f"theme tracker #{number}: {exc}") from exc


def _same_findings(section_body: str, expected_lines: list[str]) -> bool:
    """Whether a section comment records exactly ``expected_lines``: the text after its ``owner:`` /
    ``**Source SHA:**`` block, as ``render_section`` writes it (line endings normalised)."""
    parts = section_body.replace("\r\n", "\n").strip("\n").split("\n\n", 2)
    return len(parts) == 3 and parts[2].strip("\n") == "\n".join(expected_lines).strip("\n")


def existing_section_tracker(
    run_gh: GhRunner, *, repo: str, theme: str, parent: int, head: str, expected_lines: list[str],
    permission_for: PermissionFor,
) -> int | None:
    """The theme tracker already holding this (parent, Source SHA) as a counted, live or discharged section.

    The section must carry ``expected_lines``, the current verdict's MEDIUM records: a second review of the
    same head can change them, and the append path dedups on the SHA alone, so a mismatch is refused here."""
    for number in _theme_numbers(run_gh, repo=repo, title=theme_title(theme), parent=parent):
        row = dtt._view(run_gh, repo=repo, number=number)
        state = _state(row, number, permission_for, run_gh, repo)
        matching = [s for s in state.counted if s.parent == parent and _same_commit(s.source_sha, head)]
        if matching and _discharged(run_gh, repo=repo, row=row, number=number, parent=parent, done=state.done,
                                    permission_for=permission_for, source_sha=matching[-1].source_sha):
            if not _same_findings(matching[-1].body, expected_lines):
                raise OrchestrateDeferError(
                    f"theme tracker #{number}: the section of #{parent} at {head[:12]} records other findings than "
                    "the current verdict's MEDIUMs (a re-review of the same head?); update that section by hand, "
                    "nothing filed")
            return number
    return None


def recover_theme_section(
    run_gh: GhRunner, *, repo: str, pr_number: int, spec: _ModeSpec, verdict_body: str, current_head: str,
    findings_block: str, owner: str, policy: TrackerPolicy,
) -> WatchdogResult:
    """Find the parent's section, or append it to its theme tracker and post the parent's cross-link."""
    theme = theme_of(dtt.changed_files(run_gh, repo=repo, parent=pr_number), policy)
    head = current_head.lower()
    medium_lines = dtt.checked_lines(run_gh, repo, pr_number, verdict_body)  # the other writers' lines (row 6)
    permission_for = repo_permission(repo)  # one reader per recovery: each author asked once
    existing = existing_section_tracker(run_gh, repo=repo, theme=theme, parent=pr_number, head=head,
                                        expected_lines=medium_lines, permission_for=permission_for)
    if existing is not None:
        return WatchdogResult(pr_number, "already-tracked", f"theme tracker #{existing} ({theme}) already holds "
                              f"the section of #{pr_number} at {head[:12]}; no section filed", tracking_issue=existing)
    try:
        section = render_section(parent=pr_number, owner=owner.strip() or _UNOWNED, source_sha=head,
                                 medium_lines=medium_lines)
    except ThemeSectionError as exc:
        raise OrchestrateDeferError(f"PR #{pr_number}: {exc}") from exc
    # open_only: existing_section_tracker proved any closed tracker counting this round undischarged, so reusing it
    # would cross-link a section no open tracker holds (hstack#5712, from QTP #23225 and hstack#5572).
    resolution = append_and_supersede(run_gh, repo=repo, theme=theme, parent=pr_number, source_sha=head,
                                      section=section, verdict=verdict_body, permission_for=permission_for)
    body = build_defer_comment_body(spec=spec, issue_number=resolution.number, current_head=current_head,
                                    findings_block=findings_block, deferrer_phrase=_WATCHDOG_DEFERRER_PHRASE)
    out = run_gh(["pr", "comment", str(pr_number), "--repo", repo, "--body", body])
    if "github.com" not in out:
        raise OrchestrateDeferError(f"defer cross-link on PR #{pr_number} printed no comment URL: {out[:200]!r}")
    return WatchdogResult(pr_number, "recovered", f"PR merged WITHOUT its MEDIUM deferral; filed its section on "
                          f"theme tracker #{resolution.number} ({theme})", tracking_issue=resolution.number)


def _closing_numbers(pr: Mapping[str, object], *, repo: str, pr_number: int) -> set[int]:
    """The issues of ``repo`` GitHub says the merged PR closes (``closingIssuesReferences``, sidebar links included);
    an unreadable or possibly truncated list refuses, never reads as "closes nothing"."""
    refs = pr.get("closingIssuesReferences")
    if not isinstance(refs, list) or len(refs) >= _CLOSING_PAGE:
        raise OrchestrateDeferError(f"gh pr view {repo}#{pr_number}: closingIssuesReferences is not a complete list "
                                    f"(under {_CLOSING_PAGE} rows): {refs!r:.160}")
    numbers: set[int] = set()
    for ref in refs:
        repository = ref.get("repository") if isinstance(ref, dict) else None
        owner = repository.get("owner") if isinstance(repository, dict) else None
        login = owner.get("login") if isinstance(owner, dict) else None
        name = repository.get("name") if isinstance(repository, dict) else None
        number = ref.get("number") if isinstance(ref, dict) else None
        if not isinstance(login, str) or not isinstance(name, str) or not isinstance(number, int):
            raise OrchestrateDeferError(f"gh pr view {repo}#{pr_number}: closing reference {ref!r:.160} names no "
                                        "number and owner/name repository")
        if f"{login}/{name}".lower() == repo.lower():
            numbers.add(number)
    return numbers


def _named_trackers(pr: Mapping[str, object], *, repo: str, declared: frozenset[int], pr_number: int) -> list[int]:
    """GitHub's closing references (every closing keyword form) plus the partials the body's PROSE declares,
    ``Refs #N`` and ``Partially addresses #N (...)`` (``partial_tracker_numbers``, the close check's grammar). A
    bare ``#N``, a quoted or a fenced reference names no tracker (hstack#5520, ported from QTP #23013)."""
    refs = set(partial_tracker_numbers(pr.get("body")))
    found = _closing_numbers(pr, repo=repo, pr_number=pr_number) | refs
    return sorted(found - declared - {pr_number})


def _with_closing_refs(run_gh: GhRunner, *, repo: str, pr_number: int, pr: dict[str, object]) -> dict[str, object]:
    """``pr`` plus GitHub's closing references, asked only once a merged theme follow-up has declared sections: a
    per_parent, unmerged or section-less PR never depends on reading linked issues (hstack#5521 round 2)."""
    answer = _gh_json(run_gh, ["pr", "view", str(pr_number), "--repo", repo, "--json", "body,closingIssuesReferences"])
    if not isinstance(answer, dict):
        raise OrchestrateDeferError(f"gh pr view {repo}#{pr_number}: unreadable closing references: {answer!r:.160}")
    if answer.get("body") != pr.get("body"):  # else sections of one body are ticked on trackers of another
        raise OrchestrateDeferError(f"gh pr view {repo}#{pr_number}: the PR body changed between two reads (or the "
                                    "second one is unreadable); nothing ticked, run the watchdog again")
    return {**pr, "closingIssuesReferences": answer.get("closingIssuesReferences")}


def _issue_text(row: Mapping[str, object], key: str, tracker: int) -> str:
    """An issue's ``title`` or ``body``; a null one is unreadable, never "" erasing a theme marker (hstack#5521)."""
    value = row.get(key)
    if not isinstance(value, str):
        raise OrchestrateDeferError(f"gh issue view #{tracker}: {key} is {value!r}, not a string; cannot tell "
                                    "whether it is a theme tracker")
    return value


def _snapshot(run_gh: GhRunner) -> Callable[[str], Mapping[str, object]]:
    """``gh issue view`` of a tracker identity ``owner/repo#N``, each read once: the tick maps its grades and proves
    their inventory on ONE snapshot of each tracker (hstack#5712)."""
    rows: dict[str, Mapping[str, object]] = {}

    def view(tracker: str) -> Mapping[str, object]:
        if tracker not in rows:
            owner_repo, number = tracker.rsplit("#", 1)
            rows[tracker] = dtt._view(run_gh, repo=owner_repo, number=int(number))
        return rows[tracker]
    return view


def _theme_states(
    view: Callable[[str], Mapping[str, object]], *, repo: str, trackers: list[int], permission_for: PermissionFor,
    run_gh: GhRunner,
) -> dict[int, SectionState]:
    """The referenced trackers that are THEME trackers, each with its state; read before anything is written."""
    states: dict[int, SectionState] = {}
    for tracker in trackers:
        row = view(bound.identity(repo, tracker))
        if is_theme_tracker(_issue_text(row, "title", tracker), _issue_text(row, "body", tracker)):
            states[tracker] = _state(row, tracker, permission_for, run_gh, repo)
    return states


def _require_covered(pr_number: int, declared: frozenset[int], states: dict[int, SectionState]) -> None:
    """Every declared parent must have a counted section on a referenced theme tracker (done counts, for a retry)."""
    covered = {parent for state in states.values() for parent in state.parents}
    missing = sorted(declared - covered)
    if missing:
        raise OrchestrateDeferError(
            f"PR #{pr_number} declares `Sections:` {', '.join(f'#{p}' for p in missing)} with no counted section on "
            f"the theme tracker(s) it references ({', '.join(f'#{t}' for t in states) or 'none'}); nothing ticked")


def _tick_one(run_gh: GhRunner, *, repo: str, tracker: int, state: SectionState, grades: _Grades,
              pr_number: int, declared: frozenset[int], permission_for: PermissionFor) -> str:
    """Tick ``declared``'s open sections on theme tracker ``tracker`` that the verdict ``grades`` RESOLVED or validly
    DISMISSED, each by parent, Source SHA and comment position, read back; what was done."""
    name = bound.identity(repo, tracker)
    try:
        reviewed = bound.reviewed_indexes(grades.tickable, name, state.counted)
        dismissed = bound.dismissed_counts(grades.dismissed, name, state.counted)
    except ThemeSectionError as exc:
        raise OrchestrateDeferError(f"PR #{pr_number}: {exc}; nothing ticked") from exc
    to_tick = bound.sections_to_tick(state, declared, reviewed)
    if to_tick and not bound.issue_open(dtt._view(run_gh, repo=repo, number=tracker), tracker):  # hstack#6951
        return f"#{tracker}: closed already; nothing ticked (a closed tracker is never touched)"
    if not to_tick:  # a retry after a failed close still closes a tracker whose every section reads ticked
        closed, _ = bound.close_when_done(run_gh, repo, tracker, state, pr_number, dtt._view, permission_for)
        return f"#{tracker}: nothing graded RESOLVED and open to tick for {sorted(declared)}{closed}"
    run_gh(["issue", "comment", str(tracker), "--repo", repo, "--body", render_done(pr_number, to_tick, dismissed)])
    after = _state(dtt._view(run_gh, repo=repo, number=tracker), tracker, permission_for, run_gh, repo)
    named = ", ".join(f"#{s.parent} at {s.source_sha[:12]}" for s in to_tick)
    if not bound.tick_read_back(after, to_tick):
        raise OrchestrateDeferError(f"posted the done comment of #{pr_number} on #{tracker}, but it does not read "
                                    f"back as ticking {named} (was it posted by a token other than the watchdog's?)")
    closed, last = bound.close_when_done(run_gh, repo, tracker, after, pr_number, dtt._view, permission_for)
    left = ", ".join(f"#{p}" for p in last.open_parents) or "none"  # of the close's own re-read (hstack#6951)
    return f"#{tracker}: ticked {named}; still open: {left}{closed}"


class _Grades(NamedTuple):
    """The tickable grades of the verdict (RESOLVED, or DISMISSED and re-checked), the valid dismissed ids, and the
    refused dismissals (``{id: why}``), which fail the step once the valid ticks are posted."""

    tickable: dict[str, bool]
    dismissed: frozenset[str]
    refusals: dict[str, str]


def _verdict_grades(pr: Mapping[str, object], *, repo: str, pr_number: int, run_gh: GhRunner,
                    view: Callable[[str], Mapping[str, object]], permission_for: PermissionFor) -> _Grades:
    """The grades of the last verdict on the merged head (the merge gate's), once the trackers still hash to the
    inventory it graded (hstack#5712) and each DISMISSED grade is re-checked (``bound.checked_dismissals``); an
    unreadable comment list, no verdict, an unmappable one, a changed inventory or a failed dismissal read fails the
    step naming the PR (QTP #23391 MEDIUM: never a silent no-op)."""
    comments = pr.get("comments")
    if not isinstance(comments, list) or not all(isinstance(c, dict) for c in comments):
        raise OrchestrateDeferError(f"PR #{pr_number}: `gh pr view` returned no comment list ({comments!r:.120})")
    try:
        verdict = bound.last_verdict(comments, str(pr.get("headRefOid") or ""), pr_number=pr_number)
        readers: dict[str, PermissionFor] = {}

        def permissions(owner_repo: str) -> PermissionFor:
            return readers.setdefault(owner_repo, permission_for if owner_repo == repo.lower()
                                      else repo_permission(owner_repo))
        proven = bound.ledger_proven(verdict)  # fixed on main, proven by the ledger (founders' decision 2026-12-21)
        bound.require_ledger_digests(proven, view, permissions, pr_number=pr_number, run_gh=run_gh)  # as reviewed
        if main_fix.ticks_by_ledger_alone(verdict, proven):  # a reviewer grading no original
            return _Grades(dict.fromkeys(proven, True), frozenset(), {})
        grades = bound.original_grades(verdict, pr_number=pr_number)
        grades.update({ident: True for ident in proven if ident not in grades})
        body = str(pr.get("body") or "")
        bound.require_graded_inventory(verdict, grades, body, view, permissions, pr_number=pr_number, run_gh=run_gh)
        dismissed, refusals = bound.checked_dismissals(
            verdict, grades, body, lambda: bound.gh_pr_diff(repo, pr_number), gh_comment_reader, permissions,
            pr_number=pr_number)
    except ThemeSectionError as exc:
        raise OrchestrateDeferError(str(exc)) from exc
    return _Grades(grades, dismissed, refusals)


def _declared_in_theme_mode(run_gh: GhRunner, *, repo: str, pr_number: int, pr: dict[str, object]
                            ) -> frozenset[int] | WatchdogResult:
    """The PR's declared sections in theme mode, or the no-action result (no line, or per_parent at the base).

    Only the PRESENCE of a ``Sections:`` line is read before the mode: a prose line of that shape in a
    per_parent repository is never parsed, so it can never fail the step."""
    body = str(pr.get("body") or "")
    if not has_sections_line(body):
        return WatchdogResult(pr_number, "no-action", "the PR body names no `Sections:`; nothing to tick")
    merge = pr.get("mergeCommit")
    merge_sha = str(merge.get("oid") or "") if isinstance(merge, dict) else ""
    if theme_policy_at_merge(run_gh, repo=repo, pr_number=pr_number, merge_commit_sha=merge_sha).mode != "theme":
        return WatchdogResult(pr_number, "no-action", "per_parent mode at the pre-merge base; nothing to tick")
    try:
        declared = declared_sections(body)
    except ThemeSectionError as exc:
        raise OrchestrateDeferError(f"PR #{pr_number}: {exc}") from exc
    assert declared is not None  # has_sections_line held, and a malformed line raised
    return declared


def tick_theme_sections(run_gh: GhRunner, *, repo: str, pr_number: int) -> WatchdogResult:
    """On a merged follow-up naming ``Sections:``, tick its sections on the theme trackers it references."""
    pr = _gh_json(run_gh, ["pr", "view", str(pr_number), "--repo", repo, "--json",
                           "state,title,body,mergeCommit,headRefOid,comments"])
    if not isinstance(pr, dict) or pr.get("state") not in ("OPEN", "CLOSED", "MERGED"):
        # Only a READ non-merged state may skip: an unreadable answer must not pass as "nothing to tick".
        raise OrchestrateDeferError(f"gh pr view {repo}#{pr_number} returned no readable state: {pr!r:.200}")
    if pr["state"] != "MERGED":
        return WatchdogResult(pr_number, "skipped", f"PR #{pr_number} is {pr['state']}, not merged; nothing to tick")
    declared = _declared_in_theme_mode(run_gh, repo=repo, pr_number=pr_number, pr=pr)
    if isinstance(declared, WatchdogResult):
        return declared
    trackers = _named_trackers(_with_closing_refs(run_gh, repo=repo, pr_number=pr_number, pr=pr), repo=repo,
                               declared=declared, pr_number=pr_number)
    if not trackers:
        raise OrchestrateDeferError(f"PR #{pr_number} names `Sections:` but references no tracker "
                                    "(`Refs #N`, or a closing reference GitHub lists); its sections cannot be ticked")
    permission_for, view = repo_permission(repo), _snapshot(run_gh)  # each author asked, each tracker read, once
    states = _theme_states(view, repo=repo, trackers=trackers, permission_for=permission_for, run_gh=run_gh)
    _require_covered(pr_number, declared, states)
    grades = _verdict_grades(pr, repo=repo, pr_number=pr_number, run_gh=run_gh, view=view,
                             permission_for=permission_for)
    done = [_tick_one(run_gh, repo=repo, tracker=t, state=st, grades=grades, pr_number=pr_number,
                      declared=declared, permission_for=permission_for) for t, st in states.items()]
    if grades.refusals:  # the valid ticks are posted; a refused dismissal still fails the step, named
        reasons = "; ".join(f"{ident}: {why}" for ident, why in grades.refusals.items())
        raise OrchestrateDeferError(f"PR #{pr_number}: DISMISSED original(s) refused, their sections stay open: "
                                    f"{reasons}. Ticks done: {'; '.join(done)}")
    return WatchdogResult(pr_number, *main_fix.tick_outcome(pr_number, declared, done, graded=bool(grades.tickable)))
