"""``host`` section: each actor's used against its budget, from the STORED measure history (actor-budgets-2026-12/5).

The budgets are ``actor_budgets:`` of the board repository's ``.hstack.yaml`` (the measuring host's config; for the
shared Mac, hstack's own), loaded by ``actor_budgets.py``'s own loader, so a repo's own entry for itself counts as it
does in ``actor_budgets.py report``. The readings are the lines ``actor_budgets.py history record`` appends hourly to
``actor_budgets.history.path``; the board reads them and NEVER runs a measure. The report document is the one
``actor_budgets_report.build`` makes from the newest measure's last :data:`WINDOW`, so the board and
``actor_budgets.py report`` cannot grade one cell two ways.

* ``host_actor_budget/<repo>/<runtime>``, one per actor with a budget: FAIL when any budgeted resource is OVER at
  the newest measure (naming resource, used, budget and the measure time); else UNMEASURED when one has no reading
  there (or only a lower bound under the budget); else PASS.
* ``host_actor_budget_totals``: the budgets' RAM and disk sums against what the research floor leaves of the host,
  FAIL when either exceeds it. A disk budget caps the GiB an actor already HOLDS, so the disk sum is set against
  ``free + held - floor`` (``actor_budgets_history.disk_room``), never ``free - floor``; while the held sum is only a
  lower bound (a ``partial`` measure), a sum above that bound reads UNMEASURED, never FAIL, and so does a sum within
  the tenth of a GiB an older measure with no exact bytes rounds either way (hstack#5768). CPU budgets are caps that
  may oversubscribe (``actor_budgets.cpu_budgets: caps``), so the CPU sum is shown and never graded, unless the config
  makes them ``reservations``.
* ``host_actor_budget_plists``: FAIL naming each launchd plist the newest measure skipped as unreadable, else PASS.
* ``host_actor_budget_history``: the history's freshness: WARN past :data:`STALE_WARN` (the recorder runs hourly),
  FAIL past :data:`STALE_FAIL`, UNKNOWN when a line is unreadable (naming the file and the line numbers).

A host with no ``actor_budgets:`` block, or a checkout without ``actor_budgets*.py``, reads one NA row naming it.
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Final

from check_platform.context import Context, guarded
from check_platform.rows import Row, Status

#: The longest ``value`` a row carries. This module's own, not ``check_platform.rows.VALUE_CHARS``: a consumer's
#: forked board need not define that name, and the rows must still load there (hstack#5666).
VALUE_CHARS: Final[int] = 400

SECTION = "host"
NA_ROW = "host_actor_budgets"
ACTOR_ROW = "host_actor_budget"
TOTALS_ROW = "host_actor_budget_totals"
HISTORY_ROW = "host_actor_budget_history"
PLISTS_ROW = "host_actor_budget_plists"
CONFIG_NAME = ".hstack.yaml"
BLOCK = "actor_budgets"
#: Two missed hourly runs of the recorder.
STALE_WARN = timedelta(hours=2)
STALE_FAIL = timedelta(hours=24)
#: The measures before the newest that give each cell its peak and p90 (the report's default window).
WINDOW = timedelta(hours=24)
WINDOW_TEXT = "24h"
BOARD_RUN = timedelta(minutes=45)  # a measure dated this little after the board time was taken while the board ran
#: The resources whose budget sum must fit what the research floor leaves; CPUs are caps (see the docstring).
HARD_SUMS = ("ram_gib", "disk_gib")
MODULES = ("actor_budgets", "actor_budgets_history", "actor_budgets_report", "actor_resources_config")
RECORD = "python3 scripts/actor_budgets.py history record"
REPORT = "python3 scripts/actor_budgets.py report"
# What actor_resources_disk.py does NOT size as held: it measures only pool worktrees, built-in .claude/worktrees
# slots and declared cache_roots, so only space outside those raises free + held - floor (hstack#5827).
UNCOUNTED_DISK = ("anything outside the pool worktrees, the .claude/worktrees slots and the declared cache_roots: "
                  "Docker data, undeclared caches, downloads, logs")
ACTOR_TARGET = "every budgeted resource at or under its budget at the newest measure"
TOTALS_TARGET = ("the RAM and disk budgets sum to no more than the host leaves after the research floor "
                 "(CPU budgets are caps, shown only)")
RESERVED_TARGET = ("the RAM, disk and CPU budgets sum to no more than the host leaves after the research floor "
                   "(CPU budgets are reservations)")
#: The report's state for a sum above a room that is only a lower bound (a ``partial`` held-disk measure).
BOUND_STATE = "exceeds a lower bound of what is left"
#: The report's state for a disk sum within the rounding of a measure with no ``free_bytes`` and ``used_bytes``.
UNPROVEN_STATE = "unproven: the disk measure has rounded GiB and no free_bytes and used_bytes"
PLISTS_TARGET = "every launchd plist of the host reads at the newest measure"
HISTORY_TARGET = (f"the newest measure is under {STALE_WARN.total_seconds() / 3600:g} h old "
                  f"(FAIL past {STALE_FAIL.total_seconds() / 3600:g} h) and every history line is readable")


@dataclass(frozen=True)
class Readings:
    """What the rows grade: the config, the history file, its lines, and the report document of the newest."""

    config: Path
    log: Path
    lines: list[dict[str, object]]
    unreadable: list[int]
    document: dict[str, object]
    newest_keys: frozenset[tuple[str, str, str]]
    labels: Mapping[str, str]
    used: Callable[[Mapping[str, object], str], bool]


def _modules() -> dict[str, ModuleType]:
    """The ``scripts`` group's budget modules; ModuleNotFoundError when this checkout does not ship them."""
    return {name: importlib.import_module(name) for name in MODULES}


