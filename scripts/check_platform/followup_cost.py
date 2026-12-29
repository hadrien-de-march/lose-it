"""``issues_followup_cost`` as a measurement: what the repairs of review remarks used, per section they closed.

1. A repair is a pull request merged in the last :data:`DAYS` days whose text has a ``Sections:`` line
   (``_deferral_theme_close.declared_sections``); it closed the sections of the parents that line names.
2. The calls made for a work folder belong to the change that this folder pushes next, and after its last push to the
   last one (:mod:`check_platform.followup_cost_pushes`).
3. Each call is read in the transcripts of this machine, under three readings
   (:mod:`check_platform.followup_cost_calls`), and priced in % of the weekly limit by the gauge's weights and the rate
   of ``retro.pricing``: the budget table's, Fable apart, else the gauge's one rate for every model, which the row says.

A repair without a recorded folder, or whose folder no call names, is named on the row: neither its cost nor its
sections enter the quotient, for it is unread, not free. With fewer than :data:`MIN_SHARE` of the repairs read there is
no measurement, and :func:`measure` answers why (:class:`Unmeasured`); the caller keeps its estimate. The week is kept
for :data:`KEPT_S`, for reading it takes most of a minute.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final

from check_platform import followup_cost_calls as made
from check_platform import followup_cost_pushes as pushed
from check_platform.context import CACHE_RETENTION_SECONDS, TTL_LIVE_SECONDS, Context
from check_platform.rows import MeasureError

if TYPE_CHECKING:
    from retro.pricing import Pricing

DAYS: Final = 7
#: UNVALIDATED: with less than half of the repairs read, the quotient says nothing about the others.
MIN_SHARE: Final = 0.5
#: UNVALIDATED: GitHub's search finds a merge some minutes after it; a day this long over is asked once and kept.
SETTLED: Final = timedelta(hours=6)
#: UNVALIDATED: a quotient over seven days moves little in six hours.
KEPT_S: Final = 6 * 3600.0
#: How many left-out repairs an evidence line names before it counts the rest, and how many dearest ones are shown.
NAMED: Final = 12
DEAREST: Final = 5
ONE_RATE: Final = ("priced at one rate for every model, so Fable's calls may cost more than shown: a budget table "
                   "(`retro.pricing_file` in .hstack.yaml) can give each family its own")
QUERY: Final = (
    "query($q:String!,$cursor:String){rateLimit{cost} search(type:ISSUE,query:$q,first:50,after:$cursor){issueCount "
    "pageInfo{hasNextPage endCursor} nodes{... on PullRequest{number body headRefName}}}}")


@dataclass(frozen=True)
class Repair:
    """One merged repair; ``sections`` is 0 when its ``Sections:`` line cannot be read."""

    number: int
    branch: str
    sections: int


def _kept_repairs(raw: object) -> list[Repair]:
    """The repairs as the board's cache keeps them: ``[number, branch, sections]`` each."""
    if not isinstance(raw, list):
        raise MeasureError("the kept repairs", f"they are a {type(raw).__name__}")
    return [Repair(int(number), str(branch), int(sections)) for number, branch, sections in raw]


@dataclass(frozen=True)
class Unmeasured:
    """Why there is no measurement, and the repairs and records it lacks."""

    why: str
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class Week:
    """The repairs of the week, the percent of each branch under :data:`made.READINGS`, and what was not read.
    ``pushed`` holds the repairs' branches with a recorded folder; ``looked`` whether the transcripts were read, and
    ``one_rate`` whether every model was priced alike."""

    repairs: tuple[Repair, ...]
    pushed: frozenset[str]
    percent: Mapping[str, Sequence[float]]
    unread: int
    faults: tuple[str, ...]
    looked: bool = True
    one_rate: bool = False

    def _why_not(self, repair: Repair) -> str:
        """Why a repair is outside the quotient; empty when it is in it."""
        if not repair.sections:
            return "its Sections: line cannot be read"
        if sum(other.branch == repair.branch for other in self.repairs) > 1:
            return "several repairs shared its branch"
        if repair.branch not in self.pushed:
            return "no push record names its folder"
        if not self.looked:
            return "not looked for, as too few of the repairs have a recorded folder"
        return "" if self.percent.get(repair.branch, (0.0,))[0] > 0 else "no call names its folder"

    def read(self) -> dict[int, tuple[Repair, Sequence[float]]]:
        """The repairs in the quotient: those with a call that names their folder. The calls around one alone may be
        another's work."""
        return {one.number: (one, self.percent[one.branch]) for one in self.repairs if not self._why_not(one)}

    def left_out(self) -> tuple[str, ...]:
        """The repairs outside the quotient, by cause, then the records that could not be read."""
        causes: dict[str, list[int]] = defaultdict(list)
        for repair in self.repairs:
            if why := self._why_not(repair):
                causes[why].append(repair.number)
        lines = [f"{why}: {', '.join(f'#{number}' for number in sorted(numbers)[:NAMED])}"
                 + (f" and {len(numbers) - NAMED} more" if len(numbers) > NAMED else "")
                 for why, numbers in sorted(causes.items())]
        return (*lines, *([f"{self.unread} transcript line(s) unread"] if self.unread else []), *self.faults)

    def to_json(self) -> dict[str, object]:
        return {"repairs": [[one.number, one.branch, one.sections] for one in self.repairs], "unread": self.unread,
                "pushed": sorted(self.pushed), "percent": {k: list(v) for k, v in self.percent.items()},
                "faults": list(self.faults), "looked": self.looked, "one_rate": self.one_rate}

    @staticmethod
    def of(raw: object) -> Week:
        if not isinstance(raw, dict):
            raise MeasureError("the kept week of repairs", f"it is a {type(raw).__name__}")
        return Week(tuple(_kept_repairs(raw["repairs"])),
                    frozenset(raw["pushed"]), {str(k): tuple(v) for k, v in raw["percent"].items()},
                    int(raw["unread"]), tuple(raw["faults"]), bool(raw["looked"]), bool(raw["one_rate"]))


