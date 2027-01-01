"""What the ``github`` section reads, each reduced to a few numbers and kept in the board's cache with its time.

A cold section spends at most :data:`CORE_CALLS` REST calls and :data:`GRAPHQL_POINTS` GraphQL points, under its own
allowances. Branches and pull refs come from one ``git ls-remote`` and the tracked files from ``git ls-tree``: neither
is an API call. An answer that lacks its number is a named failure, never 0.
"""

from __future__ import annotations

import json
import re
import statistics
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from check_platform import open_listing
from check_platform.context import TTL_SETTLED_SECONDS, Context, as_list, parse_instant, run_command
from check_platform.github_growth_config import Settings
from check_platform.rows import MeasureError

Reading = dict[str, object]
#: Readings that cost several calls, or whose number moves over a day and not over an hour.
SLOW_TTL_SECONDS: Final = 6 * 3600
PAGE: Final = 100
#: Pages of 100 open PRs the branch reading may read; more is refused, never cut.
OPEN_PAGES: Final = 10
#: Artifact listing pages one reading spreads over the listing, both ends included. Tried on 2026-12-30 with 1,500
#: random starts of a listing of 21,312 files (368 MB in all), the largest file counting once (:func:`stored_bytes`):
#: with 15 pages the estimate stayed under 395 MB, with 3 pages it passed 400 MB on 4 % of the starts.
ARTIFACT_PAGES: Final = 15
#: 15 artifact pages, 1 cache usage, 4 run windows, 2 outcome counts and the stored count are 23. A window counted in
#: halves costs 2 more: 57 lets 17 be halved, enough for 30,000 runs spread evenly over the day.
CORE_CALLS: Final = 57
#: 1 point per page of open PRs (none when another section read that shared listing first), 1 for the repository, 2
#: for the merged PRs' comments.
GRAPHQL_POINTS: Final = OPEN_PAGES + 3
#: A filtered run count stops there (measured 2026-12-22 on a busy repository: 2,500 over 24 h, whose two halves read
#: 1,822 and 2,486), so the day is counted in windows of RUN_WINDOW_HOURS and a window at the ceiling in halves.
FILTERED_RUNS_CEILING: Final = 2_500
RUN_WINDOW_HOURS: Final = 6
#: No shorter window is halved: at the ceiling it is refused, and the row is UNKNOWN.
SMALLEST_WINDOW_HOURS: Final = 1.5
SAMPLE_PRS_PER_DAY: Final = 14
SAMPLE_DAYS: Final = 7
TOP: Final = 5
#: The key a reading carries the read time of its OLDEST answer under.
READ_AT: Final = "read_at"
#: A producer is the first two words of an artifact's name: ``named-files-junit-1`` is ``named-files``.
PRODUCER: Final = re.compile(r"[A-Za-z]+(?:[-_][A-Za-z]+)?")
#: An expired artifact stays listed and stores nothing.
ARTIFACTS_JQ: Final = ("{total: .total_count, items: [.artifacts[] | "
                       "{name, bytes: (if .expired then 0 else .size_in_bytes end), at: .created_at}]}")
RUNS_JQ: Final = "{total: .total_count, runs: [.workflow_runs[] | {name, conclusion}]}"


@dataclass(frozen=True)
class Refs:
    """One ``git ls-remote --symref origin``: branch tips, and the pull numbers whose head is a given commit."""

    default: str
    heads: Mapping[str, str]
    pulls: Mapping[str, frozenset[int]]


def git(ctx: Context, *argv: str) -> str:
    command = ["git", *argv]
    proc = run_command(command, cwd=ctx.repo_root)
    if proc.returncode != 0:
        raise MeasureError(" ".join(command), proc.stderr.strip()[-300:] or f"exit {proc.returncode}")
    return proc.stdout


def parse_refs(text: str) -> Refs:
    default = ""
    heads: dict[str, str] = {}
    pulls: dict[str, set[int]] = {}
    for line in text.splitlines():
        left, _, ref = line.partition("\t")
        if left.startswith("ref: refs/heads/") and ref == "HEAD":
            default = left.removeprefix("ref: refs/heads/")
        elif ref.startswith("refs/heads/"):
            heads[ref.removeprefix("refs/heads/")] = left
        elif pull := re.fullmatch(r"refs/pull/([0-9]+)/head", ref):
            pulls.setdefault(left, set()).add(int(pull[1]))
    if default not in heads:
        raise MeasureError("git ls-remote --symref origin", f"no default branch among {len(heads)} branches")
    return Refs(default, heads, {sha: frozenset(numbers) for sha, numbers in pulls.items()})


