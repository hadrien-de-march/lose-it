"""The ``github`` section: what is piling up on GitHub, how fast, and what to do about it.

Programme qtp-reference-2026-12, row n16, ported from the reference consumer's ``github`` section.

Grading: FAIL only past a limit GitHub publishes (its page is cited beside the constant); the target says when that is a
recommended maximum (:data:`ADVICE`) and not an enforced one. Every other bound is UNVALIDATED and grades WARN at most.
A reading that failed is UNKNOWN and names the call, never 0 and never PASS.

Not repeated here: open issues (sections ``backlog`` and ``issues``), open PRs (``merge_flow``), API calls per caller
(``host_gh_callers``), whether the artifact purge ran on time (``ci_schedule_cadence/artifact-purge.yml``).

Nothing here deletes: an action names an existing command, or says that none exists. The knobs are the
``github_growth`` block of `.hstack.yaml` (:mod:`github_growth_config`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Final, cast

from check_platform import github_growth_history as history
from check_platform.api_budget import budget_of
from check_platform.context import Context, guarded, parse_instant
from check_platform.github_growth_config import KEY, Settings, load
from check_platform.github_growth_reads import CORE_CALLS, GRAPHQL_POINTS, Reading, read
from check_platform.rows import BOARD_COMMAND, Row, Status, unknown_row

SECTION: Final = "github"
PLACE: Final = 10
CONFIG_NAME: Final = ".hstack.yaml"
REPOSITORY_LIMITS: Final = ("https://docs.github.com/en/repositories/creating-and-managing-repositories/"
                            "repository-limits")
ACTIONS_LIMITS: Final = "https://docs.github.com/en/actions/reference/limits"
#: What REPOSITORY_LIMITS says of its branch, disk and directory limits (read 2026-12-24): recommended maximums, past
#: which git operations slow down and, in extreme cases, GitHub throttles the repository. It names no refusal for them.
ADVICE: Final = "published as a recommended maximum, not an enforced one: past it git slows down"
#: "Number of branches: 5,000", a recommended maximum (REPOSITORY_LIMITS, read 2026-12-22).
BRANCH_LIMIT: Final = 5_000
#: "On-disk size: 10 GB", a recommended maximum (REPOSITORY_LIMITS, read 2026-12-22).
DISK_LIMIT_BYTES: Final = 10 * 10**9
#: "Directory width (number of entries in a single directory): 3,000", a recommended maximum (same page and day).
WIDTH_LIMIT: Final = 3_000
#: Cache storage, 10 GB per repository; past it GitHub evicts the least recently used (ACTIONS_LIMITS, 2026-12-22).
CACHE_LIMIT_BYTES: Final = 10 * 10**9
# UNVALIDATED: board choice, no ruling; a published limit is announced at 80 % so there is time to act before it.
NEAR_LIMIT: Final = 0.8
# UNVALIDATED: board choice, no ruling; the share of a day's runs that ended cancelled or skipped.
IDLE_RUN_SHARE_WARN: Final = 0.25
# UNVALIDATED: GitHub refuses a comment past 2,500 per issue, but no page of its documentation says so (searched
# 2026-12-22; users report the refusal), so this bound never grades FAIL.
COMMENT_CAP: Final = 2_500
# UNVALIDATED: board choice, no ruling; the time to open the successor thread and repoint what cites this one.
COMMENT_DAYS_WARN: Final = 30
BOT_COMMENTS_WARN: Final = 5  # UNVALIDATED: board choice, no ruling
BOT_BYTES_WARN: Final = 25_000  # UNVALIDATED: board choice, no ruling
#: GitHub answers 40,000 for a longer unfiltered run list (measured 2026-12-22), so that answer is a floor.
RUN_COUNT_CEILING: Final = 40_000
PURGE_WORKFLOW: Final = "artifact-purge.yml"
#: The readings each allowance pays for; ``tree`` costs nothing.
CORE_READINGS: Final = ("artifacts", "caches", "runs")
GRAPHQL_READINGS: Final = ("refs", "repository", "noise", "tree")
#: The numbers kept for the change over a day and a week, by reading. The watched thread's is kept under its number.
METRICS: Final[Mapping[str, tuple[str, ...]]] = {
    "refs": ("branches", "dead"), "artifacts": ("artifacts", "artifact_bytes"), "caches": ("caches", "cache_bytes"),
    "runs": ("runs_day",), "repository": ("disk_kib", "watched_comments"), "noise": ("bot_comments", "bot_bytes"),
    "tree": ("widest",),
}


@dataclass(frozen=True)
class Seen:
    """One reading, when it was taken, and the kept samples to compare it with."""

    ctx: Context
    settings: Settings
    at: float
    reading: Reading
    series: history.Series

    def num(self, key: str) -> float:
        return float(str(self.reading[key]))

    def pairs(self, key: str) -> list[list[object]]:
        return cast("list[list[object]]", self.reading[key])

    def change(self, key: str, show: Callable[[float], str]) -> str:
        return history.change(self.series, metric(key, self.settings), self.at, self.num(key), show)

    def age(self) -> str:
        """The reading's time, printed when it came from the cache."""
        hours = (self.ctx.now.timestamp() - self.at) / 3600
        return f"; read {self.ctx.when(datetime.fromtimestamp(self.at, UTC))}, {hours:.1f} h ago" if hours > 0 else ""