def _na(value: str) -> Row:
    return Row(NA_ROW, SECTION, Status.NA, value[:VALUE_CHARS], "no target: this host declares no actor budgets")


def _absent(mods: Mapping[str, ModuleType], config: Path) -> str:
    """Why this host has no budgets to grade, or ``""``. Only NO entry at the path is absence: a directory, a FIFO
    or a dangling link is read by the loader, which refuses it naming the file type (UNKNOWN, hstack#5634)."""
    try:
        config.lstat()
    except FileNotFoundError:
        return f"{config} does not exist, so no `{BLOCK}:` block is declared here"
    if BLOCK not in mods["actor_resources_config"]._load_yaml(config):
        return (f"{config} declares no `{BLOCK}:` block: the actor budgets are graded only on the measuring "
                "host whose config declares them (for the shared Mac, hstack's own .hstack.yaml)")
    return ""


def _window(lines: Sequence[dict[str, object]],
            parse: Callable[[object], datetime | None]) -> list[dict[str, object]]:
    """The lines of the :data:`WINDOW` that ends at the newest measure (all of them when it is the only one)."""
    newest = parse(lines[-1].get("taken_at")) if lines else None
    if newest is None:
        return list(lines[-1:])
    return [line for line in lines if (when := parse(line.get("taken_at"))) is not None and when >= newest - WINDOW]


def _keys(line: Mapping[str, object] | None) -> frozenset[tuple[str, str, str]]:
    rows = line.get("actors") if line is not None else None
    return frozenset((str(row.get("kind") or ""), str(row.get("repo") or ""), str(row.get("runtime") or ""))
                     for row in (rows if isinstance(rows, list) else []) if isinstance(row, dict))