@dataclass(frozen=True)
class Cost:
    """The measured percent per section under the three readings, and what it stands on."""

    each: Sequence[float]
    sections: int
    week: Week

    @property
    def value(self) -> str:
        low, cost, high = self.each
        return (f"{cost:.3f} % per section measured (at least {low:.3f}, at most {high:.3f}): {len(self.week.read())} "
                f"of {len(self.week.repairs)} repairs merged in {DAYS} days could be read and closed {self.sections} "
                "sections")

    @property
    def evidence(self) -> tuple[str, ...]:
        dearest = sorted(self.week.read().values(), key=lambda pair: -pair[1][1])[:DEAREST]
        return (*([ONE_RATE] if self.week.one_rate else []),
                *(f"#{one.number}: {points[1]:.2f} %, {one.sections} section(s)" for one, points in dearest),
                *self.week.left_out())


def _repair(node: Mapping[str, object]) -> Repair | None:
    """The repair a merged pull request is; ``None`` for one without a ``Sections:`` line."""
    from _deferral_theme_close import declared_sections  # scripts/
    from _deferral_theme_sections import ThemeSectionError

    number, branch = node.get("number"), node.get("headRefName")
    if not isinstance(number, int) or not isinstance(branch, str):
        raise MeasureError("gh api graphql (merged repairs)", "a merged pull request came without its number or branch")
    try:
        parents = declared_sections(str(node.get("body") or ""))
    except ThemeSectionError:  # why: it is a repair all the same, and the row names it
        return Repair(number, branch, 0)
    return Repair(number, branch, len(parents)) if parents else None


def _day(ctx: Context, day: datetime) -> list[Repair]:
    """The repairs merged on *day* (UTC). The key says whether the day was over: an answer read while it ran is not the
    whole day's."""
    from issue_flow.gh_read import as_list, as_whole, data_of, pages

    words = f'repo:{ctx.repo} is:pr is:merged merged:{day:%Y-%m-%d}..{day:%Y-%m-%d} "Sections:" in:body'
    what = f"repairs merged on {day:%Y-%m-%d}"

    def ask() -> object:
        found, seen, total = [], 0, 0
        for page in pages(what, lambda cursor: data_of(
                ctx.gh.graphql_uncached(QUERY, {"q": words, **cursor})).get("search")):
            nodes, total = as_list(page, what), as_whole(page.get("issueCount"), what)
            seen += len(nodes)
            found += [repair for node in nodes if (repair := _repair(node))]
        if seen < total:
            raise MeasureError("gh api graphql (merged repairs)", f"{what}: {seen} read, GitHub counts {total}")
        return [[one.number, one.branch, one.sections] for one in found]

    over = ctx.now - (day + timedelta(days=1)) > SETTLED
    kept = ctx.gh.remember(f"followup-cost-day:v1:{ctx.repo}:{day:%Y-%m-%d}:{'over' if over else 'running'}",
                           CACHE_RETENTION_SECONDS if over else TTL_LIVE_SECONDS, ask)
    return _kept_repairs(kept)


