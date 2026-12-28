"""``backlog`` section: the repository's open issues and open PRs, graded.

OPERATOR request 2026-11-15 (hstack#4379): an open issue with no open PR is a FAIL, an open issue with a PR a WARN, an
open PR a FAIL, then ~10:05 Paris: a draft PR is one more FAIL. Corrected the same evening (hstack#4410): ONE ROW PER
ITEM, so the section's FAIL, WARN and PASS counts equal the item counts. ``backlog_issue/<N>``: FAIL with no open PR on
it, WARN with one. ``backlog_pr/<N>``: FAIL per open PR. ``backlog_draft/<N>``: one more FAIL per draft. A kind with no
item is one PASS row (``backlog_issues``, ``backlog_prs``, ``backlog_drafts``). Every open issue and PR counts, whatever
its label; the open trackers of one THEME count once, as ``backlog_theme/<theme>`` (``backlog_themes``). A per-parent
deferral tracker differs only in its ACTION (hstack#4980): it never offers a hand close, because the Medium Defer
Watchdog re-files a tracker closed without a merged PR and its audit step fails on it. ``issues_tracker_tail/<N>``
(``backlog_tracker_tail``, consumer-port row d2) also FAILs a tracker over 24 h that no PR's TEXT names, a sidebar link
notwithstanding.

An open PR ADDRESSES issue #N by one of three signals, and the row names which matched. PRIMARY: GitHub lists
#N in the PR's ``closingIssuesReferences`` (its own parse of the closing keywords plus the sidebar links, so
exactly what closes the issue on merge). SECOND (hstack#4393, QTP port feedback): the PR body has a WHOLE LINE
``Addresses #N`` or ``Addresses #N, #M and #K`` (case-sensitive key, numbers of THIS repository), for a repository
whose ``issues.agent_close`` is ``ledger_pr``: its code PRs write a closing keyword only when they carry the issue's
own ledger row (hstack#5790); otherwise a reviewed ledger PR closes the issue.
THIRD (hstack#4468): an OPEN PR of ANOTHER repository, read from the issue's cross-references, so an hstack issue
fixed in the consumers (a retired-file prune, a sync) is not FAIL while its PRs are in flight: ``closes`` when
GitHub says the PR will close the issue, ``addresses`` when a body line starts ``Addresses <owner>/<repo>#N``.
One GraphQL query (paginated at 100) reads both listings; it goes through the board's counted and
cached reader. An unreadable answer, a partial one or ``--offline`` with no cached answer is
UNKNOWN naming why (OPERATOR ruling 2026-11-15 on hstack#4381: UNKNOWN exits 2), never a PASS.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from _own_pr_review_state_followup import unfenced_lines
from deferral_tracker_probe import TRACKER_BODY_MARKER, TRACKER_LABEL_CANONICAL, TRACKER_TITLE_PREFIXES

from check_platform import backlog_runless, backlog_theme_cap, backlog_themes, backlog_tracker_tail
from check_platform.context import Context
from check_platform.rows import MeasureError, Row, Status, unknown_row

SECTION = "backlog"
PLACE = 10
ROW_ISSUE = "backlog_issue"
ROW_PR = "backlog_pr"
ROW_DRAFT = "backlog_draft"
ROW_ISSUES = "backlog_issues"
ROW_PRS = "backlog_prs"
ROW_DRAFTS = "backlog_drafts"
TARGET_ISSUE = "every open issue is closed or addressed by a merged PR, none left waiting"
TARGET_PR = "no open PR"
TARGET_DRAFT = "no open PR is a draft"
PAGE = 100
REFERENCES = 50
#: Cross-references read per open issue; more is refused as partial. Measured 2026-11-17: the most on any open
#: issue of four fleet repositories was 24.
XREFS = 100
MAX_PAGES = 50
TITLE_CHARS = 60
COMMAND = "gh api graphql"
QUERY = """
query($owner: String!, $name: String!, $issuesAfter: String, $prsAfter: String,
      $wantIssues: Boolean!, $wantPrs: Boolean!) {
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, first: 100, after: $issuesAfter) @include(if: $wantIssues) {
      nodes {
        number title body createdAt
        labels(first: """ + str(backlog_runless.LABELS) + """) { nodes { name } pageInfo { hasNextPage } }
        timelineItems(itemTypes: [CROSS_REFERENCED_EVENT], first: 100) {
          nodes {
            ... on CrossReferencedEvent {
              willCloseTarget
              source { ... on PullRequest { number state title body repository { nameWithOwner } } }
            }
          }
          pageInfo { hasNextPage }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
    pullRequests(states: OPEN, first: 100, after: $prsAfter) @include(if: $wantPrs) {
      nodes {
        number title isDraft body
        """ + backlog_runless.FIELDS + """
        closingIssuesReferences(first: 50) {
          nodes { number repository { nameWithOwner } }
          pageInfo { hasNextPage }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

#: The two ways an open PR addresses an issue; the first is GitHub's own parse and wins when both match.
SIGNAL_CLOSES = "closes"
SIGNAL_ADDRESSES = "addresses"
#: A whole body line ``Addresses #N``, or a list of them; trailing blanks and a CRLF body are tolerated. A reference
#: into another repository (``Addresses o/r#N``) has no ``#`` right after the space, so it never matches.
ADDRESSES_LINE = re.compile(r"^Addresses (#\d+(?:(?:, ?|,? and )#\d+)*)[ \t\r]*$", re.MULTILINE)
#: A body line of ANOTHER repository's PR that STARTS ``Addresses <owner>/<repo>#N`` (case-sensitive key). Text after
#: the number is allowed, because a consumer PR that is one part of an hstack issue says so on that line ("(part 2
#: of 3 for <repo>)"); ``(?!\d)`` keeps #70 from matching #7.
CROSS_ADDRESSES_LINE = re.compile(r"^Addresses ([\w.-]+/[\w.-]+)#(\d+)(?!\d)", re.MULTILINE)
#: The Rule 3 field, ``**Source SHA:** `<sha>```, opening a line outside any code fence; an annotation may follow
#: the SHA ("(reviewed head)"). The bare marker also occurs in prose that quotes it ("the template prints **Source
#: SHA:** before the commit") and in a fenced template example, neither of which names a tracker (hstack#4982).
#: At most three leading spaces and no tab: four spaces or a tab open a CommonMark indented code block, which is an
#: example as well (hstack#4986).
SOURCE_SHA_FIELD = re.compile(rf" {{0,3}}{re.escape(TRACKER_BODY_MARKER)}[ \t]*`[0-9a-fA-F]{{7,40}}`")

TARGETS = ((ROW_ISSUES, TARGET_ISSUE), (ROW_PRS, TARGET_PR), (ROW_DRAFTS, TARGET_DRAFT))

ACTION_UNADDRESSED = ("open the PR that closes it (a closing keyword, the sidebar link or an `Addresses #N` body "
                      "line), or close the issue with the reason")
ACTION_ADDRESSED = ("drive the named PR to merge: a `closes` PR closes the issue; once an `addresses` PR lands, the "
                    "ledger PR closes it, or close it with the reason when its last part lands")
#: hstack#4980: on TVM, ACTION_UNADDRESSED got tracker #338 closed by hand although #339 had fixed its finding. The
#: Medium Defer Watchdog then filed #341 for the same deferral, and its audit step failed on main. Only a merged
#: closing PR or a reviewed disposition record discharges a deferral, so a tracker's row names those two exits.
ACTION_TRACKER = ("never close a deferral tracker by hand: the Medium Defer Watchdog re-files one closed without a "
                  "merged PR, and its audit fails. Fix the finding in a PR that closes it or, when it is already "
                  "fixed, land a doc-only `docs/dispositions/<N>-<slug>.md` record")


@dataclass(frozen=True)
class Item:
    number: int
    title: str
    draft: bool = False
    #: A deferral tracker, named as ``deferral_tracker_probe`` names one: by the producers' title, the label only they
    #: apply or the Rule 3 ``**Source SHA:**`` body line. Only an issue's ACTION reads it (hstack#4980, #4982).
    tracker: bool = False
    created: str = ""  # an issue's createdAt, for a theme's oldest age; empty for a PR


@dataclass(frozen=True)
class Closer:
    """One open PR on one issue, and the signal that says so."""

    pr: int
    signal: str
    #: ``owner/name`` of the PR's repository when it is ANOTHER one (hstack#4468); empty for this repository.
    repo: str = ""


@dataclass(frozen=True)
class Backlog:
    issues: tuple[Item, ...]
    prs: tuple[Item, ...]
    #: issue number -> the open PRs that close or address it, in listing order, each with its signal.
    closers: dict[int, tuple[Closer, ...]]
    #: Each open PR's head, in listing order, for the ``backlog_no_ci_run`` rows (hstack#4631).
    heads: tuple[backlog_runless.Head, ...] = ()
    #: The open deferral trackers older than 24 h, each with the PRs naming it (``issues_tracker_tail``, consumer-port row d2).
    tail: tuple[backlog_tracker_tail.Tracker, ...] = ()


def _fail(detail: str) -> MeasureError:
    return MeasureError(COMMAND, detail)


def _int(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _fail(f"{what} is not an integer: {value!r}")
    return value


def _objects(value: object, what: str) -> list[dict[str, object]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise _fail(f"{what} is not a list of objects")
    return value


def _page(answer: object, key: str) -> tuple[list[dict[str, object]], str | None]:
    """The nodes of one connection and the cursor of the next page (``None`` on the last)."""
    if not isinstance(answer, dict):
        raise _fail(f"answer is not a JSON object: {answer!r}"[:300])
    if answer.get("errors"):
        raise _fail(f"GraphQL errors: {answer['errors']!r}"[:300])
    data = answer.get("data")
    repository = data.get("repository") if isinstance(data, dict) else None
    connection = repository.get(key) if isinstance(repository, dict) else None
    if not isinstance(connection, dict):
        raise _fail(f"no repository.{key} in the answer (repository missing or unreadable)")
    info = connection.get("pageInfo")
    if not isinstance(info, dict):
        raise _fail(f"repository.{key} carries no pageInfo")
    cursor = info.get("endCursor")
    if info.get("hasNextPage") is True and not isinstance(cursor, str):
        raise _fail(f"repository.{key} has a next page but no cursor")
    nodes = _objects(connection.get("nodes"), f"repository.{key}.nodes")
    return nodes, cursor if info.get("hasNextPage") is True else None


def _closed_by(pr: dict[str, object], repo: str) -> list[int]:
    """The issue numbers of THIS repository that the PR closes; a truncated reference list is refused."""
    refs = pr.get("closingIssuesReferences")
    if not isinstance(refs, dict):
        raise _fail(f"PR #{pr.get('number')} carries no closingIssuesReferences")
    info = refs.get("pageInfo")
    if isinstance(info, dict) and info.get("hasNextPage") is True:
        raise _fail(f"PR #{pr.get('number')} closes more than {REFERENCES} issues; the list is partial")
    out: list[int] = []
    for ref in _objects(refs.get("nodes"), "closingIssuesReferences.nodes"):
        home = ref.get("repository")
        name = home.get("nameWithOwner") if isinstance(home, dict) else None
        if isinstance(name, str) and name.lower() == repo.lower():
            out.append(_int(ref.get("number"), "closing issue number"))
    return out


def _addressed_by(pr: dict[str, object]) -> list[int]:
    """The issue numbers a ``Addresses #N`` whole line of the PR body names (same repository by construction)."""
    body = pr.get("body")
    if not isinstance(body, str):
        raise _fail(f"PR #{pr.get('number')} carries no body text (got {body!r})")
    return [int(n) for line in ADDRESSES_LINE.findall(body) for n in re.findall(r"\d+", line)]


def _foreign_closer(event: dict[str, object], issue: int, repo: str) -> Closer | None:
    """The OPEN PR of ANOTHER repository one cross-reference names, when it closes or addresses issue #``issue``.

    A cross-reference from an issue (an empty ``source``), a merged or closed PR, a PR of this repository (graded
    by its own two signals) or a mere mention counts for nothing.
    """
    source = event.get("source")
    if not isinstance(source, dict) or source.get("state") != "OPEN":
        return None
    home = source.get("repository")
    name = home.get("nameWithOwner") if isinstance(home, dict) else None
    if not isinstance(name, str):
        raise _fail(f"an open PR cross-referencing issue #{issue} carries no repository name")
    if name.lower() == repo.lower():
        return None
    pr = _int(source.get("number"), "cross-referencing PR number")
    if event.get("willCloseTarget") is True:
        return Closer(pr, SIGNAL_CLOSES, name)
    body = source.get("body")
    if not isinstance(body, str):
        raise _fail(f"PR {name}#{pr} carries no body text (got {body!r})")
    wanted = (repo.lower(), str(issue))
    if any((target.lower(), number) == wanted for target, number in CROSS_ADDRESSES_LINE.findall(body)):
        return Closer(pr, SIGNAL_ADDRESSES, name)
    return None


def _is_tracker(issue: dict[str, object]) -> bool:
    """Whether an open issue is a deferral tracker; a truncated or missing label list or body is refused, not guessed.

    The Rule 3 ``**Source SHA:**`` field opening an unfenced line names a tracker that was renamed AND lost its label
    (hstack#4982); the marker quoted in prose or in a fenced example does not.
    """
    number = _int(issue.get("number"), "issue number")
    labels = backlog_runless._nodes(issue.get("labels"), f"issue #{number} labels", backlog_runless.LABELS)
    body = issue.get("body")
    if not isinstance(body, str):
        raise _fail(f"issue #{number} carries no body text (got {body!r})")
    if any(label.get("name") == TRACKER_LABEL_CANONICAL for label in labels):
        return True
    if str(issue.get("title", "")).startswith(TRACKER_TITLE_PREFIXES):
        return True
    return any(SOURCE_SHA_FIELD.match(line) for line in unfenced_lines(body))


def _foreign_closers(issue: dict[str, object], repo: str) -> list[Closer]:
    """Each open PR of another repository on the issue, once, ``closes`` winning over ``addresses``."""
    number = _int(issue.get("number"), "issue number")
    events = issue.get("timelineItems")
    if not isinstance(events, dict):
        raise _fail(f"issue #{number} carries no timelineItems")
    info = events.get("pageInfo")
    if isinstance(info, dict) and info.get("hasNextPage") is True:
        raise _fail(f"issue #{number} has more than {XREFS} cross-references; the list is partial")
    found = [closer for event in _objects(events.get("nodes"), "timelineItems.nodes")
             if (closer := _foreign_closer(event, number, repo)) is not None]
    once: dict[tuple[str, int], Closer] = {}
    for closer in sorted(found, key=lambda c: c.signal != SIGNAL_CLOSES):
        once.setdefault((closer.repo, closer.pr), closer)
    return list(once.values())


def _fetch(ctx: Context) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    owner, _, name = ctx.repo.partition("/")
    issues: list[dict[str, object]] = []
    prs: list[dict[str, object]] = []
    after: dict[str, str | None] = {"issues": None, "prs": None}
    wanted = {"issues": True, "prs": True}
    for _ in range(MAX_PAGES):
        variables: dict[str, str | bool] = {"owner": owner, "name": name, "wantIssues": wanted["issues"],
                                            "wantPrs": wanted["prs"]}
        variables.update({f"{key}After": cursor for key, cursor in after.items() if cursor})
        answer = ctx.gh.graphql(QUERY, variables)
        for key, store, field in (("issues", issues, "issues"), ("prs", prs, "pullRequests")):
            if wanted[key]:
                nodes, after[key] = _page(answer, field)
                store += nodes
                wanted[key] = after[key] is not None
        if not any(wanted.values()):
            return issues, prs
    raise _fail(f"more than {MAX_PAGES} pages of {PAGE}; the listing may be partial")


def read(ctx: Context) -> Backlog:
    """Every open issue and open PR of the repository, with which PR closes or addresses which issue."""
    raw_issues, raw_prs = _fetch(ctx)
    closers: dict[int, list[Closer]] = {}
    prs: list[Item] = []
    for pr in raw_prs:
        number = _int(pr.get("number"), "PR number")
        prs.append(Item(number, str(pr.get("title", "")), pr.get("isDraft") is True))
        closed = _closed_by(pr, ctx.repo)
        signals = [(issue, SIGNAL_CLOSES) for issue in closed]
        signals += [(issue, SIGNAL_ADDRESSES) for issue in dict.fromkeys(_addressed_by(pr)) if issue not in closed]
        for issue, signal in signals:
            closers.setdefault(issue, []).append(Closer(number, signal))
    for raw in raw_issues:
        for closer in _foreign_closers(raw, ctx.repo):
            closers.setdefault(_int(raw.get("number"), "issue number"), []).append(closer)
    issues = tuple(Item(_int(i.get("number"), "issue number"), str(i.get("title", "")), tracker=_is_tracker(i),
                        created=str(i.get("createdAt", ""))) for i in raw_issues)
    heads = tuple(backlog_runless.head(pr, item.number, ctx.board.pr_ci_workflow) for pr, item in zip(raw_prs, prs))
    tail = (backlog_tracker_tail.tail(raw, item.number, ctx.repo, ctx.now, raw_prs)
            for raw, item in zip(raw_issues, issues) if item.tracker)
    return Backlog(issues, tuple(prs), {n: tuple(v) for n, v in closers.items()}, heads,
                   tuple(t for t in tail if t is not None))


def _short(title: str) -> str:
    title = " ".join(title.split())
    return title if len(title) <= TITLE_CHARS else title[: TITLE_CHARS - 1] + "…"


def _row(row_id: str, status: Status, value: str, target: str, action: str) -> Row:
    """PASS carries no action; any other grade names the one to take now."""
    return Row(row_id, SECTION, status, value, target, (), "" if status is Status.PASS else action)


def _closers(closers: tuple[Closer, ...]) -> str:
    """``PR #3 closes, PR o/consumer#5 addresses``: each PR with the signal that matched, another repository named."""
    return ", ".join(f"PR {c.repo}#{c.pr} {c.signal}" for c in closers)


def _grade(backlog: Backlog, number: int) -> tuple[Status, str]:
    """An open issue's status and its reading, a theme tracker's included."""
    closers = backlog.closers.get(number)
    return (Status.WARN, _closers(closers)) if closers else (Status.FAIL, "no open PR closes or addresses it")


def _issue_row(issue: Item, status: Status, reading: str) -> Row:
    actions = {Status.FAIL: (ACTION_UNADDRESSED, ACTION_TRACKER),
               Status.WARN: (ACTION_ADDRESSED, f"drive the named PR to merge; {ACTION_TRACKER}")}
    value = f"#{issue.number} {_short(issue.title)}{backlog_themes.flag(issue.title)}: {reading}"
    return _row(f"{ROW_ISSUE}/{issue.number}", status, value, TARGET_ISSUE, actions[status][issue.tracker])


def _issue_rows(backlog: Backlog) -> list[Row]:
    singles = [issue for issue in backlog.issues if backlog_themes.theme_of(issue.title) is None]
    if singles:
        return [_issue_row(issue, *_grade(backlog, issue.number)) for issue in singles]
    besides = " besides the theme trackers (backlog_theme rows)" if backlog.issues else ""
    return [_row(ROW_ISSUES, Status.PASS, f"no open issue{besides}", TARGET_ISSUE, "")]


def _pr_rows(backlog: Backlog) -> list[Row]:
    if not backlog.prs:
        return [_row(ROW_PRS, Status.PASS, "no open PR", TARGET_PR, "")]
    return [_row(f"{ROW_PR}/{p.number}", Status.FAIL, f"#{p.number} {_short(p.title)}", TARGET_PR,
                 "drive the PR to merge, or close it with the reason") for p in backlog.prs]


def _draft_rows(backlog: Backlog) -> list[Row]:
    drafts = [p for p in backlog.prs if p.draft]
    if not drafts:
        return [_row(ROW_DRAFTS, Status.PASS, "no open PR is a draft", TARGET_DRAFT, "")]
    return [_row(f"{ROW_DRAFT}/{p.number}", Status.FAIL, f"#{p.number} {_short(p.title)} is a draft", TARGET_DRAFT,
                 "mark the draft ready for review or close it with the reason: a draft is never an acceptable PR")
            for p in drafts]


def rows(backlog: Backlog) -> list[Row]:
    """One row per open issue but the theme trackers, per open PR and per draft; one PASS row for an empty kind."""
    return [*_issue_rows(backlog), *_pr_rows(backlog), *_draft_rows(backlog)]


def collect(ctx: Context) -> list[Row]:
    """One read. A failed read is UNKNOWN, one row per kind (exit 2, a stderr line), like ``guarded``.

    The ``issues_tracker_tail`` rows (consumer-port row d2) and the ``backlog_no_ci_run`` rows (hstack#4631) grade the same
    answer, so they add no GitHub call."""
    try:
        reading = read(ctx)
    except Exception as exc:  # reported loudly as UNKNOWN rows, never swallowed
        targets = (*TARGETS, (backlog_tracker_tail.ROW, backlog_tracker_tail.TARGET),
                   (backlog_theme_cap.ROW, backlog_theme_cap.TARGET),
                   (backlog_runless.ROW_NONE, backlog_runless.target(ctx)))
        return [unknown_row(row_id, SECTION, target, exc) for row_id, target in targets]
    return [*rows(reading), *backlog_themes.rows(ctx, reading.issues, lambda number: _grade(reading, number)),
            *backlog_tracker_tail.rows(ctx.now, reading.tail), *backlog_runless.rows(ctx, reading.heads),
            *backlog_themes.cap_rows(ctx, reading.issues)]