def metric(key: str, settings: Settings) -> str:
    """The name ``key`` is kept under: another watched thread never reads as a jump of the first one's count."""
    return f"{key}/{settings.watched_thread}" if key == "watched_comments" else key


def number(value: float) -> str:
    return f"{value:,.0f}"


def size(value: float) -> str:
    for unit, scale in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if value >= scale:
            return f"{value / scale:,.2f} {unit}"
    return f"{value:.0f} B"


def ranked(pairs: list[list[object]]) -> str:
    return ", ".join(f"{name} {number(float(str(n)))}" for name, n in pairs) or "none"


def grade(value: float, published: float) -> Status:
    """FAIL past the published limit, WARN from NEAR_LIMIT of it."""
    return Status.FAIL if value > published else Status.WARN if value >= NEAR_LIMIT * published else Status.PASS


def make(row_id: str, status: Status, value: str, target: str, evidence: tuple[str, ...], action: str) -> Row:
    return Row(row_id, SECTION, status, value, target, evidence, "" if status is Status.PASS else action)


def branches_row(seen: Seen, row_id: str, target: str) -> Row:
    total, dead = seen.num("branches"), seen.num("dead")
    status = grade(total, BRANCH_LIMIT)
    if status is Status.PASS and dead >= seen.settings.dead_branches_warn:
        status = Status.WARN
    value = (f"{number(total)} branches ({seen.change('branches', number)}); {number(dead)} dead "
             f"({seen.change('dead', number)}): {ranked(seen.pairs('top'))}; {number(seen.num('merged'))} of them only "
             f"by a tip in the default branch; {number(seen.num('pull_refs'))} pull refs, which GitHub keeps"
             f"{seen.age()}")
    return make(row_id, status, value, target, ("git ls-remote --symref origin", REPOSITORY_LIMITS),
                "list what would go with `python3 scripts/dead_branches.py --check` (it deletes nothing), give its "
                "figures to the repository's owner, and only after their recorded yes run it with `--apply --decided "
                "<address of the comment>`; turn on the repository's automatic head-branch deletion, then rerun "
                f"`{BOARD_COMMAND} --section {SECTION}`")


def artifacts_row(seen: Seen, row_id: str, target: str) -> Row:
    total, stored = seen.num("artifacts"), seen.num("artifact_bytes")
    oldest = str(seen.reading["oldest"])
    value = (f"{number(total)} artifacts ({seen.change('artifacts', number)}), about {size(stored)} "
             f"({seen.change('artifact_bytes', size)}); of the {number(seen.num('sampled'))} listed: "
             f"{ranked(seen.pairs('top'))}; oldest {seen.ctx.when(parse_instant(oldest)) if oldest else 'none'}"
             f"{seen.age()}")
    purge = (seen.ctx.repo_root / ".github" / "workflows" / PURGE_WORKFLOW).is_file()
    action = (f"run the purge now: `gh workflow run {PURGE_WORKFLOW}`; its schedule is row "
              f"ci_schedule_cadence/{PURGE_WORKFLOW}" if purge else
              "set a short `retention-days` on the uploads named above; this repository has no "
              f"{PURGE_WORKFLOW}, which hstack's `ci` template group ships")
    return make(row_id, grade(stored, seen.settings.artifact_storage_mb * 10**6), value, target,
                ("gh api actions/artifacts", ACTIONS_LIMITS), action)


def caches_row(seen: Seen, row_id: str, target: str) -> Row:
    stored = seen.num("cache_bytes")
    value = (f"{number(seen.num('caches'))} caches ({seen.change('caches', number)}), {size(stored)} "
             f"({seen.change('cache_bytes', size)}), {stored / CACHE_LIMIT_BYTES:.0%} of the limit{seen.age()}")
    return make(row_id, grade(stored, CACHE_LIMIT_BYTES), value, target, ("gh api actions/cache/usage", ACTIONS_LIMITS),
                "find the writer of the largest ones with `gh cache list --sort size_in_bytes --order desc --limit 30` "
                "and narrow its key; no cleaning command exists, GitHub evicts what 7 days did not use")