def read(mods: Mapping[str, ModuleType], ctx: Context, config: Path) -> Readings:
    """Load the budgets and the stored history; a malformed config or a multi-host window raises (UNKNOWN)."""
    history, report = mods["actor_budgets_history"], mods["actor_budgets_report"]
    layout, budgets = mods["actor_budgets"].load(config)
    log = history.history_path(budgets.history.path, os.environ, ctx.home)
    lines, unreadable = history.scan(log)
    newest = history.parse_time(lines[-1].get("taken_at")) if lines else None
    if newest is not None and newest > ctx.now + BOARD_RUN:
        raise report.ReportError(f"{log}: the newest measure {newest.isoformat()} is after the board time "
                                 f"{ctx.now.isoformat()}")
    lines = [line for line in lines if (history.parse_time(line.get("taken_at")) or ctx.now) <= ctx.now]
    document = report.build(_window(lines, history.parse_time), budgets, WINDOW_TEXT, ctx.now, layout.floor)
    return Readings(config, log, lines, unreadable, document, _keys(lines[-1] if lines else None), report.LABELS,
                    report.used)


def _number(value: object) -> str:
    """The number exactly as graded (``2.001``, never ``2``), with a whole float printed without ``.0``."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return "-"
    return str(value).removesuffix(".0")


def local_time(ctx: Context, instant: datetime) -> str:
    """The board's own ``Context.when`` where it has one; else the host's local zone, named, never bare UTC.

    A consumer whose ``check_platform`` is its own fork may carry a ``Context`` without ``when`` (hstack#5666)."""
    when = getattr(ctx, "when", None)
    if callable(when):
        return str(when(instant))
    local = instant.astimezone()
    return f"{local:%H:%M} {local:%Z} {local:%Y-%m-%d}"


def _when(ctx: Context, text: object, history: ModuleType) -> str:
    when = history.parse_time(text)
    return "no measure" if when is None else local_time(ctx, when)


def _cell_text(label: str, cell: Mapping[str, object]) -> str:
    """A lower bound keeps its ``>=`` even when it already proves the actor OVER (hstack#5634)."""
    state = str(cell["state"])
    bound = ">=" if cell["latest_partial"] else ""
    if state == "OVER":
        return f"{label} {bound}{_number(cell['latest'])} > {_number(cell['budget'])} OVER{_kept_complete(cell)}"
    if state == "unmeasured":
        return f"{label} unmeasured (budget {_number(cell['budget'])})"
    return f"{label} {bound}{_number(cell['latest'])} of {_number(cell['budget'])}{_kept_complete(cell)}"


def _kept_complete(cell: Mapping[str, object]) -> str:
    """A newer PARTIAL reading never replaces the last complete one, and says so; a marked reading says why."""
    coverage = cell.get("partial_coverage")
    if cell["latest_partial"] or cell.get("complete_at") is None:
        return f" ({cell['reading_note']})" if cell.get("reading_note") else ""
    trees = f" {coverage[0]}/{coverage[1]} trees" if isinstance(coverage, list) else ""
    return f" (last complete, {cell.get('complete_age_hours', '?')} h old; newer partial{trees})"


def _budgeted(row: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
    cells = row["resources"]
    assert isinstance(cells, dict)
    return {name: cell for name, cell in cells.items() if cell["budget"] is not None}


def _actor_action(row: Mapping[str, object], status: Status, absent: bool, blind: Sequence[str]) -> str:
    actor, source = row["actor"], row["budget_source"]
    if status is Status.FAIL:
        return (f"bring {actor} under budget: lower the effort, then the model, of its new launches and shed or "
                "queue new work with a named reason (never kill running work), reap its merged worktrees "
                f"(/clean-disk); or revise the budget at {source} with a new DECIDED")
    if absent:
        return (f"the newest measure has no {actor} row: record a measure now with `{RECORD}`; if {actor} is still "
                "absent from it, the recorder could not name its repo (give it its `name` and `path` in "
                f"`actor_resources.repos` of {source}, so no environment variable decides; `{REPORT}` lists the "
                "names measured)")
    return (f"the newest measure took no full {', '.join(blind)} reading for {actor}: run `{REPORT}` and fix what "
            "the measure (`actor_resources.py measure`) could not read")


def actor_row(found: Readings, row: Mapping[str, object], ctx: Context, history: ModuleType) -> Row:
    """One budgeted actor, graded at the newest measure."""
    cells = _budgeted(row)
    over = [name for name, cell in cells.items() if cell["state"] == "OVER"]
    blind = [found.labels[name] for name, cell in cells.items() if cell["state"] in ("unmeasured", "partial")]
    status = Status.FAIL if over else Status.UNMEASURED if blind else Status.PASS
    absent = (str(row["kind"]), str(row["repo"]), str(row["runtime"])) not in found.newest_keys
    at = _when(ctx, found.document["latest_at"], history)
    value = f"{row['actor']} at {at}: " + "; ".join(_cell_text(found.labels[name], cell)
                                                   for name, cell in cells.items())
    action = "" if status is Status.PASS else _actor_action(row, status, absent, blind)
    return Row(f"{ACTOR_ROW}/{row['repo']}/{row['runtime']}", SECTION, status, value[:VALUE_CHARS],
               f"{ACTOR_TARGET} ({row['budget_source']})", (str(found.log), str(row["budget_source"])), action)


def _sum_text(found: Readings, row: Mapping[str, object]) -> str:
    label = found.labels[str(row["resource"])]
    if row["resource"] == "disk_gib":  # held-bytes budgets: the room is free + held - floor
        least = ">=" if row.get("room_is_lower_bound") else ""  # a partial held sum: both are minimums (#5768)
        held = "unmeasured" if row.get("held") is None else least + _number(row.get("held"))
        text = row.get("left_bound_text")  # the bound rounded DOWN from the exact room, never the float (#5768)
        left = text if isinstance(text, str) else ("~" if row.get("room_is_estimate") else "") + _number(row["left"])
        return (f"{label} budgets sum {_number(row['budget_sum'])} vs {left} left (free "
                f"{_number(row['capacity'])} + held {held} - floor {_number(row['research_floor'])}) ({row['state']})")
    return (f"{label} budgets sum {_number(row['budget_sum'])} vs {_number(row['left'])} left after the research "
            f"floor {_number(row['research_floor'])} ({row['state']})")


def _unbudgeted(found: Readings) -> str:
    rows = found.document["actors"]
    assert isinstance(rows, list)
    names = [str(row["actor"]) for row in rows if row["kind"] in ("session", "repo") and not row["budgeted"]
             and (str(row["kind"]), str(row["repo"]), str(row["runtime"])) in found.newest_keys
             and found.used(row, "latest")]  # the board grades the newest measure, not the window
    return f"; {len(names)} measured actor(s) with no budget: {', '.join(names[:6])}" if names else ""


def totals_row(found: Readings) -> Row:
    """The budget sums against what the host leaves after the research floor, at the newest measure."""
    every = found.document["totals"]
    assert isinstance(every, list)
    sums = {str(row["resource"]): row for row in every}
    hard = [sums[name] for name in HARD_SUMS]
    cpu = sums["cpus"]
    reserved = found.document["cpu_budgets"] == "reservations"
    graded = [*hard, cpu] if reserved else hard
    over = [row for row in graded if row["state"] in ("exceeds what is left", "OVERSUBSCRIBED: reservations")]
    blind = [row for row in graded if row["state"] in ("no capacity reading", BOUND_STATE, UNPROVEN_STATE)]
    status = Status.FAIL if over else Status.UNMEASURED if blind else Status.PASS
    value = "; ".join(_sum_text(found, row) for row in (*hard, cpu)) + _unbudgeted(found)
    action = _totals_action(found, status, over, blind)
    target = RESERVED_TARGET if reserved else TOTALS_TARGET
    return Row(TOTALS_ROW, SECTION, status, value[:VALUE_CHARS], target, (str(found.log), str(found.config)), action)


def _totals_action(found: Readings, status: Status, over: Sequence[Mapping[str, object]],
                   blind: Sequence[Mapping[str, object]]) -> str:
    """Disk budgets cap held bytes, so a disk sum over the room is cleared by freeing space (or by lowering a budget
    at its review); RAM and reserved CPUs by lowering their budgets."""
    if status is Status.UNMEASURED:
        if any(row["state"] == BOUND_STATE for row in blind):
            return (f"the disk GiB the actors hold is only a lower bound at the newest measure, so the room is too: "
                    f"record a measure that sizes every tree with `{RECORD}`")
        if any(row["state"] == UNPROVEN_STATE for row in blind):
            return (f"the newest measure records free and held disk as GiB rounded to a tenth, with no `free_bytes` "
                    f"and `used_bytes`, so the disk sum is within that rounding of the room: record a measure with "
                    f"exact bytes with `{RECORD}`")
        return f"the newest measure has no host capacity reading: record one with `{RECORD}`"
    if status is not Status.FAIL:
        return ""
    parts: list[str] = []
    others = [found.labels[str(row["resource"])] for row in over if row["resource"] != "disk_gib"]
    if others:
        parts.append(f"lower the {', '.join(others)} budgets in `{BLOCK}.actors` of {found.config} (a new DECIDED)")
    if any(row["resource"] == "disk_gib" for row in over):
        parts.append(f"free disk the reader does not count ({UNCOUNTED_DISK}; reaping a measured worktree or cache "
                     "root moves GiB from held to free and leaves the room unchanged), or lower the disk GiB "
                     f"budgets in `{BLOCK}.actors` of {found.config} at their review (a new DECIDED)")
    return "; ".join(parts) + ", so the sum fits what the research floor leaves"


def _age(found: Readings, ctx: Context, history: ModuleType) -> timedelta | None:
    newest = history.parse_time(found.lines[-1].get("taken_at")) if found.lines else None
    return None if newest is None else ctx.now - newest


def _stale_action(found: Readings) -> str:
    return (f"the hourly recorder (`{RECORD}`, a scheduled job on this host) has stopped writing {found.log}: "
            "read its log and its schedule, then record one measure by hand")


def history_row(found: Readings, ctx: Context, history: ModuleType) -> Row:
    """The history's freshness and readability; FAIL (stale past a day) outranks UNKNOWN (an unreadable line)."""
    age = _age(found, ctx, history)
    if age is None and found.unreadable:
        numbers = ", ".join(map(str, found.unreadable[:10]))
        return Row(HISTORY_ROW, SECTION, Status.UNKNOWN, f"{found.log} holds no readable measure: unreadable "
                   f"line(s) {numbers}"[:VALUE_CHARS], HISTORY_TARGET, (str(found.log),),
                   f"repair or remove line(s) {numbers} of {found.log}, then check the hourly recorder `{RECORD}`")
    if age is None:
        return Row(HISTORY_ROW, SECTION, Status.UNMEASURED, f"{found.log} holds no measure", HISTORY_TARGET,
                   (str(found.log),), f"start the hourly recorder `{RECORD}` on this host")
    hours = round(age.total_seconds() / 3600, 1)
    value = (f"newest measure {_when(ctx, found.lines[-1].get('taken_at'), history)} ({hours:g} h old), "
             f"{len(found.lines)} measure(s) kept in {found.log}")
    actions = [_stale_action(found)] if age > STALE_WARN else []
    if found.unreadable:
        value += f"; unreadable line(s) {', '.join(map(str, found.unreadable[:10]))} of {found.log}"
        actions.append(f"repair or remove line(s) {', '.join(map(str, found.unreadable[:10]))} of {found.log} "
                       "(the recorder keeps an unreadable line, never prunes it)")
    status = (Status.FAIL if age > STALE_FAIL else Status.UNKNOWN if found.unreadable
              else Status.WARN if age > STALE_WARN else Status.PASS)
    return Row(HISTORY_ROW, SECTION, status, value[:VALUE_CHARS], HISTORY_TARGET, (str(found.log),),
               "; ".join(actions))


def plists_row(found: Readings) -> Row:
    """FAIL naming each launchd plist the newest measure could not read (malformed XML, a deadline) and its cause.

    The measure skips such a plist and goes on, so every actor still grades from the rest of the reading; this row
    is what keeps the skipped plist from staying silent."""
    if not found.lines:
        status = Status.UNKNOWN if found.unreadable else Status.UNMEASURED
        return Row(PLISTS_ROW, SECTION, status, f"{found.log} holds no readable measure", PLISTS_TARGET,
                   (str(found.log),), "check the history row for the recorder status")
    newest = found.lines[-1]
    unread = newest.get("plists_unread")
    if not isinstance(unread, list):
        detail = (f"expected a list, found {type(unread).__name__}" if "plists_unread" in newest else "field absent")
        return Row(PLISTS_ROW, SECTION, Status.UNKNOWN, f"newest measure plists_unread: {detail}",
                   PLISTS_TARGET, (str(found.log),), "record a fresh measure with the current recorder")
    for index, cause in enumerate(unread):
        if not isinstance(cause, str) or not cause.strip():
            detail = f"plists_unread[{index}]: expected a nonblank string"
            return Row(PLISTS_ROW, SECTION, Status.UNKNOWN, detail, PLISTS_TARGET, (str(found.log),),
                       "check the recorded entry and take a fresh measure")
    if not unread:
        return Row(PLISTS_ROW, SECTION, Status.PASS, "the newest measure read every launchd plist",
                   PLISTS_TARGET, (str(found.log),), "")
    return Row(PLISTS_ROW, SECTION, Status.FAIL, ("unreadable plist: " + "; ".join(unread))[:VALUE_CHARS],
               PLISTS_TARGET, (str(found.log), *unread),
               "check each reported cause (the full list is in the evidence): have the owner correct malformed XML "
               "or invalid plist values, or investigate host load and retry a read that exceeded its deadline; "
               "the measure never edits a plist")


def _refused(config: Path, exc: Exception) -> Row:
    """The budgets or the history the loader refuses: UNKNOWN, naming the cause and what fixes it.

    A repo name the host's layout does not know usually means a repo has no explicit ``name`` in
    ``actor_resources.repos``, so the layout named it from this process's checkout variables (``<PREFIX>_REPO``)."""
    action = (f"fix what `{REPORT}` refuses: correct `{BLOCK}:` in {config} (give every repo its `name` and `path` "
              "in `actor_resources.repos`, so no environment variable decides its name), keep one history per host "
              "and make it a regular file, or fix the clock of the host that stamped a measure in the future")
    return Row(NA_ROW, SECTION, Status.UNKNOWN, f"{type(exc).__name__}: {exc}"[:VALUE_CHARS],
               "the actor budgets and their stored history read", (str(config),), action)


def _rows(ctx: Context, config: Path) -> list[Row]:
    try:
        mods = _modules()
    except ModuleNotFoundError as exc:
        if exc.name != MODULES[0]:  # the reader ships but cannot import a dependency: a broken install, UNKNOWN
            raise ImportError(f"the actor budget reader for {config} cannot import `{exc.name}`") from exc
        return [_na(f"this checkout does not ship the actor budget reader (`{exc.name}` is missing): the `scripts` "
                    "group carries scripts/actor_budgets.py")]
    refused = (mods["actor_resources_config"].ConfigError, mods["actor_budgets_report"].ReportError,
               mods["actor_budgets_history"].HistoryError)
    try:
        reason = _absent(mods, config)
        if reason:
            return [_na(reason)]
        found = read(mods, ctx, config)
    except refused as exc:
        return [_refused(config, exc)]
    history = mods["actor_budgets_history"]
    rows = found.document["actors"]
    assert isinstance(rows, list)
    actors = [actor_row(found, row, ctx, history) for row in rows if row["budgeted"]]
    return [history_row(found, ctx, history), plists_row(found), totals_row(found), *actors]


def collect(ctx: Context, config: Path | None = None) -> list[Row]:
    """The actor budget rows of the board repository's config (``config`` replaces it in tests)."""
    path = config if config is not None else ctx.repo_root / CONFIG_NAME
    return guarded(NA_ROW, SECTION, "the actor budgets and their stored history read", lambda: _rows(ctx, path))
