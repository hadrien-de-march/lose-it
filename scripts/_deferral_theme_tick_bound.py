"""Which theme-tracker sections a merged follow-up's done comment may tick: the ones its review graded RESOLVED.

hstack#5594 retires the seal a partial follow-up used to post, so a tracker stays open past a partial. A partial
ticks an UNSEALED tracker, where a re-stamp round can append a new section of a parent the follow-up names while
its review runs or after it merges (hstack#5637, from QTP #23326). A tick naming only the parent would discharge
that section although no review graded it. So the watchdog ticks, by parent, Source SHA and comment position
(``_deferral_theme_close.render_done``), exactly the sections the LAST Agent Review verdict on the merged head
graded RESOLVED in its ``### Deferred originals`` section, and no time is compared:

* the verdict grades originals ``<owner/repo>#<n>.<ordinal>.<k>``, where ``<ordinal>`` is the section's position
  among the tracker's counted sections (``_own_pr_review_state_manifest.theme_tracker_body``). Counted sections are
  append-only comments, so an ordinal names the same section later; a section appended after the review has a
  new ordinal the verdict never graded, so it is never ticked;
* a section is ticked only when EVERY original of it (``section_originals``) is graded RESOLVED or DISMISSED, so a
  section the review graded in part stays open. A DISMISSED grade (NOT WORTH FIXING under an operator acceptance,
  QTP tracker re-grade U1) is re-checked here first (:func:`checked_dismissals`): one whose acceptance or ledger line
  no longer holds ticks nothing, and the done line counts the valid ones;
* the trackers must still hash to the inventory digest the verdict's heading records (hstack#5712, the check QTP's
  fork carried until its 0.15.24 sync): each tracker it names is rebuilt as the review hashed it
  (:func:`graded_material`: a theme tracker's ``tracker_material`` of the counted sections up to the last ordinal
  it graded, so a section appended since is left out; a per-parent tracker's body whole) and
  ``_own_pr_review_state_followup.inventory_digest`` of them must equal it. A section edited since the review, or
  one of a named parent added before the graded ones, refuses the tick naming both digests: an ordinal would
  otherwise tick text no review graded.

A verdict that cannot be mapped (no verdict by the Actions bot on the merged head, or no complete ``### Deferred
originals`` section) raises naming the PR: the tick is a failed step, never a silent no-op (QTP #23391 MEDIUM).
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence

from _deferral_theme_close import SectionState, unfenced_lines
from _deferral_theme_sections import ACTIONS_BOT_LOGINS, Section, ThemeSectionError, counted_sections, is_theme_tracker
from _deferral_tracker_grammar import per_parent_number
from _theme_void_bodies import void_checked_bodies, void_checked_section_state, void_checked_theme_body

#: The first line of an Agent Review VERDICT (a healthcheck or INFRASTRUCTURE comment grades nothing).
VERDICT_RE = re.compile(r"^## Agent Review — (?:PASS|FAIL)\b")
_VERDICT_SHA_RE = re.compile(r"(?m)^\*\*SHA:\*\* `([0-9a-f]{7,40})`")
#: The ``### Deferred originals`` heading and one graded row (``_own_pr_review_state_followup``'s grammar).
_HEADING_RE = re.compile(
    r"^### Deferred originals \(graded (\d+) of (\d+); trackers? ([^();\n]+); inventory ([0-9a-f]{64})\)\s*$"
)
_GRADE_RE = re.compile(r"^- (RESOLVED|UNRESOLVED|DISMISSED) \[([^\]\s]+)\] ")
#: The grades that tick a section: fixed, or dismissed under a valid acceptance.
TICKABLE = frozenset({"RESOLVED", "DISMISSED"})


def identity(repo: str, number: int) -> str:
    """A tracker as the verdict's identifiers name it: ``owner/repo#N``, the repository lower-cased."""
    return f"{repo.strip('/').lower()}#{number}"


def _login(row: Mapping[str, object]) -> str:
    author = row.get("author")
    login = author.get("login") if isinstance(author, Mapping) else None
    return login if isinstance(login, str) else ""