def runs_row(seen: Seen, row_id: str, target: str) -> Row:
    stored, day = seen.num("runs_stored"), seen.num("runs_day")
    idle = seen.num("cancelled") + seen.num("skipped")
    share = idle / day if day else 0.0
    value = (f"{number(day)} runs in 24 h ({seen.change('runs_day', number)}); {share:.0%} did no work "
             f"({number(seen.num('cancelled'))} cancelled, {number(seen.num('skipped'))} skipped); top of a "
             f"{number(seen.num('sampled'))}-run sample: {ranked(seen.pairs('top'))}; no work there: "
             f"{ranked(seen.pairs('top_idle'))}; "
             f"{'at least ' if stored >= RUN_COUNT_CEILING else ''}{number(stored)} runs stored{seen.age()}")
    return make(row_id, Status.WARN if share >= IDLE_RUN_SHARE_WARN else Status.PASS, value, target,
                ("gh api actions/runs",),
                "narrow the trigger or the concurrency group of the workflows named for no work (`gh run list --status "
                "cancelled --limit 100` lists the newest); no command deletes runs, GitHub expires them")


def _watched(seen: Seen) -> tuple[str, bool]:
    """The watched thread's part of the comments row, and whether it reaches the cap within COMMENT_DAYS_WARN."""
    total, pace = seen.num("watched_comments"), seen.num("watched_per_day")
    left = max(0.0, COMMENT_CAP - total) / pace if pace else None
    text = (f"#{seen.settings.watched_thread} {number(total)} comments ({seen.change('watched_comments', number)}), "
            f"{pace:.1f} a day, {'no pace to project' if left is None else f'{left:.0f} days'} left to "
            f"{number(COMMENT_CAP)}; ")
    return text, left is not None and left < COMMENT_DAYS_WARN


def comments_row(seen: Seen, row_id: str, target: str) -> Row:
    thread = seen.settings.watched_thread
    text, late = ("", False) if thread is None else _watched(seen)
    named = [f"#{n}" for n, state, held in seen.pairs("opened")
             if state == "OPEN" and float(str(held)) >= NEAR_LIMIT * COMMENT_CAP]
    if late and f"#{thread}" not in named:
        named = [f"#{thread}", *named]
    shown = [p for p in seen.pairs("top") if p[0] != thread][:3]
    shown += [p for p in seen.pairs("opened") if f"#{p[0]}" in named and p not in shown and p[0] != thread]
    others = ", ".join(f"#{n} {number(float(str(held)))} ({str(state).lower()})" for n, state, held in shown)
    value = f"{text}most commented{' besides' if text else ''}: {others or 'none'}{seen.age()}"
    return make(row_id, Status.WARN if named else Status.PASS, value, target, ("gh api graphql",),
                f"open the successor thread of {', '.join(named)} and repoint what cites it before GitHub refuses the "
                "next comment; no command does it")


def noise_row(seen: Seen, row_id: str, target: str) -> Row:
    if not seen.num("sampled"):
        return Row(row_id, SECTION, Status.NA, f"no PR merged in 7 days, so there is no median{seen.age()}", target,
                   ("gh api graphql",))
    bots, weight = seen.num("bot_comments"), seen.num("bot_bytes")
    value = (f"median {bots:g} bot comments ({seen.change('bot_comments', lambda n: f'{n:g}')}) and {size(weight)} "
             f"({seen.change('bot_bytes', size)}) per merged PR; {seen.num('all_comments'):g} comments with those "
             f"posted under a user's name; {number(seen.num('sampled'))} of the {number(seen.num('merged'))} PRs "
             f"merged in 7 days{seen.age()}")
    noisy = bots >= BOT_COMMENTS_WARN or weight >= BOT_BYTES_WARN
    return make(row_id, Status.WARN if noisy else Status.PASS, value, target, ("gh api graphql",),
                "read one recent PR with `gh pr view <N> --comments` and make its loudest bot edit one comment in "
                "place; no cleaning command exists")


def size_row(seen: Seen, row_id: str, target: str) -> Row:
    stored = seen.num("disk_kib") * 1024
    value = f"{size(stored)} on GitHub's disk ({seen.change('disk_kib', lambda k: size(k * 1024))}){seen.age()}"
    return make(row_id, grade(stored, DISK_LIMIT_BYTES), value, target, ("gh api graphql", REPOSITORY_LIMITS),
                "stop committing the paths row github_largest_paths names and store them outside git; history keeps "
                "their size, and no command shrinks it")


def largest_row(seen: Seen, row_id: str, target: str) -> Row:
    value = ", ".join(f"{path} {size(float(str(held)))}" for held, path in seen.pairs("files"))
    return Row(row_id, SECTION, Status.NA, value, target, (f"git ls-tree -r -l origin/{seen.ctx.evidence.branch}",))


