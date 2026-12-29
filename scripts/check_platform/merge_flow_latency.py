"""Row ``merge_flow_green_to_merge_latency``: minutes from a verdict to the merge, over 24 h, graded on the p90.

Programme qtp-reference-2026-12, row retire-check-platform, ported from the reference's ``merge_flow_latency``. The open
PR count says that PRs wait; this row says how long a PR that COULD merge waited for the merge itself.

A merged head could merge from the later of two instants: its ``agent-review/verdict`` status, whatever its state (a
head with only MEDIUM findings merges with its deferral), and the PR's last move out of draft. Every merge of the window
is read. One that landed before its verdict (the urgent lane, a merge by hand), or whose head carries none, is named and
never counted as fast. The bound is ``merge_flow.green_to_merge_minutes`` of `.hstack.yaml` (default 10). The row also
says how many of the waited minutes a forgotten writer lease held the merge (:mod:`merge_silent_leases`).

Reads: GraphQL pages of 100 from a search for the PRs merged since the window began. A listing by update time would also
hold every old PR that a comment touched in the day. GitHub lists at most :data:`SEARCH_CEILING` results of a search:
over that, or when it lists fewer than it counted, the row is UNKNOWN, never a figure over a part.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Final

from check_platform import merge_silent_leases
from check_platform.context import Context, parse_instant
from check_platform.pool_queue_wait import p90
from check_platform.reviews_listing import as_object, fail, nodes_and_cursor, objects
from check_platform.rows import VALUE_CHARS, Row, Status

ROW: Final = "merge_flow_green_to_merge_latency"
SECTION: Final = "merge_flow"
WINDOW: Final = timedelta(hours=24)
VERDICT_CONTEXT: Final = "agent-review/verdict"
SEARCH_CEILING: Final = 1_000
QUERY: Final = """
query($wanted: String!__DECLARED__) {
  search(query: $wanted, type: ISSUE, first: 100__AFTER__) {
    issueCount
    nodes {
      ... on PullRequest {
        number mergedAt
        commits(last: 1) { nodes { commit { status { contexts { context createdAt } } } } }
        timelineItems(last: 1, itemTypes: [READY_FOR_REVIEW_EVENT]) {
          nodes { ... on ReadyForReviewEvent { createdAt } }
        }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""


def target(bound: int) -> str:
    return f"p90 of at most {bound} min from the verdict to the merge over 24 h (merge_flow.green_to_merge_minutes)"


ACTION: Final = ("read why the slowest ones waited: `bash scripts/pr-merge-preflight.sh <pr>` names the gate of a PR "
                 "still open, and the merge janitor's log says when it saw each one; a janitor that does not tick is "
                 "the usual cause (section `daemons`); a silent lease named here is its holder's to release")


def _page(ctx: Context, wanted: str, cursor: str | None) -> tuple[int, list[dict[str, object]], str | None]:
    """How many PRs the search counts, one page of them and the cursor of the next."""
    query = QUERY.replace("__DECLARED__", ", $after: String!" if cursor else "")
    query = query.replace("__AFTER__", ", after: $after" if cursor else "")
    variables: dict[str, str | bool] = {"wanted": wanted, **({"after": cursor} if cursor else {})}
    answer = as_object(ctx.gh.graphql(query, variables), "the merged PR search")
    if answer.get("errors"):
        raise fail(f"the merged PR search answered errors: {str(answer['errors'])[:200]}")
    found = as_object(as_object(answer.get("data"), "data").get("search"), "data.search")
    counted = found.get("issueCount")
    if type(counted) is not int:
        raise fail(f"the merged PR search carries no integer issueCount ({counted!r})")
    if counted > SEARCH_CEILING:
        raise fail(f"{counted:,} PRs merged in the window, over the {SEARCH_CEILING:,} that GitHub lists of a search; "
                   "a part is never graded")
    return counted, *nodes_and_cursor(found, "merged PR search")


def merged_since(ctx: Context, cutoff: datetime) -> list[dict[str, object]]:
    """Every PR merged after ``cutoff`` and before this run, once. The window has an end, so a merge during the walk
    moves no page; one that GitHub lists late still raises a later page's count, and that count is held against it."""
    first, last = (f"{at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}" for at in (cutoff, ctx.now))
    wanted = f"repo:{ctx.repo} is:pr is:merged merged:{first}..{last} sort:created-asc"
    counted, nodes, cursor = _page(ctx, wanted, None)
    found = {pr.get("number"): pr for pr in nodes}
    for _ in range(SEARCH_CEILING // 100):
        if cursor is None:
            break
        now_counted, nodes, cursor = _page(ctx, wanted, cursor)
        counted = max(counted, now_counted)
        found |= {pr.get("number"): pr for pr in nodes}
    if cursor is not None or len(found) < counted:
        raise fail(f"the search counted {counted:,} PRs merged since {cutoff.isoformat()} and listed {len(found):,}"
                   f"{'' if cursor is None else ' without an end'}; a part is never graded")
    return [pr for pr in found.values() if parse_instant(str(pr.get("mergedAt"))) > cutoff]


def ready_since(pr: dict[str, object]) -> datetime | None:
    """When the merged head could merge first; None when no verdict came before the merge."""
    what = f"PR #{pr.get('number')}"
    merged = parse_instant(str(pr.get("mergedAt")))
    commit = as_object(objects(pr.get("commits"), f"{what} commits")[-1].get("commit"), f"{what} head")
    status = commit.get("status")
    contexts = status.get("contexts") if isinstance(status, dict) else []
    if not isinstance(contexts, list):
        raise fail(f"{what}: its head's status contexts are not a list")
    verdicts = [parse_instant(str(row.get("createdAt"))) for row in contexts
                if isinstance(row, dict) and row.get("context") == VERDICT_CONTEXT]
    if not verdicts or max(verdicts) > merged:
        return None
    undrafted = [parse_instant(str(row.get("createdAt"))) for row in objects(pr.get("timelineItems"), f"{what} events")]
    return max([*verdicts, *(at for at in undrafted if at <= merged)])


def build(ctx: Context, bound: int) -> Row:
    merges: list[merge_silent_leases.Merge] = []
    unproven: list[str] = []
    for pr in merged_since(ctx, ctx.now - WINDOW):
        since = ready_since(pr)
        if since is None:
            unproven.append(f"#{pr.get('number')}")
        else:
            merges.append((pr.get("number"), since, parse_instant(str(pr.get("mergedAt")))))
    note = f"; not counted, merged without an earlier verdict: {', '.join(unproven)}" if unproven else ""
    silent, leases = merge_silent_leases.read(merges, ctx.now, WINDOW, ctx.home)
    if not merges:
        none = f"no reviewed head merged in 24 h{note}"
        return Row(ROW, SECTION, Status.NA, none[:VALUE_CHARS], target(bound), leases)
    waits = [((merged - since).total_seconds() / 60, number) for number, since, merged in merges]
    minutes = [wait for wait, _ in waits]
    high = p90(minutes)
    slowest = ", ".join(f"#{number} {wait:.0f} min" for wait, number in sorted(waits, key=lambda w: -w[0])[:3])
    value = (f"{len(waits)} merges: median {median(minutes):.1f} min, p90 {high:.1f} min; slowest {slowest}"
             f"{silent}{note}")
    late = high > bound
    return Row(ROW, SECTION, Status.FAIL if late else Status.PASS, value[:VALUE_CHARS], target(bound), leases,
               ACTION if late else "")
