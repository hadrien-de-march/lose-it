"""Row ``merge_flow_green_to_merge_latency``: minutes from a verdict to the merge, over 24 h, graded on the p90.

Programme qtp-reference-2026-12, row retire-check-platform, ported from the reference's ``merge_flow_latency``. The open
PR count says that PRs wait; this row says how long a PR that COULD merge waited for the merge itself.

A merged head could merge from the later of two instants: its ``agent-review/verdict`` status, whatever its state (a
head with only MEDIUM findings merges with its deferral), and the PR's last move out of draft. Every merge of the window
is read. One that landed before its verdict (the urgent lane, a merge by hand), or whose head carries none, is named and
never counted as fast. The bound is ``merge_flow.green_to_merge_minutes`` of `.hstack.yaml` (default 10). The row also
says how many of the waited minutes a forgotten writer lease held the merge (:mod:`merge_silent_leases`).

Reads: GraphQL pages of 100 merged PRs by update time, newest first, until one was last updated before the window (a
merge updates its PR). Past :data:`MAX_PAGES` pages the row is UNKNOWN, never a figure over a part.
"""

from __future__ import annotations

from datetime import datetime, timedelta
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
MAX_PAGES: Final = 5
QUERY: Final = """
query($owner: String!, $name: String!__DECLARED__) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: MERGED, first: 100, orderBy: {field: UPDATED_AT, direction: DESC}__AFTER__) {
      nodes {
        number mergedAt updatedAt
        commits(last: 1) { nodes { commit { status { contexts { context createdAt } } } } }
        timelineItems(last: 1, itemTypes: [READY_FOR_REVIEW_EVENT]) {
          nodes { ... on ReadyForReviewEvent { createdAt } }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


def target(bound: int) -> str:
    return f"p90 of at most {bound} min from the verdict to the merge over 24 h (merge_flow.green_to_merge_minutes)"


ACTION: Final = ("read why the slowest ones waited: `bash scripts/pr-merge-preflight.sh <pr>` names the gate of a PR "
                 "still open, and the merge janitor's log says when it saw each one; a janitor that does not tick is "
                 "the usual cause (section `daemons`); a silent lease named here is its holder's to release")


def _page(ctx: Context, cursor: str | None) -> tuple[list[dict[str, object]], str | None]:
    owner, name = ctx.repo.split("/", 1)
    variables: dict[str, str | bool] = {"owner": owner, "name": name}
    query = QUERY.replace("__DECLARED__", ", $after: String!" if cursor else "")
    query = query.replace("__AFTER__", ", after: $after" if cursor else "")
    if cursor:
        variables["after"] = cursor
    answer = as_object(ctx.gh.graphql(query, variables), "the merged PR listing")
    if answer.get("errors"):
        raise fail(f"the merged PR listing answered errors: {str(answer['errors'])[:200]}")
    repository = as_object(as_object(answer.get("data"), "data").get("repository"), "data.repository")
    return nodes_and_cursor(repository.get("pullRequests"), "merged PR listing")


def merged_since(ctx: Context, cutoff: datetime) -> list[dict[str, object]]:
    """Every PR merged after ``cutoff``, once: one updated between two pages moves the others onto the next page too."""
    found: dict[object, dict[str, object]] = {}
    cursor: str | None = None
    for _ in range(MAX_PAGES):
        nodes, cursor = _page(ctx, cursor)
        found |= {pr.get("number"): pr for pr in nodes if parse_instant(str(pr.get("mergedAt"))) > cutoff}
        if cursor is None or not nodes or parse_instant(str(nodes[-1].get("updatedAt"))) <= cutoff:
            return list(found.values())
    raise fail(f"over {MAX_PAGES * 100} merged PRs updated since {cutoff.isoformat()}; a part is never graded")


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