def _midnight(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def repairs(ctx: Context) -> tuple[Repair, ...]:
    """The repairs merged in the last :data:`DAYS` days, today included."""
    today = _midnight(ctx.now)
    return tuple({one.number: one for back in range(DAYS) for one in _day(ctx, today - timedelta(days=back))}.values())


def _price(pricing: Pricing) -> made.Price:
    """The percent of the general weekly limit of one API message, a Fable one at its own rate."""
    from claude_usage_burn_model import Weights  # scripts/
    from retro.pricing import is_fable

    weights = Weights()
    rates = {"input_tokens": weights.input, "output_tokens": weights.output,
             "cache_creation_input_tokens": weights.cache_write, "cache_read_input_tokens": weights.cache_read}

    def price(message: dict[str, object]) -> float:
        usage = message["usage"]
        if not isinstance(usage, dict):
            raise TypeError(f"usage is a {type(usage).__name__}")
        effective = sum(int(usage.get(kind) or 0) * rate for kind, rate in rates.items())
        fable = is_fable(str(message.get("model") or ""))
        return pricing.general_pct(effective if fable else 0.0, 0.0 if fable else effective)

    return price


def _pricing(ctx: Context) -> Pricing | Unmeasured:
    """The rate the retrospective prices a token at, or why there is none."""
    try:
        from claude_usage_burn_model import DEFAULT_STATE_FILE  # scripts/
        from retro import config, pricing  # the optional retro group
        from retro.records import RecordError, home_path
    except ImportError as exc:  # also a folder that only kept its __pycache__
        if (exc.name or "").partition(".")[0] != "retro":
            raise
        return Unmeasured("the retro template group, which holds the price table, is not rendered here")
    try:
        table = config.load().pricing_file
        return pricing.load(home_path(table, ctx.home) if table else None, home_path(DEFAULT_STATE_FILE, ctx.home))
    except (config.ConfigError, RecordError) as exc:
        return Unmeasured("the price table cannot be read", (str(exc),))


def per_branch(paths: Sequence[Path], folders: Mapping[str, Sequence[pushed.Push]], since: datetime, home: Path,
               price: Callable[[dict[str, object]], float]) -> tuple[dict[str, list[float]], int]:
    """The percent of each branch under the three readings, and the transcript lines that could not be read."""
    looked_for, unread = made.Folders(folders, home), 0
    found: dict[str, list[float]] = defaultdict(lambda: [0.0] * len(made.READINGS))
    for path in paths:
        calls, skipped = made.read_calls(path, f"{since:{pushed.STAMP}}", looked_for, price)
        unread += skipped
        for counted, folder, at, percent in made.spent(calls):
            points = found[pushed.change_of(folders[folder], at)]
            for reading in range(len(points) - counted, len(points)):
                points[reading] += percent
    return dict(found), unread


def read_week(ctx: Context, pricing: Pricing, pushes: pushed.Pushes, since: datetime) -> Week:
    """The week. The transcripts are read only when enough repairs have a recorded folder to say anything."""
    merged = repairs(ctx)
    known = frozenset(one.branch for one in merged) & pushes.branches
    if not merged or sum(one.branch in known for one in merged) < MIN_SHARE * len(merged):
        return Week(merged, known, {}, 0, pushes.faults, looked=False)
    percent, unread = per_branch(made.transcripts(ctx.home, since), pushes.folders, since, ctx.home, _price(pricing))
    return Week(merged, known, {branch: percent[branch] for branch in sorted(known & percent.keys())}, unread,
                pushes.faults, one_rate=pricing.nonfable_per_general_point == pricing.fable_per_general_point)


def judge(week: Week) -> Cost | Unmeasured:
    """The quotient, or why the week gives none."""
    read, total = week.read(), len(week.repairs)
    if not total:
        return Unmeasured(f"no repair was merged in {DAYS} days", week.left_out())
    if len(read) < MIN_SHARE * total or not read:
        return Unmeasured(f"only {len(read)} of {total} repairs merged in {DAYS} days could be read", week.left_out())
    sections = sum(one.sections for one, _points in read.values())
    each = [sum(points[i] for _one, points in read.values()) / sections for i in range(len(made.READINGS))]
    return Cost(each, sections, week)


def measure(ctx: Context) -> Cost | Unmeasured:
    """The cost of a section as the transcripts of this machine show it. GitHub is asked, and the transcripts are read,
    only once a price and a push record are there."""
    key = f"followup-cost:v2:{ctx.repo}"
    kept = ctx.gh.peek(key, KEPT_S)
    if kept is None:
        pricing, since = _pricing(ctx), _midnight(ctx.now) - timedelta(days=DAYS)
        if isinstance(pricing, Unmeasured):
            return pricing
        pushes = pushed.read(ctx, since)
        if not pushes.folders:
            return Unmeasured(f"no push record of the last {DAYS} days names a work folder", pushes.faults)
        kept = ctx.gh.remember(key, KEPT_S, lambda: read_week(ctx, pricing, pushes, since).to_json())
    return judge(Week.of(kept))
