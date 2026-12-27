"""The drain of the open MEDIUM sections, beside the ``issues`` section's source rows.

* ``issues_followup_stock_flow``: open sections, and what opened and closed since a week ago. FAIL while they grow.
* ``issues_followup_pickup``: the p50 and p90 age of the open sections per theme. FAIL over a theme's target.
* ``issues_followup_cost``: the estimated AI % of the follow-ups merged since then, per closed section.
* ``issues_followup_unowned``: the trackers with old findings nobody works on (:mod:`drain_unowned`).
* ``issues_deferral_chain``: how many times a section's findings were postponed in a row (:mod:`deferral_chain_row`).
* ``issues_section_source_sha``: the sections whose Source SHA is cut short: no pickup claim can name them.
* ``issues_followup_queue``: the scheduled planner's last pass and its oldest waiting prompt. NA where it is not set up.

A repository without a theme tracker and without a past snapshot is one NA row. A failed read turns the rows that need
it UNKNOWN with its cause; a partial one never passes. One snapshot each six hours is kept in the board's state folder.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final

from check_platform import deferral_chain_row, drain_unowned
from check_platform.api_budget import budget_of
from check_platform.context import Context, state_dir
from check_platform.issue_flow_rows import _listing_reader, _permission_reader
from check_platform.rows import MeasureError, Row, Status, unknown_row

if TYPE_CHECKING:
    from followup_drain.config import Settings
    from followup_drain.history import Flow, Snapshot
    from followup_drain.model import Reading

    Reader = Callable[[Context, Settings], Reading]

SECTION: Final = "issues"
PLACE: Final = 20
DRAIN_ROW: Final = "issues_followup_drain"
FLOW_ROW: Final = "issues_followup_stock_flow"
PICKUP_ROW: Final = "issues_followup_pickup"
COST_ROW: Final = "issues_followup_cost"
SHA_ROW: Final = "issues_section_source_sha"
QUEUE_ROW: Final = "issues_followup_queue"
CONFIG_NAME: Final = ".hstack.yaml"
BLOCK: Final = "followup_drain"
COMMAND: Final = "python3 scripts/followup_drain plan"
SNAPSHOTS: Final = "followup_drain_sections.jsonl"
#: The section authors' permissions and the void checks, each answer cached by the board's reader.
REST_CALLS: Final = 10
EVIDENCE_CAP: Final = 15
STALE_TICK: Final = timedelta(hours=1)
TARGET_DRAIN: Final = "the open MEDIUM sections can be read, or there are none"
TARGET_SHA: Final = "every open section carries the 40-character Source SHA a pickup claim is keyed by"
TARGET_QUEUE: Final = "the planner's last pass is under an hour old and ended well; no prompt waits past `hold_hours`"
MERGED_QUERY: Final = (
    "query($q:String!,$cursor:String){rateLimit{cost} search(type:ISSUE,query:$q,first:50,after:$cursor){"
    "pageInfo{hasNextPage endCursor} nodes{... on PullRequest{number body}}}}")


def _settings(ctx: Context) -> Settings | None:
    """The drain's settings; ``None`` when there is no config file. A config without the block needs no PyYAML."""
    path = ctx.repo_root / CONFIG_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    from followup_drain import config  # noqa: PLC0415 - scripts/

    if BLOCK not in text:
        return config.Settings()
    from issue_flow.config import read  # noqa: PLC0415

    return config.parse(str(path), read(path))


def read_sections(ctx: Context, settings: Settings) -> Reading:
    """Every open section, by the board's counted and cached GitHub reader; nobody is asked who builds."""
    from followup_drain import reading  # noqa: PLC0415
    from followup_drain.trackers import Access  # noqa: PLC0415

    access = Access(ctx.repo, _listing_reader(ctx), _permission_reader(ctx),
                    lambda args: ctx.gh._call(list(args)))  # noqa: SLF001 - the board's counted runner
    budget = budget_of(ctx.gh)
    with budget.allowance("core", REST_CALLS, "follow-up drain rows") if budget else nullcontext():
        return reading.measure(access, settings)


def _named(exc: Exception) -> Exception:
    return exc if isinstance(exc, MeasureError) else MeasureError(COMMAND, f"{type(exc).__name__}: {exc}")


def _guarded(row_id: str, target: str, build: Callable[[], Row]) -> Row:
    try:
        return build()
    except Exception as exc:  # noqa: BLE001 - reported loudly as an UNKNOWN row, never PASS
        return unknown_row(row_id, SECTION, target, _named(exc))


def _partial(reading: Reading) -> str:
    return f"; {len(reading.unread)} tracker(s) or section(s) could not be read" if reading.unread else ""


def _graded(row_id: str, reading: Reading, bad: bool, value: str, target: str, evidence: Sequence[str],
            action: str) -> Row:
    """FAIL when *bad*; a partial reading proves no PASS, so it is UNKNOWN and names what was not read."""
    if bad:
        return Row(row_id, SECTION, Status.FAIL, value, target, tuple(evidence)[:EVIDENCE_CAP], action)
    if reading.unread:
        return Row(row_id, SECTION, Status.UNKNOWN, value, target, reading.unread[:EVIDENCE_CAP],
                   f"run `{COMMAND}`, which names each tracker and section it cannot read, and repair those")
    return Row(row_id, SECTION, Status.PASS, value, target, tuple(evidence)[:EVIDENCE_CAP])