def width_row(seen: Seen, row_id: str, target: str) -> Row:
    value = f"entries: {ranked(seen.pairs('wide'))}; the largest count: {seen.change('widest', number)}"
    return make(row_id, grade(seen.num("widest"), WIDTH_LIMIT), value, target,
                (f"git ls-tree -r -l origin/{seen.ctx.evidence.branch}", REPOSITORY_LIMITS),
                "split the widest directory into subdirectories, or fold its files into fewer")


Builder = Callable[[Seen, str, str], Row]
#: Row id, its reading, its target (``{storage}`` and ``{dead}`` are the settings'), its builder.
ROWS: Final[tuple[tuple[str, str, str, Builder], ...]] = (
    ("github_branches", "refs", f"at most {BRANCH_LIMIT:,} branches ({ADVICE}); under {{dead}} dead (UNVALIDATED)",
     branches_row),
    ("github_artifacts", "artifacts", "at most {storage} MB, the storage of the whole account (published: 500 on the "
     f"Free plan; {KEY}.artifact_storage_mb)", artifacts_row),
    ("github_caches", "caches", "at most 10 GB per repository (published)", caches_row),
    ("github_runs", "runs", f"under {IDLE_RUN_SHARE_WARN:.0%} cancelled or skipped (UNVALIDATED)", runs_row),
    ("github_comments", "repository", f"no open thread at {NEAR_LIMIT:.0%} of {COMMENT_CAP:,} comments, and "
     f"{COMMENT_DAYS_WARN} days or more left to {KEY}.watched_thread (UNVALIDATED: GitHub documents no limit)",
     comments_row),
    ("github_pr_noise", "noise", f"under {BOT_COMMENTS_WARN} bot comments and {size(BOT_BYTES_WARN)} per merged PR, "
     "median (UNVALIDATED)", noise_row),
    ("github_repository_size", "repository", f"at most 10 GB on disk ({ADVICE})", size_row),
    ("github_largest_paths", "tree", "informational: the 5 largest tracked files", largest_row),
    ("github_directory_width", "tree", f"at most {WIDTH_LIMIT:,} entries in a directory ({ADVICE})", width_row),
)


def _read_group(ctx: Context, settings: Settings,
                names: tuple[str, ...]) -> dict[str, tuple[float, Reading] | Exception]:
    out: dict[str, tuple[float, Reading] | Exception] = {}
    for name in names:
        try:
            out[name] = read(ctx, name, settings)
        except Exception as exc:  # noqa: BLE001 - raised again by _row, whose guard makes it UNKNOWN
            out[name] = exc
    return out


def read_all(ctx: Context, settings: Settings) -> dict[str, tuple[float, Reading] | Exception]:
    """Every reading, or what stopped it; each group under its own allowance, so the board's ceiling pays nothing."""
    out: dict[str, tuple[float, Reading] | Exception] = {}
    budget = budget_of(ctx.gh)
    for resource, points, names in (("core", CORE_CALLS, CORE_READINGS), ("graphql", GRAPHQL_POINTS, GRAPHQL_READINGS)):
        if budget is None:  # a reader built without a run's budget
            out |= _read_group(ctx, settings, names)
            continue
        with budget.allowance(resource, points, f"section {SECTION}"):
            out |= _read_group(ctx, settings, names)
    return out


def _row(ctx: Context, settings: Settings, got: tuple[float, Reading] | Exception, series: history.Series,
         build: Builder, row_id: str, target: str) -> Row:
    if isinstance(got, Exception):
        raise got
    return build(Seen(ctx, settings, got[0], got[1], series), row_id, target)


def _measured(readings: Mapping[str, tuple[float, Reading] | Exception],
              settings: Settings) -> dict[str, tuple[float, float]]:
    """The numbers to keep: those of the readings that answered, a watched thread's only when one is declared."""
    return {metric(key, settings): (got[0], float(str(got[1][key]))) for name, keys in METRICS.items()
            if not isinstance(got := readings[name], Exception) for key in keys if key in got[1]}


def collect(ctx: Context) -> list[Row]:
    settings = load(ctx.repo_root / CONFIG_NAME)
    if not settings.enabled:
        return [Row("github_growth", SECTION, Status.NA, f"off: {KEY}.enabled is false", "no target: switched off")]
    readings = read_all(ctx, settings)
    series: history.Series = {}
    broken: list[Row] = []
    try:
        series = history.record(ctx, _measured(readings, settings))
    except Exception as exc:  # noqa: BLE001 - its own UNKNOWN row; the readings themselves still stand
        broken = [unknown_row("github_history", SECTION, "the kept readings can be read and written", exc)]
    rows: list[Row] = []
    for row_id, name, template, build in ROWS:
        target = template.format(storage=settings.artifact_storage_mb, dead=settings.dead_branches_warn)
        rows += guarded(row_id, SECTION, target,
                        partial(_row, ctx, settings, readings[name], series, build, row_id, target))
    return rows + broken
