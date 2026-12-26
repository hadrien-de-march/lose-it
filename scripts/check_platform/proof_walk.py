"""The proof-window walk: back along the first-parent chain to the newest DECIDED full verdict.

With no freshness watchdog declared, ``main_pytest_proof_window`` grades the newest decided
``check_platform.branch_verdict_context`` status against ``proof_ttl_hours``. A fixed count of commits hid a green
still inside its window behind a burst of merges, so the walk reads commit statuses tip first and stops at the FIRST
of:

* ``decided``: a commit carrying a decided status (green or red); the row grades it;
* ``window``: a commit committed before the proof window opened, once the walk has read at least
  ``quality_commit_limit`` commits. Its own statuses are read first, because a status is stamped after its commit,
  possibly inside the window; the commits behind it are not read. The minimum keeps the reach of the old fixed
  lookup: an older commit can still carry a green stamped inside the window, and the row grades the stamp's age;
* ``root``: the root commit, with nothing decided on the way;
* ``ceiling``: the ``proof_commit_ceiling``-th commit, every one of them committed inside the window. That is a bound
  on GitHub calls, not an answer, so the row reads UNKNOWN naming how many commits it read, never FAIL.

The age test uses the committer date of the commit listing.
"""

from __future__ import annotations

from datetime import timedelta

from check_platform.context import TTL_LIVE_SECONDS, Context, as_list, parse_instant
from check_platform.rows import Status
from check_platform.run_links import link_or_stand_in

STATUSES_JQ = "[.[]|{context,state,url:.target_url,created_at}]"
STATUS_PAGE = 100
GREEN_STATE = "success"
#: Commit-status states that are a verdict; ``pending`` is a run still in flight.
DECIDED_STATES = frozenset({GREEN_STATE, "failure", "error"})
#: Why the walk stopped, as the cached measurement records it.
STOPS = ("decided", "window", "root", "ceiling")


def hit_record(commit: dict[str, object], behind: int, run: dict[str, object]) -> dict[str, object]:
    """A commit of the chain and the run or status that answers for it, as the cached measurement keeps it."""
    epoch = int(parse_instant(str(commit["date"])).timestamp())
    # A run GitHub listed with no link keeps a stand-in, never the text None (hstack#5048).
    link = link_or_stand_in(run.get("url"), f"the run for {str(commit['sha'])[:9]}")
    return {"sha": commit["sha"], "commits_behind": behind, "committed_epoch": epoch, "run_url": link}


def _verdict(ctx: Context, commit: dict[str, object]) -> dict[str, object] | None:
    """The newest decided verdict status on ``commit``, or ``None``: GitHub lists a commit's statuses newest first.

    The verdict is the status the quality workflow stamps on the commit it verified, never a run's conclusion: a run
    that skipped the verification also concludes ``success``, and stamps nothing.
    """
    path = f"repos/{ctx.repo}/commits/{commit['sha']}/statuses?per_page={STATUS_PAGE}"
    statuses = as_list(ctx.gh.json(path, jq=STATUSES_JQ, ttl=TTL_LIVE_SECONDS), f"statuses of {commit['sha']}")
    context = ctx.board.branch_verdict_context
    return next((status for status in statuses
                 if status.get("context") == context and status.get("state") in DECIDED_STATES), None)


def walk(ctx: Context, chain: list[dict[str, object]]) -> dict[str, object]:
    """``decided`` (the hit, or ``None``), ``decided_green``, ``walked`` (commits whose statuses were read) and
    ``walk_stop`` (one of :data:`STOPS`), for ``chain``: the first-parent commits tip first, at most the ceiling."""
    opened = (ctx.now - timedelta(hours=ctx.evidence.proof_ttl_hours)).timestamp()
    for behind, commit in enumerate(chain):
        status = _verdict(ctx, commit)
        if status is not None:
            stamped = status.get("created_at")
            hit = {**hit_record(commit, behind, status),
                   "stamped_epoch": int(parse_instant(stamped).timestamp()) if isinstance(stamped, str) else None}
            return {"decided": hit, "decided_green": status.get("state") == GREEN_STATE, "walked": behind + 1,
                    "walk_stop": "decided"}
        looked_back = behind + 1 >= ctx.board.quality_commit_limit
        if looked_back and parse_instant(str(commit["date"])).timestamp() < opened:
            return {"decided": None, "decided_green": False, "walked": behind + 1, "walk_stop": "window"}
    parents = chain[-1].get("parents") if chain else None
    stop = "ceiling" if isinstance(parents, list) and parents else "root"
    return {"decided": None, "decided_green": False, "walked": len(chain), "walk_stop": stop}


def undecided(walked: int, stop: str, context: str, hours: int) -> tuple[Status, str]:
    """The proof row's grade and value when the walk found no decided status."""
    read = f"no decided `{context}` status on the newest {walked} first-parent commit(s)"
    if stop == "window":
        return Status.FAIL, f"{read}; the last of them was committed before the {hours} h proof window opened"
    if stop == "root":
        return Status.FAIL, f"{read}, back to the root commit"
    if stop == "ceiling":
        return Status.UNKNOWN, (f"{read}, every one committed inside the {hours} h proof window: the walk stops at "
                                "that many commits (`proof_commit_ceiling`, the `check_platform.quality_commit_limit` "
                                "knob when set), so it never reached the window's edge")
    # quality.read refuses a cached measurement whose stop disagrees with its decided hit, so this is a defect.
    raise ValueError(f"walk_stop {stop!r} is not a stop without a decided status ({STOPS[1:]})")