def _no_baseline(row_id: str, ctx: Context, first: datetime | None, stock: str, target: str) -> Row:
    from followup_drain.history import WINDOW  # noqa: PLC0415

    ready = ctx.when((first or ctx.now) + WINDOW)
    return Row(row_id, SECTION, Status.UNMEASURED, f"{stock}; no snapshot is a week old yet", target, (),
               f"keep the board running: the first weekly figure comes at {ready}")


def _flow_row(ctx: Context, settings: Settings, reading: Reading, flow: Flow | None, first: datetime | None) -> Row:
    target = f"the open sections grow by at most {settings.targets.net_per_day:g} a day over a week"
    trackers = {section.tracker for section in reading.sections}
    stock = f"{len(reading.sections)} open section(s) in {len(trackers)} tracker(s){_partial(reading)}"
    if flow is None:
        return _no_baseline(FLOW_ROW, ctx, first, stock, target)
    value = f"{stock}; {flow.opened} opened, {flow.closed} closed in {flow.days:.1f} d, {flow.net_per_day:+.1f} a day"
    return _graded(FLOW_ROW, reading, flow.net_per_day > settings.targets.net_per_day, value, target, (),
                   f"take the first batches of `{COMMAND}`; when every builder is busy, raise `{BLOCK}.capacity`")


def _pickup_row(ctx: Context, settings: Settings, reading: Reading) -> Row:
    from followup_drain.history import ages_by_theme, percentile  # noqa: PLC0415

    target = f"the p90 age of a theme's open sections is at most its `{BLOCK}.targets` days"
    lines, over = [], []
    for theme, ages in ages_by_theme(reading, ctx.now).items():
        limit, p90 = settings.targets.p90_days(theme), percentile(ages, 0.9)
        lines.append(f"{theme}: {len(ages)} open, p50 {percentile(ages, 0.5):.1f} d, p90 {p90:.1f} d of {limit:g} d")
        if p90 > limit:
            over.append(theme)
    value = f"{len(over)} of {len(lines)} theme(s) over their pickup age{_partial(reading)}"
    return _graded(PICKUP_ROW, reading, bool(over), value, target, lines,
                   f"take the batches of {', '.join(over)} from `{COMMAND}` first")


def _merged_followups(ctx: Context, since: datetime) -> int:
    """The pull requests merged since then whose body declares the sections they fix."""
    from _deferral_theme_close import declared_sections  # noqa: PLC0415
    from _deferral_theme_sections import ThemeSectionError  # noqa: PLC0415
    from issue_flow.gh_read import as_list, pages  # noqa: PLC0415

    graphql, found = _listing_reader(ctx), 0
    words = f'repo:{ctx.repo} is:pr is:merged merged:>={since:%Y-%m-%dT%H:%M:%SZ} "Sections:" in:body'
    for page in pages("merged follow-ups", lambda cursor: graphql(MERGED_QUERY, {"q": words, **cursor}).get("search")):
        for node in as_list(page, "merged follow-ups"):
            try:
                found += declared_sections(str(node.get("body") or "")) is not None
            except ThemeSectionError:  # an unreadable line is still a follow-up's: it cost its launch
                found += 1
    return found


def _cost_target(settings: Settings) -> str:
    return f"at most {settings.targets.percent_per_section:g} % of the weekly AI limit per closed section, estimated"


def _cost_row(ctx: Context, settings: Settings, reading: Reading, flow: Flow | None, first: datetime | None) -> Row:
    target = _cost_target(settings)
    if flow is None:
        return _no_baseline(COST_ROW, ctx, first, "no closed section counted", target)
    spent = _merged_followups(ctx, flow.since) * settings.launch_percent
    if flow.closed == 0:
        value = f"no section closed in {flow.days:.1f} d; {spent:.2f} % estimated on merged follow-ups"
        return _graded(COST_ROW, reading, bool(reading.sections), value, target, (),
                       f"take the first batches of `{COMMAND}`")
    each = spent / flow.closed
    return _graded(COST_ROW, reading, each > settings.targets.percent_per_section,
                   f"{each:.3f} % per section: {spent:.2f} % estimated over {flow.closed} closed", target, (),
                   f"take whole batches of `{COMMAND}`: one follow-up for several sections costs one launch")


def _sha_row(reading: Reading) -> Row:
    bad = reading.malformed()
    return _graded(SHA_ROW, reading, bool(bad), f"{len(bad)} section(s) with a cut Source SHA{_partial(reading)}",
                   TARGET_SHA, [section.sha_problem() for section in bad],
                   "correct the `**Source SHA:**` line of each named comment to the parent's whole head SHA")