def dead_branches(refs: Refs, open_prs: Sequence[Mapping[str, object]], newest: int,
                  default_commits: frozenset[str]) -> dict[str, str]:
    """``{branch: why}`` for each branch no work hangs on: its tip is a closed PR's head, or a commit of the default
    branch.

    An open PR keeps both its head branch and its base branch alive. A PR numbered above ``newest`` (the newest one
    when the open PRs were listed) opened after that listing, so its branch is kept too.
    """
    kept = {refs.default} | {str(pr[key]) for pr in open_prs for key in ("headRefName", "baseRefName")}
    live = {int(str(pr["number"])) for pr in open_prs}
    dead = {}
    for branch, tip in refs.heads.items():
        numbers = refs.pulls.get(tip, frozenset())
        if branch in kept or any(number in live or number > newest for number in numbers):
            continue
        if numbers:
            dead[branch] = "closed PR"
        elif tip in default_commits:
            dead[branch] = "merged"
    return dead


def require_origin(ctx: Context) -> None:
    """Refuse to measure this checkout under another repository's name. The remote's URL may carry a token, so it is
    never shown."""
    remote = git(ctx, "remote", "get-url", "origin").strip().lower().removesuffix(".git")
    if not remote.endswith((f"/{ctx.repo.lower()}", f":{ctx.repo.lower()}")):
        raise MeasureError("git remote get-url origin", f"origin is not {ctx.repo}; run with its --repo-root")


def _uncached(ctx: Context, query: str) -> dict[str, object]:
    """One GraphQL read whose bodies stay out of the shared cache: the caller keeps only its reduction."""
    answer = ctx.gh.graphql_uncached(query, {})
    data = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(data, dict):
        raise MeasureError("gh api graphql", f"no data for `{query[:80]}`")
    return data


def _repository(ctx: Context) -> str:
    owner, name = ctx.repo.split("/", 1)
    return f"repository(owner:{json.dumps(owner)},name:{json.dumps(name)})"


def _part(value: object, key: str) -> object:
    return value.get(key) if isinstance(value, dict) else None


def list_dead(ctx: Context) -> tuple[Refs, dict[str, str], frozenset[str]]:
    """Every ref of origin, the dead branches among them with why, and every branch an open PR comes from or goes to:
    what the row counts, and what ``dead_branches.py`` may delete."""
    require_origin(ctx)
    # Before the branches, so a PR opened since is above ``newest``.
    open_prs, newest = open_listing.open_prs_and_newest(ctx, OPEN_PAGES)
    refs = parse_refs(git(ctx, "ls-remote", "--symref", "origin"))
    # A clone behind origin counts fewer dead branches, never more.
    commits = frozenset(git(ctx, "rev-list", f"origin/{refs.default}").split())
    in_use = frozenset(str(pr[key]) for pr in open_prs for key in ("headRefName", "baseRefName"))
    return refs, dead_branches(refs, open_prs, newest, commits), in_use


def read_refs(ctx: Context, _settings: Settings) -> Reading:
    refs, dead, _ = list_dead(ctx)
    prefixes = Counter(branch.split("/")[0] for branch in dead)
    return {"branches": len(refs.heads), "dead": len(dead), "top": prefixes.most_common(TOP),
            "merged": sum(why == "merged" for why in dead.values()),
            "pull_refs": sum(len(numbers) for numbers in refs.pulls.values())}


def count(answer: object, key: str, where: str) -> int:
    """An integer field of a GitHub answer; a missing one is a named failure, never 0."""
    value = _part(answer, key)
    if type(value) is not int:
        raise MeasureError(where, f"the answer carries no integer `{key}`: {str(answer)[:120]}")
    return value


def _answer(ctx: Context, path: str, ttl: int, ages: list[float], jq: str | None = None) -> object:
    """One GitHub answer kept with its read time, which is added to ``ages``: a reading is as old as its oldest
    answer, and a run after a failed page reads only what is missing (the run windows move with the hour, so in a
    later hour they are all read again)."""
    found = ctx.gh.remember(f"github_growth:page:{path}|{jq or ''}", ttl, lambda: {
        READ_AT: ctx.now.timestamp(), "answer": ctx.gh.json_uncached(path, jq=jq)})
    if not isinstance(found, dict):
        raise MeasureError(f"gh api {path}", f"the cached answer is {type(found).__name__}, not an object")
    ages.append(float(found[READ_AT]))
    return found["answer"]


