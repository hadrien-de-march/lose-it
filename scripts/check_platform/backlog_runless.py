"""``backlog`` rows ``backlog_no_ci_run/<N>``: a ready PR whose head has had no CI run for longer than a bound.

hstack#4631, ported from a consumer repository's retrospective (finding F8): two ready-for-review PRs had no CI run
created on their head for 21 h, and no watcher, board row or daemon reported it. ``backlog_pr/<N>`` FAILs every open
PR alike, so it never said which ones were waiting on a run that did not exist.

A head HAS a CI run when one GitHub Actions check suite of the head commit is a run of ``check_platform.pr_ci_workflow``
(``ci.yml``) from a PR-shaped event (``pull_request``, ``pull_request_target`` or the documented ``workflow_dispatch``
re-check), whatever its status: a run that exists is graded by its own checks and by Agent Review. A ``push`` run (a
backstop workflow) is not PR CI. The suite must belong to THIS PR: its branch is the PR's head branch, so two open
PRs sharing a head SHA are not both credited by one PR's run (hstack#4866); a suite GitHub reports without a branch
(a fork head) cannot be attributed and is credited as before. A run that never started is NO run (hstack#4881): a
``STARTUP_FAILURE`` suite, or one COMPLETED with zero check runs, ran no job, and its head FAILs past the bound with
the ``workflow_dispatch`` re-check as the action. That re-check is offered only for a head GitHub confirms is in
the base repository (``isCrossRepository`` false): a dispatch resolves its ``--ref`` in the base repository, so for
a fork head it would run a same-named base branch, never the PR head, and the action names that limit instead. A
COMPLETED suite whose ``checkRuns.totalCount`` is missing or not a count makes the rows UNKNOWN: an unknown count is
no evidence that a job started. Every dynamic argument of the displayed command is shell-quoted, so a branch name
such as ``feat;docs`` stays one ``--ref`` argument. Drafts (``backlog_draft/<N>`` already FAILs them) and PRs
held with the operator's ``do-not-merge`` label are left out.

A stacked PR, one whose base is not the measured branch (``deploy_evidence`` ``branch``, the one base ``ci.yml``'s
``pull_request`` trigger serves), is runless BY DESIGN: ``ci.yml`` never runs for it, the watchdog and the push
backstop skip it, and ``stacked-pr/notice`` reports it (hstack#5109). It is left out too, and the PASS row names it,
so it never vanishes (hstack#5287). A PR whose ``baseRefName`` is missing or blank makes the rows UNKNOWN: it is
never guessed stacked. Once its base merges and GitHub retargets it to the measured branch, it is an ordinary PR,
whose clock starts at that retarget (its ``BaseRefChangedEvent``) at the earliest.

The bound runs from when the head APPEARED, as far as GitHub records it: the latest of the PR's creation, its last
ready-for-review, force-push or base-change event and the head commit's committer date. GitHub no longer reports a
commit's push time (``pushedDate`` reads null), so a commit pushed long after it was committed starts its clock early:
such a head FAILs sooner than the bound, never later.

The data comes from the ``backlog`` section's ONE GraphQL query (:data:`FIELDS` is spliced into it), so these rows
add no GitHub call. The board only detects: nothing here dispatches, reruns or pushes. Unlike
``pr-ci-observability-watchdog.yml``, which dispatches CI and reports by turning its own scheduled run red, these
rows carry a bound and an action.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from shlex import quote

from check_platform.context import Context, parse_instant
from check_platform.rows import MeasureError, Row, Status

SECTION = "backlog"
ROW = "backlog_no_ci_run"
ROW_NONE = "backlog_no_ci_runs"
COMMAND = "gh api graphql"
#: The fleet's operator hold label: a held PR waits on purpose, whatever its CI.
HOLD_LABEL = "do-not-merge"
#: The events whose runs are PR CI. ``workflow_dispatch`` is the documented re-check of a PR head.
PR_EVENTS = frozenset({"pull_request", "pull_request_target", "workflow_dispatch"})
LABELS = 50
SUITES = 50
TITLE_CHARS = 60
#: The PR fields these rows read, spliced into the ``backlog`` query's ``pullRequests`` nodes.
FIELDS = f"""createdAt mergeable headRefName baseRefName isCrossRepository
        labels(first: {LABELS}) {{ nodes {{ name }} pageInfo {{ hasNextPage }} }}
        timelineItems(itemTypes: [READY_FOR_REVIEW_EVENT, HEAD_REF_FORCE_PUSHED_EVENT, BASE_REF_CHANGED_EVENT],
                      last: 1) {{
          nodes {{ ... on ReadyForReviewEvent {{ createdAt }} ... on HeadRefForcePushedEvent {{ createdAt }}
            ... on BaseRefChangedEvent {{ createdAt }} }}
        }}
        commits(last: 1) {{ nodes {{ commit {{ oid committedDate
          checkSuites(first: {SUITES}) {{
            nodes {{ status conclusion branch {{ name }} checkRuns(first: 1) {{ totalCount }}
              workflowRun {{ event file {{ path }} }} }} pageInfo {{ hasNextPage }}
          }}
        }} }} }}"""


@dataclass(frozen=True)
class Head:
    """One open PR's head, as these rows grade it."""

    pr: int
    title: str
    sha: str
    #: When the head appeared, as far as GitHub records it (see the module docstring).
    since: datetime
    #: GitHub's ``mergeable``: ``MERGEABLE``, ``CONFLICTING`` or ``UNKNOWN`` (not computed yet).
    mergeable: str
    has_run: bool
    held: bool
    draft: bool
    #: The PR's head branch, named in the re-check command.
    branch: str = ""
    #: The head's only PR CI runs never started a job (hstack#4881): the re-check dispatch is the repair.
    jobless: bool = False
    #: GitHub confirms the head is in the base repository (``isCrossRepository`` false): only then can a
    #: ``workflow_dispatch`` re-check resolve the head branch.
    same_repository: bool = False
    #: The PR's base branch: one other than the measured branch is a stacked PR, runless by design (hstack#5287).
    base: str = ""