def _queue_state(ctx: Context, settings: Settings, state: Path) -> tuple[str, list[str]]:
    """The queue in one line, and what is wrong with it."""
    from followup_drain import decide, store  # noqa: PLC0415

    last = json.loads((state / store.STATE).read_text(encoding="utf-8"))
    at, problems = datetime.fromisoformat(last["at"]), []
    if last["exit"] != 0:
        problems.append(f"the last pass failed or was partial: {last['outcome']}"[:400])
    if ctx.now - at > STALE_TICK:
        problems.append(f"the last pass is of {ctx.when(at)}")
    entries = decide.load(state / store.LEDGER)
    waiting = [entry for entry in entries if not entry.taken_by]
    problems += [f"batch {q.batch_id} ({q.theme}) waits since {ctx.when(q.queued_at)}: {q.prompt}" for q in waiting
                 if ctx.now - q.queued_at > timedelta(hours=settings.hold_hours)]
    return f"{len(waiting)} prompt(s) wait, {len(entries) - len(waiting)} taken; last pass {ctx.when(at)}", problems


def _queue_row(ctx: Context, settings: Settings) -> Row:
    from followup_drain import store  # noqa: PLC0415

    job = f"com.hstack.followup-tick.{ctx.repo.rpartition('/')[2]}.plist"
    if not (ctx.home / "Library" / "LaunchAgents" / job).exists():
        return Row(QUEUE_ROW, SECTION, Status.NA, "the scheduled planner is not set up on this host", TARGET_QUEUE)
    state = store.state_dir(ctx.repo, ctx.home)
    if not (state / store.STATE).exists():
        return Row(QUEUE_ROW, SECTION, Status.FAIL, "the planner's job is installed and never wrote its state",
                   TARGET_QUEUE, (), "run `python3 scripts/followup_drain tick` and read its error")
    value, problems = _queue_state(ctx, settings, state)
    if not problems:
        return Row(QUEUE_ROW, SECTION, Status.PASS, value, TARGET_QUEUE)
    return Row(QUEUE_ROW, SECTION, Status.FAIL, value, TARGET_QUEUE, tuple(problems[:EVIDENCE_CAP]),
               "give each waiting batch a builder (`python3 scripts/followup_drain queue`); for a failed, partial or old "
               "pass, run `python3 scripts/followup_drain tick`, which names the cause")


def _snapshot(ctx: Context, path: Path, past: Sequence[Snapshot], reading: Reading) -> list[Row]:
    """Keep this reading; a write that fails is a row of its own, for next week's figures depend on it."""
    from followup_drain.history import record  # noqa: PLC0415

    try:
        record(path, past, reading, ctx.now)
    except OSError as exc:
        return [unknown_row(f"{FLOW_ROW}_snapshot", SECTION, f"the reading is kept in {path}", _named(exc))]
    return []


def _unowned_row(ctx: Context, settings: Settings, reading: Reading) -> Row:
    return _guarded(drain_unowned.ROW, drain_unowned.target(settings.unowned_hours),
                    lambda: drain_unowned.build(ctx, settings, reading))


def _section_rows(ctx: Context, settings: Settings, read: Reader) -> list[Row]:
    from followup_drain import history  # noqa: PLC0415

    reading = read(ctx, settings)
    path = state_dir(ctx.board, ctx.home) / SNAPSHOTS
    past = history.load(path)
    if not reading.sections and not reading.unread and not any(one.keys for one in past):
        return [Row(DRAIN_ROW, SECTION, Status.NA, "no open section in any theme tracker", TARGET_DRAIN),
                *([_unowned_row(ctx, settings, reading)] if reading.per_parent else [])]
    flow, first = history.flow(past, reading, ctx.now), past[0].at if past else None
    return [_flow_row(ctx, settings, reading, flow, first), _pickup_row(ctx, settings, reading),
            _guarded(COST_ROW, _cost_target(settings), lambda: _cost_row(ctx, settings, reading, flow, first)),
            _unowned_row(ctx, settings, reading),
            _guarded(deferral_chain_row.ROW, deferral_chain_row.TARGET, lambda: deferral_chain_row.row(ctx, reading)),
            _sha_row(reading), *_snapshot(ctx, path, past, reading)]


def collect(ctx: Context, read: Reader = read_sections) -> list[Row]:
    """The drain's rows; the queue row needs no GitHub, so it stands beside a failed reading. A test passes its own
    ``read``."""
    try:
        settings = _settings(ctx)
    except Exception as exc:  # noqa: BLE001 - reported loudly as an UNKNOWN row, never as "off"
        return [unknown_row(DRAIN_ROW, SECTION, TARGET_DRAIN, _named(exc))]
    if settings is None or not settings.enabled:
        why = f"no {CONFIG_NAME}" if settings is None else f"{CONFIG_NAME} says `{BLOCK}.enabled: false`"
        return [Row(DRAIN_ROW, SECTION, Status.NA, f"{why}: nothing was read", TARGET_DRAIN)]
    try:
        rows = _section_rows(ctx, settings, read)
    except Exception as exc:  # noqa: BLE001 - reported loudly as an UNKNOWN row, never PASS
        rows = [unknown_row(DRAIN_ROW, SECTION, TARGET_DRAIN, _named(exc))]
    return [*rows, _guarded(QUEUE_ROW, TARGET_QUEUE, lambda: _queue_row(ctx, settings))]