def stored_bytes(sizes: Sequence[int], total: int) -> int:
    """The bytes of ``total`` artifacts, from the ``sizes`` of the listed ones.

    The largest listed file counts once and the others stand for the rest: one 7 MB report among 225 files of about
    15 KB, scaled like them, reads as over 600 MB. Large files that come back stay in the estimate."""
    if len(sizes) < 2 or len(sizes) >= total:
        return round(sum(sizes) * total / len(sizes)) if sizes else 0
    largest = max(sizes)
    return round(largest + (sum(sizes) - largest) * (total - 1) / (len(sizes) - 1))


def read_artifacts(ctx: Context, _settings: Settings) -> Reading:
    """Up to :data:`ARTIFACT_PAGES` pages spread over the listing, the newest and the oldest included; the bytes are
    estimated from those for the whole count (:func:`stored_bytes`).

    The first page is read on every call, for the count of now. Another page kept by a run that failed is used only
    when it counted the same total, else read again: at most one call per page. Two pages of ONE run may differ by the
    artifacts uploaded between them, which the scaling absorbs."""
    ages: list[float] = []

    def page(number: int, ttl: int) -> tuple[int, list[dict[str, object]]]:
        path = f"repos/{ctx.repo}/actions/artifacts?per_page={PAGE}&page={number}"
        answer = _answer(ctx, path, ttl, ages, ARTIFACTS_JQ)
        return count(answer, "total", f"gh api {path}"), as_list(_part(answer, "items"), f"gh api {path}")

    total, items = page(1, -1)
    last = max(1, -(-total // PAGE))
    for number in sorted({1 + round(step * (last - 1) / (ARTIFACT_PAGES - 1)) for step in range(ARTIFACT_PAGES)} - {1}):
        of, listed = page(number, SLOW_TTL_SECONDS)
        if of != total and ages[-1] != ages[0]:  # kept by another run, from another listing
            ages.pop()
            listed = page(number, -1)[1]
        items = items + listed
    if total and not items:
        raise MeasureError("gh api actions/artifacts", f"{total} artifacts counted and none listed")
    sizes = [count(item, "bytes", "gh api actions/artifacts") for item in items]
    names = Counter(m[0] if (m := PRODUCER.match(str(item["name"]))) else str(item["name"]) for item in items)
    return {"artifacts": total, "artifact_bytes": stored_bytes(sizes, total),
            "sampled": len(items), "top": names.most_common(3),
            "oldest": min((str(i["at"]) for i in items), default=""), READ_AT: min(ages)}


def read_caches(ctx: Context, _settings: Settings) -> Reading:
    path = f"repos/{ctx.repo}/actions/cache/usage"
    answer = ctx.gh.json_uncached(path)
    return {"caches": count(answer, "active_caches_count", f"gh api {path}"),
            "cache_bytes": count(answer, "active_caches_size_in_bytes", f"gh api {path}")}


def _iso(instant: datetime) -> str:
    return f"{instant.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"


def _runs(ctx: Context, query: str, size: int, ages: list[float]) -> tuple[int, list[dict[str, object]]]:
    """GitHub's count for one run listing and its newest ``size`` runs."""
    path = f"repos/{ctx.repo}/actions/runs?per_page={size}{query}"
    answer = _answer(ctx, path, SLOW_TTL_SECONDS, ages, RUNS_JQ)
    return count(answer, "total", f"gh api {path}"), as_list(_part(answer, "runs"), f"gh api {path}")


def _window(ctx: Context, start: datetime, hours: float, status: str, size: int,
            ages: list[float]) -> tuple[int, list[dict[str, object]]]:
    """The runs of the ``hours`` from ``start`` and the newest ``size`` of each window counted: one at GitHub's
    ceiling is counted in halves, and the smallest is refused."""
    last = start + timedelta(hours=hours) - timedelta(seconds=1)
    query = f"&created={_iso(start)}..{_iso(last)}{status}"
    total, sample = _runs(ctx, query, size, ages)
    if total < FILTERED_RUNS_CEILING:
        return total, sample
    half = hours / 2
    if half < SMALLEST_WINDOW_HOURS:
        raise MeasureError(f"gh api repos/{ctx.repo}/actions/runs?per_page={size}{query}", f"it answers {total:,}, "
                           "GitHub's ceiling for a filtered run count and not the count")
    parts = [_window(ctx, start + timedelta(hours=later), half, status, size, ages) for later in (half, 0)]
    return sum(found for found, _ in parts), [run for _, runs in parts for run in runs]


def read_runs(ctx: Context, _settings: Settings) -> Reading:
    """The 24 h to the last full hour in windows, each counted and sampled by one call; then what did no work."""
    end = ctx.now.replace(minute=0, second=0, microsecond=0)
    ages: list[float] = []
    windows = [_window(ctx, end - timedelta(hours=back), RUN_WINDOW_HOURS, "", PAGE, ages)
               for back in range(RUN_WINDOW_HOURS, 25, RUN_WINDOW_HOURS)]
    sample = [run for _, runs in windows for run in runs]
    ran = Counter(str(run["name"]) for run in sample)
    idle = Counter(str(run["name"]) for run in sample if run["conclusion"] in ("cancelled", "skipped"))
    no_work = {status: _window(ctx, end - timedelta(hours=24), 24, f"&status={status}", 1, ages)[0]
               for status in ("cancelled", "skipped")}
    return {"runs_day": sum(total for total, _ in windows), **no_work,
            "runs_stored": _runs(ctx, "", 1, ages)[0], "sampled": ran.total(), "top": ran.most_common(TOP),
            "top_idle": idle.most_common(3), READ_AT: min(ages)}


def read_repository(ctx: Context, settings: Settings) -> Reading:
    """Disk usage, the most commented issues and PRs, and the watched thread's count and pace when one is declared."""
    recent = "{comments(last:100){totalCount nodes{createdAt}}}"
    item = "{number state comments{totalCount}}"
    watched = "" if settings.watched_thread is None else (
        f" watched:issueOrPullRequest(number:{settings.watched_thread})"
        f"{{... on Issue{recent} ... on PullRequest{recent}}}")
    # The open threads are asked for on their own: ten busier closed ones would hide them.
    searches = " ".join(
        f"{name}:search(query:{json.dumps(f'repo:{ctx.repo}{only} sort:comments-desc')},type:ISSUE,first:10)"
        f"{{nodes{{... on Issue{item} ... on PullRequest{item}}}}}"
        for name, only in (("top", ""), ("opened", " is:open")))
    data = _uncached(ctx, f"query{{{_repository(ctx)}{{diskUsage{watched}}} {searches}}}")
    where = "gh api graphql (repository size and comments)"
    repository = data.get("repository")
    reading: Reading = {"disk_kib": count(repository, "diskUsage", where)}
    for name in ("top", "opened"):
        reading[name] = [[node["number"], node["state"], count(node["comments"], "totalCount", where)]
                         for node in as_list(_part(data.get(name), "nodes"), where)]
    return reading if not watched else {**reading, **_pace(ctx, _part(_part(repository, "watched"), "comments"), where)}


def _pace(ctx: Context, comments: object, where: str) -> Reading:
    """The watched thread's comment count, and how many a day its last hundred came at: over a day at least, so a
    thread opened an hour ago is not projected from one hour."""
    stamps = [parse_instant(str(node["createdAt"])) for node in as_list(_part(comments, "nodes"), where)]
    days = max(1.0, (ctx.now - min(stamps)).total_seconds() / 86400) if stamps else 1.0
    return {"watched_comments": count(comments, "totalCount", where), "watched_per_day": len(stamps) / days}


def _noise(pr: Mapping[str, object]) -> tuple[int, int, int]:
    """``(bot comments, their bytes, all comments)`` of one PR.

    More comments than the page lists is a named failure: the bots among the others are not known."""
    comments = pr.get("comments")
    where = f"gh api graphql (comments of merged PR #{pr.get('number')})"
    listed, total = as_list(_part(comments, "nodes"), where), count(comments, "totalCount", where)
    if len(listed) != total:
        raise MeasureError(where, f"it lists {len(listed)} of {total} comments, so the bots' share is not known")
    bots = [n for n in listed if _part(n.get("author"), "__typename") == "Bot"]
    return len(bots), sum(len(str(n["body"]).encode()) for n in bots), total


def read_noise(ctx: Context, _settings: Settings) -> Reading:
    """The newest PRs merged on each of the last 7 days: what bots wrote on each. A week without a merged PR has no
    median: the reading then holds its two counts alone."""
    comments = f"comments(first:{PAGE}){{totalCount nodes{{author{{__typename}} body}}}}"
    parts = []
    for back in range(SAMPLE_DAYS):
        end = ctx.now - timedelta(days=back)
        merged_on = f"{_iso(end - timedelta(days=1))}..{_iso(end - timedelta(seconds=1))}"  # both ends count
        search = f"repo:{ctx.repo} is:pr is:merged merged:{merged_on} sort:created-desc"
        parts.append(f"d{back}:search(query:{json.dumps(search)},type:ISSUE,first:{SAMPLE_PRS_PER_DAY})"
                     f"{{issueCount nodes{{... on PullRequest{{number {comments}}}}}}}")
    where = "gh api graphql (merged PRs of the last 7 days)"
    data = _uncached(ctx, f"query{{{' '.join(parts)}}}")
    days = [data.get(f"d{back}") for back in range(SAMPLE_DAYS)]
    read = [_noise(pr) for day in days for pr in as_list(_part(day, "nodes"), where)]
    merged = sum(count(day, "issueCount", where) for day in days)
    if merged and not read:
        raise MeasureError(where, f"{merged} merged PRs counted and none listed")
    counts: Reading = {"merged": merged, "sampled": len(read)}
    if not read:
        return counts
    bots, size, every = (statistics.median(column) for column in zip(*read, strict=True))
    return {**counts, "bot_comments": bots, "bot_bytes": size, "all_comments": every}


def read_tree(ctx: Context, _settings: Settings) -> Reading:
    """The largest files and the widest directories of the measured branch (local git, no call)."""
    require_origin(ctx)
    files: list[tuple[int, str]] = []
    width: Counter[str] = Counter()
    seen: set[str] = set()
    command = ("ls-tree", "-r", "-l", "-z", f"origin/{ctx.evidence.branch}")
    for entry in filter(None, git(ctx, *command).split("\0")):
        meta, _, path = entry.partition("\t")
        size = meta.split()[3]
        files.append((int(size) if size.isdigit() else 0, path))  # a submodule has no size: `-`
        while path and path not in seen:  # each file and directory counts once, in its parent
            seen.add(path)
            path = path.rpartition("/")[0]
            width[path or "."] += 1
    if not files:
        raise MeasureError(f"git {' '.join(command)}", "the branch lists no file")
    return {"files": sorted(files, reverse=True)[:TOP], "wide": width.most_common(3), "widest": max(width.values())}


#: Reading name: its reader and how long its answer is served; None is local git, read on every run.
READERS: Final[Mapping[str, tuple[Callable[[Context, Settings], Reading], int | None]]] = {
    "artifacts": (read_artifacts, SLOW_TTL_SECONDS), "caches": (read_caches, TTL_SETTLED_SECONDS),
    "runs": (read_runs, SLOW_TTL_SECONDS), "refs": (read_refs, TTL_SETTLED_SECONDS),
    "repository": (read_repository, TTL_SETTLED_SECONDS), "noise": (read_noise, SLOW_TTL_SECONDS),
    "tree": (read_tree, None),
}


def read(ctx: Context, name: str, settings: Settings) -> tuple[float, Reading]:
    """``(when it was read, the reading)``, from the board's cache while fresh. A reading completed on a retry is as old
    as the first page it kept, so it is read again once that page, not the retry, is past the bound."""
    reader, ttl = READERS[name]
    if ttl is None:
        return ctx.now.timestamp(), reader(ctx, settings)
    key = f"github_growth:{name}:{settings.watched_thread if name == 'repository' else ''}"
    at, found = _remembered(ctx, key, ttl, lambda: reader(ctx, settings))
    if ctx.now.timestamp() - at > ttl:  # offline, the same answer comes back
        at, found = _remembered(ctx, key, -1, lambda: reader(ctx, settings))
    return at, found


def _remembered(ctx: Context, key: str, ttl: int, produce: Callable[[], Reading]) -> tuple[float, Reading]:
    found = ctx.gh.remember(key, ttl, lambda: {READ_AT: ctx.now.timestamp(), **produce()})
    if not isinstance(found, dict):
        raise MeasureError("scripts/check-platform", f"cached {key} is {type(found).__name__}, not an object")
    return float(found[READ_AT]), {k: v for k, v in found.items() if k != READ_AT}
