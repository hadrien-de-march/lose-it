"""Section ``ci``: the listeners that review and static-quality jobs ask for still include an online one.

When those jobs ask for a label few listeners carry, losing those listeners stops every merge, and nothing says so: the
jobs just queue. The runner watchdog's offline detection is opt-in and excuses a host outside its duty window. Unset
``check_platform.review_listener_labels`` reads NA, because the runners endpoint needs repository administration.
"""

from __future__ import annotations

from check_platform.context import TTL_LIVE_SECONDS, Context, as_list, guarded
from check_platform.rows import MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_review_listeners"
RUNNERS_JQ = "{total:.total_count,runners:[.runners[]|{name,status,labels:[.labels[].name]}]}"


def _row(ctx: Context, labels: tuple[str, ...], target: str) -> Row:
    path = f"repos/{ctx.repo}/actions/runners?per_page=100"
    answer = ctx.gh.json(path, jq=RUNNERS_JQ, ttl=TTL_LIVE_SECONDS)
    if not isinstance(answer, dict):
        raise MeasureError(path, f"expected an object with total and runners, got {answer!r}"[:300])
    runners = as_list(answer.get("runners"), "runner listing")
    # GitHub matches runner labels case-insensitively, so this must too.
    wanted = {label.lower() for label in labels}
    serving = [runner for runner in runners if wanted <= {str(label).lower() for label in runner["labels"]}]
    online = sorted(str(runner["name"]) for runner in serving if runner["status"] == "online")
    value = f"{len(online)} of {len(serving)} listener(s) online: {', '.join(online) or 'none'}"
    if online:
        return Row(ROW, SECTION, Status.PASS, value, target, (path,))
    if answer.get("total") != len(runners):
        # One page proves an online listener exists, never that none does.
        raise MeasureError(path, f"saw {len(runners)} of {answer.get('total')} runners, none of them an online listener "
                                 f"carrying {list(labels)}; the rest were not read")
    return Row(ROW, SECTION, Status.FAIL, value, target, (path,),
               action=f"jobs asking for {list(labels)} queue until a listener returns, and merges wait with them: bring "
                      "one back, or add the missing labels to another listener of the same pool; queued jobs then "
                      "start with no rerun")


def collect(ctx: Context) -> list[Row]:
    labels = ctx.board.review_listener_labels
    if not labels:
        return [Row(ROW, SECTION, Status.NA, "no labels declared: check_platform.review_listener_labels is unset",
                    "no target")]
    target = f"at least one listener carrying {list(labels)} is online"
    return guarded(ROW, SECTION, target, lambda: _row(ctx, labels, target))