def _fail(detail: str) -> MeasureError:
    return MeasureError(COMMAND, detail)


def _nodes(connection: object, what: str, limit: int) -> list[dict[str, object]]:
    """The nodes of a connection; a truncated one is refused, so nothing is graded off a partial list."""
    if not isinstance(connection, dict):
        raise _fail(f"{what} is missing from the answer")
    info = connection.get("pageInfo")
    if isinstance(info, dict) and info.get("hasNextPage") is True:
        raise _fail(f"{what} has more than {limit} entries; the list is partial")
    nodes = connection.get("nodes")
    if not isinstance(nodes, list) or not all(isinstance(node, dict) for node in nodes):
        raise _fail(f"{what} carries no list of nodes")
    return nodes


def _instant(value: object, what: str) -> datetime:
    if not isinstance(value, str):
        raise _fail(f"{what} is not a timestamp: {value!r}")
    return parse_instant(value)


def _is_ci_run(suite: dict[str, object], workflow: str, branch: str) -> bool:
    """A run of ``workflow`` from a PR event on THIS PR's head branch (hstack#4866), whatever its status."""
    run = suite.get("workflowRun")
    if not isinstance(run, dict):
        return False
    file = run.get("file")
    path = file.get("path") if isinstance(file, dict) else None
    ref = suite.get("branch")
    name = ref.get("name") if isinstance(ref, dict) else None
    mine = name is None or name == branch
    return run.get("event") in PR_EVENTS and path == f".github/workflows/{workflow}" and mine


def _code_span(text: str) -> str:
    """One Markdown code span holding ``text`` literally: its fence is one backtick longer than the longest run in it.

    A shell-quoted branch may itself contain backticks (Git allows them), which would close a one-backtick span.
    """
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _ran_no_job(suite: dict[str, object], number: int) -> bool:
    """A suite that never started a job: GitHub's startup failure, or completed with zero check runs (hstack#4881).

    A COMPLETED suite whose check-run count is missing or not a count raises: an unknown count proves neither that
    a job ran nor that none did, so it is never graded as a run (row UNKNOWN, naming the PR and the field).
    """
    status = suite.get("status")
    if not isinstance(status, str) or not status.strip():  # checked first, a startup failure included (#5021)
        raise _fail(f"PR #{number} CI suite has an invalid status: {status!r}")
    if suite.get("conclusion") == "STARTUP_FAILURE":
        return True
    if status != "COMPLETED":
        return False
    runs = suite.get("checkRuns")
    total = runs.get("totalCount") if isinstance(runs, dict) else None
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise _fail(f"PR #{number} completed CI suite has an invalid checkRuns.totalCount: {total!r}")
    return total == 0


def _head_commit(pr: dict[str, object], number: int) -> dict[str, object]:
    commits = pr.get("commits")
    nodes = commits.get("nodes") if isinstance(commits, dict) else None
    commit = nodes[0].get("commit") if isinstance(nodes, list) and nodes and isinstance(nodes[0], dict) else None
    if not isinstance(commit, dict) or not isinstance(commit.get("oid"), str):
        raise _fail(f"PR #{number} carries no head commit")
    return commit