def _is_verdict_on(row: Mapping[str, object], head_sha: str) -> bool:
    """An Actions-bot Agent Review verdict whose ``**SHA:**`` line names ``head_sha``."""
    body = row.get("body")
    if not isinstance(body, str) or _login(row) not in ACTIONS_BOT_LOGINS or not VERDICT_RE.match(body.lstrip()):
        return False
    named = _VERDICT_SHA_RE.search(body)
    return named is not None and head_sha.lower().startswith(named.group(1).lower())


def last_verdict(pr_comments: Sequence[Mapping[str, object]], head_sha: str, *, pr_number: int) -> str:
    """The body of the LAST Actions-bot verdict on ``head_sha`` (the one the merge gate read). ``createdAt`` orders
    only the verdicts among themselves. No verdict refuses: nothing proves a section reviewed."""
    if re.fullmatch(r"[0-9a-f]{7,40}", head_sha.lower()) is None:
        raise ThemeSectionError(f"PR #{pr_number}: merged head {head_sha!r} is not a commit SHA; nothing ticked")
    found = [(str(row.get("createdAt") or ""), at, str(row["body"]))
             for at, row in enumerate(pr_comments) if _is_verdict_on(row, head_sha)]
    if not found:
        raise ThemeSectionError(f"PR #{pr_number} has no Agent Review verdict (Actions bot) on its merged head "
                                f"{head_sha[:12]}, so no section can be proven reviewed; nothing ticked")
    return max(found)[2]


def original_grades(verdict: str, *, pr_number: int) -> dict[str, bool]:
    """Each graded identifier of the verdict's ONE complete ``### Deferred originals`` section: ``True`` when
    RESOLVED or DISMISSED (:data:`TICKABLE`). A missing, repeated or incomplete section refuses naming the PR."""
    return {ident: grade in TICKABLE for ident, grade in graded_rows(verdict, pr_number=pr_number).items()}


def _grade_evidence(verdict: str) -> list[str]:
    """What tells one unmappable verdict from another (hstack#5681): its originals heading, its INCOMPLETE rows, and
    each graded row's status and identifier (never its free text), so an identifier graded twice shows twice."""
    evidence: list[str] = []
    inside = False
    for line in unfenced_lines(verdict):
        heading = _HEADING_RE.match(line) is not None
        inside = heading or (inside and not line.startswith("#"))
        row = _GRADE_RE.match(line) if inside else None
        if row is not None:
            evidence.append(row.group(0).strip())
        elif heading or line.lstrip("- ").startswith("INCOMPLETE"):
            evidence.append(line.strip())
    return evidence


def graded_rows(verdict: str, *, pr_number: int) -> dict[str, str]:
    """Each graded identifier of the verdict's ONE complete ``### Deferred originals`` section and its grade. A
    missing, repeated or incomplete section refuses naming the PR (an unmappable verdict)."""
    from _own_pr_review_state_followup import parse_original_grades  # noqa: PLC0415 -- the classifier's reader

    # Completeness is the classifier's ONE rule (one heading, every numbered original graded once, no INCOMPLETE
    # row; hstack#5679): a second rule here let a `graded 1 of 2` verdict or an INCOMPLETE row tick.
    found = parse_original_grades(verdict)
    if not found.present:
        evidence = _grade_evidence(verdict)
        raise ThemeSectionError(f"PR #{pr_number}: its verdict carries no complete `### Deferred originals` section "
                                f"({found.graded} graded; {' | '.join(evidence) or 'no originals heading'}), so its "
                                "grades cannot be mapped to theme sections; nothing ticked")
    grades: dict[str, str] = {}
    inside = False
    for line in unfenced_lines(verdict):
        inside = _HEADING_RE.match(line) is not None or (inside and not line.startswith("#"))
        row = _GRADE_RE.match(line) if inside else None
        if row is not None:
            grades[row.group(2)] = row.group(1)
    return grades


def gh_pr_diff(repo: str, pr: int) -> str:
    """``gh pr diff`` byte for byte, for the gate and the watchdog: text mode makes a bare CR a line end, so ONE added
    line could forge a ledger line (#5906). A failed read raises naming the PR."""
    from gh_backoff import bytes_call, run_with_backoff  # noqa: PLC0415 -- only a dismissal reads a diff
    call = bytes_call(["gh", "pr", "diff", str(pr), "--repo", repo], 120)
    try:
        done = run_with_backoff(call, "gh pr diff", timeouts=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ThemeSectionError(f"cannot read the diff of {repo}#{pr}: {exc}") from exc
    if done.returncode != 0:
        raise ThemeSectionError(f"cannot read the diff of {repo}#{pr} (rc={done.returncode}): {done.stderr.strip()}")
    return done.stdout


def reviewed_dismissals(verdict: str, pr_body: str, read_diff: Callable[[], str],
                        read_comment: Callable[[str, int], Mapping[str, object]],
                        permissions: Callable[[str], Callable[[str], str]], *,
                        pr_number: int) -> tuple[frozenset[str], dict[str, str]]:
    """Re-check every DISMISSED grade of *verdict* live: the PR body acceptance, still hashing to the fingerprint the
    verdict recorded, and the ledger lines the diff adds (``_deferral_original_dismissal``). Returns the valid ids
    and ``{id: why refused}``. No DISMISSED grade reads nothing; a failed read raises."""
    from _deferral_original_dismissal import dismissal_problems, reviewed_fingerprint  # noqa: PLC0415

    ids = [ident for ident, grade in graded_rows(verdict, pr_number=pr_number).items() if grade == "DISMISSED"]
    if not ids:
        return frozenset(), {}
    problems = dismissal_problems(ids, pr_body, read_diff(), read_comment, permissions,
                                  reviewed=reviewed_fingerprint(verdict))
    return frozenset(ids) - frozenset(problems), problems


def checked_dismissals(verdict: str, grades: dict[str, bool], pr_body: str, read_diff: Callable[[], str],
                       read_comment: Callable[[str, int], Mapping[str, object]],
                       permissions: Callable[[str], Callable[[str], str]], *,
                       pr_number: int) -> tuple[frozenset[str], dict[str, str]]:
    """:func:`reviewed_dismissals`, with each refused id set not tickable in *grades* (the caller reports them)."""
    valid, problems = reviewed_dismissals(verdict, pr_body, read_diff, read_comment, permissions, pr_number=pr_number)
    for ident in problems:
        grades[ident] = False
    return valid, problems


def graded_heading(verdict: str) -> tuple[str, tuple[str, ...]]:
    """The inventory digest the verdict's ``### Deferred originals`` heading records, and the tracker identities it
    names (``owner/repo#N``, as the reviewer joined them). No heading refuses: nothing says what was graded."""
    for line in unfenced_lines(verdict):
        heading = _HEADING_RE.match(line)
        if heading is not None:
            return heading.group(4), tuple(name.strip().lower() for name in heading.group(3).split(","))
    raise ThemeSectionError("the verdict carries no `### Deferred originals` heading naming its inventory digest")


def graded_material(issue: Mapping[str, object], permission_for: Callable[[str], str], *, tracker: str,
                    parents: frozenset[int], upto: int, folded: Callable[[str], frozenset[tuple[int, str]]],
                    run_gh: Callable[[Sequence[str]], str]) -> str:
    """Tracker ``tracker``'s digest material as the review hashed it, rebuilt from ``issue`` (``gh issue view``) now:
    a per-parent TITLED tracker's body whole, whatever marker it quotes; a theme tracker's ``tracker_material`` of its
    first ``upto`` counted sections (the highest ordinal graded on it), read as the reviewer read them
    (``void_checked_bodies``: writer checked, past a partial's void seal, whose PR ``run_gh`` reads). Sections are
    append-only, so one appended after the review is past ``upto``; an edit inside it changes the material. A verdict
    digested before the reviewer read past a void seal graded only sections before it, whose ordinals are unchanged:
    it still matches. ``folded`` answers the moved sections from the WHOLE body: one may sit past ``upto``."""
    from _own_pr_review_state_manifest import ManifestError, theme_tracker_body  # noqa: PLC0415 -- the writer
    from _theme_inventory_scope import tracker_material  # noqa: PLC0415 -- the reviewer's own material

    title, body, comments = issue.get("title"), issue.get("body"), issue.get("comments")
    if not isinstance(title, str) or not isinstance(body, str):
        raise ThemeSectionError(f"tracker {tracker}: unreadable title or body; its graded material cannot be rebuilt")
    per_parent = per_parent_number(title) is not None or re.match(r"(?i)deferred .*findings from #\d", title)
    if per_parent or not is_theme_tracker(title, body):  # every per-parent title, of any severity
        return body
    if not isinstance(comments, list):
        raise ThemeSectionError(f"theme tracker {tracker}: `gh issue view` returned no comment list")
    try:
        counted, _sealed_by = counted_sections(void_checked_bodies(
            comments, permission_for, run_gh=run_gh, repo=tracker.rsplit("#", 1)[0], tracker=_number(tracker)))
        prefix = theme_tracker_body([section.body for section in counted[:upto]], limit=None, lenient=True)
        whole = theme_tracker_body([section.body for section in counted], limit=None, lenient=True)
        return tracker_material(prefix, theme=True, parents=parents, folded=folded(whole))
    except (ManifestError, ValueError) as exc:
        raise ThemeSectionError(f"theme tracker {tracker}: its graded sections cannot be rebuilt: {exc}") from exc


def require_graded_inventory(verdict: str, grades: Mapping[str, bool], pr_body: str,
                             read: Callable[[str], Mapping[str, object]],
                             permissions: Callable[[str], Callable[[str], str]], *, pr_number: int,
                             run_gh: Callable[[Sequence[str]], str]) -> None:
    """Refuse, naming the PR's sections and both digests, a tick whose trackers no longer hash to the inventory the
    verdict graded (hstack#5712). ``read`` answers ``gh issue view`` of a tracker identity, ``permissions(repo)`` the
    reader of a login's permission on that repository, ``run_gh`` a sealer PR; ``pr_body`` carries the ``Sections:``
    and fold lines the scope reads."""
    from _own_pr_review_state_followup import inventory_digest  # noqa: PLC0415 -- the classifier's digest
    from _theme_inventory_scope import pr_body_sections, sealed_section_counts, verified_folded  # noqa: PLC0415

    graded, trackers = graded_heading(verdict)
    parents, upto = pr_body_sections(pr_body), sealed_section_counts(grades)
    if parents is None:
        raise ThemeSectionError(f"PR #{pr_number}: its body names no `Sections:`; nothing ticked")
    rows = [(name, graded_material(read(name), permissions(name.rsplit("#", 1)[0]), tracker=name, parents=parents,
                                   upto=upto.get(name, 0), run_gh=run_gh, folded=lambda whole: verified_folded(
                                       pr_body, _number(name), whole,
                                       _destination_reader(name.rsplit("#", 1)[0], read, permissions, run_gh))))
            for name in trackers]
    now = inventory_digest(rows)
    if now != graded:
        named = ", ".join(f"#{parent}" for parent in sorted(parents))
        raise ThemeSectionError(
            f"PR #{pr_number}: the sections of {named} on {', '.join(trackers)} changed after its review graded them "
            f"(a section edited, or one added before the graded ones): the verdict graded inventory {graded}, the "
            f"trackers hash to {now} now; nothing ticked, a new review must grade them (hstack#5712)")


def _destination_reader(repo: str, read: Callable[[str], Mapping[str, object]],
                        permissions: Callable[[str], Callable[[str], str]],
                        run_gh: Callable[[Sequence[str]], str]) -> Callable[[int], str]:
    """A fold line's destination ``repo#number`` as the review read it (``void_checked_theme_body``)."""

    def body(number: int) -> str:
        name = f"{repo}#{number}"
        comments = read(name).get("comments")
        if not isinstance(comments, list):
            raise ThemeSectionError(f"fold destination {name}: `gh issue view` returned no comment list")
        try:
            return void_checked_theme_body(comments, permissions(repo), run_gh=run_gh, repo=repo, tracker=number)
        except ValueError as exc:  # ThemeSectionError and ManifestError are both one
            raise ThemeSectionError(f"fold destination {name}: {exc}") from exc

    return body


def _number(tracker: str) -> int:
    """The issue number of a tracker identity ``owner/repo#N``."""
    return int(tracker.rsplit("#", 1)[1])


def section_ids(tracker: str, counted: Sequence[Section]) -> dict[int, list[str]]:
    """Each readable ``counted`` section of tracker ``tracker`` (:func:`identity`) by comment index: its originals
    identifiers, read by its tracker-wide ordinal (``section_originals``). A section that cannot be read was never
    graded (the review refuses one in its scope), so it is left out and blocks no other tick."""
    from _own_pr_review_state_manifest import ManifestError, section_originals  # noqa: PLC0415 -- the writer

    found: dict[int, list[str]] = {}
    for ordinal, section in enumerate(counted, 1):
        try:
            found[section.index] = [f"{tracker}.{entry['id']}" for entry in section_originals(section, ordinal)]
        except ManifestError as exc:  # QTP #24125: an unreadable section outside the PR scope blocks no tick
            print(f"theme tracker {tracker}: section {ordinal} (parent #{section.parent}, Source SHA "
                  f"{section.source_sha[:12]}) cannot be read, so it is not ticked: {exc}", file=sys.stderr)
    return found


def reviewed_indexes(grades: Mapping[str, bool], tracker: str, counted: Sequence[Section]) -> frozenset[int]:
    """The comment indexes of the :func:`section_ids` sections EVERY original of which ``grades`` marks tickable."""
    return frozenset(index for index, ids in section_ids(tracker, counted).items()
                     if ids and all(grades.get(ident) is True for ident in ids))


def dismissed_counts(dismissed: frozenset[str], tracker: str, counted: Sequence[Section]) -> dict[int, int]:
    """How many originals of each :func:`section_ids` section are in *dismissed*, by comment index (non-zero only)."""
    counts = {index: sum(ident in dismissed for ident in ids) for index, ids in section_ids(tracker, counted).items()}
    return {index: count for index, count in counts.items() if count}


def sections_to_tick(state: SectionState, declared: Iterable[int], reviewed: frozenset[int]) -> tuple[Section, ...]:
    """The open sections of ``declared`` parents on ``state``'s tracker that the review graded RESOLVED."""
    wanted = frozenset(declared)
    return tuple(s for s in state.open_sections if s.parent in wanted and s.index in reviewed)


def tick_read_back(after: SectionState, ticked: Sequence[Section]) -> bool:
    """Whether every ticked section reads back as covered (a tick by another token is ignored by every reader)."""
    return all((s.parent, s.index) in after.covered for s in ticked)


#: The fixed-on-main ledger section of a verdict (``_deferral_original_main_fix``, founders' decision 2026-12-21).
_LEDGER_HEADING_RE = re.compile(r"^### Fixed-on-main ledger \(proven \d+ of \d+\)\s*$")
_LEDGER_ROW_RE = re.compile(r"^- (PROVEN|UNPROVEN) \[([^\]\s]+)\] (?:section-sha256=([0-9a-f]{64}) )?")


def ledger_proven(verdict: str) -> dict[str, str]:
    """``{original: its section's digest}`` of every original a PASS verdict's ``### Fixed-on-main ledger`` proves
    fixed on main (its ``PROVEN`` rows; a row without ``section-sha256=`` reads ``""``, which matches no section); a
    FAIL verdict, or one with no such section or two, proves none."""
    lines = unfenced_lines(verdict)
    heads = [line for line in lines if VERDICT_RE.match(line) is not None]
    if not heads or not heads[0].startswith("## Agent Review — PASS"):
        return {}
    if sum(_LEDGER_HEADING_RE.match(line) is not None for line in lines) != 1:
        return {}
    proven: dict[str, str] = {}
    inside = False
    for line in lines:
        inside = _LEDGER_HEADING_RE.match(line) is not None or (inside and not line.startswith("#"))
        row = _LEDGER_ROW_RE.match(line) if inside else None
        if row is not None and row.group(1) == "PROVEN":
            proven[row.group(2)] = row.group(3) or ""
    return proven


def require_ledger_digests(proven: Mapping[str, str], read: Callable[[str], Mapping[str, object]],
                           permissions: Callable[[str], Callable[[str], str]], *, pr_number: int,
                           run_gh: Callable[[Sequence[str]], str]) -> None:
    """Refuse, naming the original, a ledger tick whose tracker section no longer hashes to the digest its PROVEN
    row carries (``_deferral_original_main_fix.section_digest``): a finding edited after the review keeps its
    ordinal, never its digest. ``read`` answers ``gh issue view`` of a tracker identity, ``permissions(repo)`` the
    writer check of that repository; the sections are numbered by the runner's own reader, past a partial's void
    seal (``_theme_void_bodies.void_checked_section_state``, whose sealer reads go through *run_gh*)."""
    from _deferral_original_main_fix import section_digest  # noqa: PLC0415 -- the runner's digest, one definition

    for ident, digest in sorted(proven.items()):
        tracker, ordinal = ident.rsplit(".", 2)[:2]
        comments = read(tracker).get("comments")
        if not isinstance(comments, list):
            raise ThemeSectionError(f"PR #{pr_number}: tracker {tracker}: `gh issue view` returned no comment list")
        owner_repo, number = tracker.rsplit("#", 1)
        counted = void_checked_section_state(comments, permissions(owner_repo), run_gh=run_gh, repo=owner_repo,
                                             tracker=int(number)).counted
        index = int(ordinal)
        if not 1 <= index <= len(counted) or section_digest(counted[index - 1].body) != digest:
            raise ThemeSectionError(
                f"PR #{pr_number}: the fixed-on-main ledger proved {ident} against section {ordinal} of {tracker} "
                f"as it hashed at the review ({digest[:12] or 'no digest'}), and that section is now missing or "
                "changed; nothing ticked (re-review the ledger PR)")


def grades_originals(verdict: str) -> bool:
    """Whether *verdict* carries a ``### Deferred originals`` heading (a reviewer that grades no original, as
    hstack's own, writes none: its ticks come from the fixed-on-main ledger alone)."""
    return any(_HEADING_RE.match(line) is not None for line in unfenced_lines(verdict))


def issue_open(row: Mapping[str, object], tracker: int) -> bool:
    """Whether ``gh issue view`` *row* of tracker ``tracker`` reads OPEN (CLOSED: False); any other state is
    unreadable and raises, naming it (hstack#6951: a closed tracker is never ticked nor closed again)."""
    state = row.get("state")
    if state not in ("OPEN", "CLOSED"):
        raise ThemeSectionError(f"theme tracker #{tracker}: `gh issue view` answered state {state!r}, neither OPEN "
                                "nor CLOSED, so whether it is still open is unknown")
    return state == "OPEN"


def close_when_done(run_gh: Callable[[list[str]], str], repo: str, tracker: int, after: SectionState, pr_number: int,
                    view: Callable[..., Mapping[str, object]], permission_for: Callable[[str], str]
                    ) -> tuple[str, SectionState]:
    """Close theme tracker ``tracker`` once EVERY counted section reads ticked (founders' decision 2026-12-21), on
    *after* AND on the final read right before the close (hstack#6951: a section another deferral appended between
    the tick and the close keeps it open); an open section, or a tracker already closed, leaves it. The suffix of
    the watchdog tick report, and the last state counted. *view*: ``gh issue view`` of ``(run_gh, repo=, number=)``."""
    if not after.counted or after.open_parents or after.open_sections:
        return "", after
    latest = view(run_gh, repo=repo, number=tracker)
    if not issue_open(latest, tracker):
        return "", after
    comments = latest.get("comments")
    if not isinstance(comments, list):
        raise ThemeSectionError(f"theme tracker #{tracker}: `gh issue view` returned no comment list; not closed")
    # Past a partial's void seal, as the append path counts: a later section, or an unreadable sealer, stops the close.
    now = void_checked_section_state(comments, permission_for, run_gh=run_gh, repo=repo, tracker=tracker)
    if not now.counted or now.open_parents or now.open_sections:
        return "; tracker left open (a section was added before the close)", now
    run_gh(["issue", "close", str(tracker), "--repo", repo, "--reason", "completed", "--comment",
            f"Every counted section of this tracker is ticked done (the last by #{pr_number}); closed by the Medium "
            "Defer Watchdog. A new deferral of this theme files a new tracker."])
    return "; tracker closed (every counted section done)", now