def head(pr: dict[str, object], number: int, workflow: str) -> Head:
    """One PR node of the ``backlog`` answer as a :class:`Head`; a missing or truncated field raises."""
    commit = _head_commit(pr, number)
    suites = _nodes(commit.get("checkSuites"), f"PR #{number} head check suites", SUITES)
    labels = _nodes(pr.get("labels"), f"PR #{number} labels", LABELS)
    events = _nodes(pr.get("timelineItems"), f"PR #{number} ready/force-push/base-change events", 1)
    since = max([_instant(pr.get("createdAt"), f"PR #{number} createdAt"),
                 _instant(commit.get("committedDate"), f"PR #{number} head committedDate"),
                 *(_instant(event.get("createdAt"), f"PR #{number} event createdAt") for event in events)])
    branch, base = pr.get("headRefName"), pr.get("baseRefName")
    if not isinstance(branch, str) or not branch.strip():  # never coerced into a ref argument (hstack#5021)
        raise _fail(f"PR #{number} has an invalid headRefName: {branch!r}")
    if not isinstance(base, str) or not base.strip():  # never guessed stacked, nor graded as a PR into the branch
        raise _fail(f"PR #{number} has an invalid baseRefName: {base!r}")
    runs = [suite for suite in suites if _is_ci_run(suite, workflow, branch)]
    started = [suite for suite in runs if not _ran_no_job(suite, number)]
    return Head(number, str(pr.get("title", "")), str(commit["oid"]), since, str(pr.get("mergeable", "UNKNOWN")),
                bool(started), any(label.get("name") == HOLD_LABEL for label in labels), pr.get("isDraft") is True,
                branch, bool(runs) and not started, pr.get("isCrossRepository") is False, base)


def target(ctx: Context) -> str:
    return (f"every ready PR head into `{ctx.evidence.branch}` has a `{ctx.board.pr_ci_workflow}` run from a PR "
            f"event within {ctx.board.pr_no_run_bound_minutes} min (drafts, `{HOLD_LABEL}` holds and stacked PRs "
            "excluded)")


def _age(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes // 60} h {minutes % 60:02d} min" if minutes >= 60 else f"{minutes} min"


def _action(late: Head, workflow: str, repo: str) -> str:
    if late.mergeable == "CONFLICTING":
        return (f"PR #{late.pr} is CONFLICTING, and GitHub creates no `pull_request` run on a conflicted head: merge "
                "the base into its branch in a worktree, resolve, run the local gate and push; the run appears on "
                "the new head")
    if late.jobless and not late.same_repository:
        return (f"PR #{late.pr}'s only `{workflow}` run on head {late.sha[:12]} never started a job, and GitHub does "
                "not confirm the head is in the base repository (a fork head): a `workflow_dispatch` re-check would "
                "resolve the branch name in the base repository, not the PR head, so read the startup failure in "
                "the run and check the head repository and the workflow file before anything else")
    if late.jobless:
        # The measured repository, never the one of the checkout the command is pasted in (hstack#5021).
        command = (f"gh workflow run {quote(workflow)} --repo {quote(repo)} --ref {quote(late.branch)} "
                   f"-f pr={late.pr}")
        return (f"PR #{late.pr}'s only `{workflow}` run on head {late.sha[:12]} never started a job (startup failure "
                f"or zero jobs) and cannot be retried: run the documented re-check {_code_span(command)} once, then "
                "read its jobs; if it fails the same way, fix the workflow file before anything else")
    return (f"no run exists to rerun: check `{workflow}`'s triggers and path filters against PR #{late.pr}. A runless "
            "head fails closed and is escalated (CLAUDE.md \"CI retries preserve PR state and head identity\"): post "
            f"`USER DECISION REQUIRED:` on PR #{late.pr} naming head {late.sha[:12]}. Never push an empty commit, "
            "close and reopen the PR, or dispatch a workflow to make a run appear")


def _late_row(ctx: Context, late: Head) -> Row:
    title = " ".join(late.title.split())
    title = title if len(title) <= TITLE_CHARS else title[: TITLE_CHARS - 1] + "…"
    age = _age((ctx.now - late.since).total_seconds())
    what = "run that started a job" if late.jobless else "run"
    value = (f"#{late.pr} {title}: head {late.sha[:12]} has no `{ctx.board.pr_ci_workflow}` {what} from a PR event "
             f"{age} after it appeared (mergeable: {late.mergeable})")
    return Row(f"{ROW}/{late.pr}", SECTION, Status.FAIL, value, target(ctx),
               (f"head appeared {ctx.when(late.since)}",), _action(late, ctx.board.pr_ci_workflow, ctx.repo))


def rows(ctx: Context, heads: tuple[Head, ...]) -> list[Row]:
    """One FAIL row per ready, unheld PR into the measured branch whose head has no CI run past the bound; one PASS
    row when there is none, naming the stacked PRs left out (hstack#5287)."""
    bound = ctx.board.pr_no_run_bound_minutes * 60
    stacked = [h for h in heads if h.base != ctx.evidence.branch and not (h.draft or h.held)]
    late = [h for h in heads if not (h.draft or h.held or h.has_run or h in stacked)
            and (ctx.now - h.since).total_seconds() >= bound]
    if not late:
        left_out = "" if not stacked else (
            f"; stacked, so runless by design and left out: "
            f"{', '.join(f'#{h.pr} (base {h.base})' for h in stacked)}")
        return [Row(ROW_NONE, SECTION, Status.PASS, f"no ready PR head into `{ctx.evidence.branch}` is without a CI "
                    f"run past {ctx.board.pr_no_run_bound_minutes} min{left_out}", target(ctx))]
    return [_late_row(ctx, h) for h in late]
