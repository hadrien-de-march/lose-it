"""``host`` section: the remote CI hosts' actors against their budgets, from STORED histories (actor-budgets/8).

The hosts and budgets are ``actor_budgets.remote`` of the board repository's ``.hstack.yaml`` (the CI boxes of
``linux_runners.pool.guest_boxes``); the readings are what ``actor_budgets_remote.py record`` appended to each
host's own history, and the outcome of its newest attempt (``<host>.last.json``). The board never reads a host.

* ``host_actor_budget_remote_history/<host>``, one per host: UNKNOWN when the newest attempt did not answer (naming
  the host, its target and the error), else the freshness of its newest measure like the Mac's history row (WARN
  past 2 h, FAIL past 24 h, UNMEASURED with none, UNKNOWN naming unreadable lines). Its value names the measured
  actors that have no budget, so an unbudgeted runner is visible, never read as within budget.
  A research box (``actor_budgets.remote.research``, row 8b) is the same row: its measure is the research brain's
  facts file, and a file that is missing, malformed or past its age bound is a failed attempt, so UNKNOWN, never a
  pass.
* ``host_actor_budget_remote/<host>/<repo>/<runtime>``, one per budgeted actor: FAIL when a budgeted resource is OVER
  at the newest measure (naming host, resource, reading and budget); UNKNOWN when the newest attempt did not answer
  or the newest measure is past 24 h (an old PASS is no reading); UNMEASURED when a budgeted resource has no reading
  there; else PASS.

A config with no ``actor_budgets.remote`` block, or a checkout without the reader, reads one NA row.
"""

from __future__ import annotations

import functools
import importlib
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Final

from check_platform.actor_budget_rows import (
    STALE_FAIL,
    STALE_WARN,
    VALUE_CHARS,
    WINDOW,
    WINDOW_TEXT,
    _cell_text,
    local_time,
)
from check_platform.context import Context, guarded
from check_platform.rows import Row, Status

SECTION = "host"
PLACE: Final = 70
NA_ROW = "host_actor_budget_remote"
ACTOR_ROW = "host_actor_budget_remote"
HISTORY_ROW = "host_actor_budget_remote_history"
CONFIG_NAME = ".hstack.yaml"
MODULES = ("actor_budgets_remote", "actor_budgets_history", "actor_budgets_report")
RECORD = "python3 scripts/actor_budgets_remote.py record"
REPORT = "python3 scripts/actor_budgets_remote.py report --host"
ACTOR_TARGET: Final = "every budgeted resource at or under its budget at the newest measure of the host"
HISTORY_TARGET: Final = ("the newest attempt answered and the newest measure is under "
                         f"{STALE_WARN.total_seconds() / 3600:g} h old "
                         f"(FAIL past {STALE_FAIL.total_seconds() / 3600:g} h)")


def _modules() -> dict[str, ModuleType]:
    return {name: importlib.import_module(name) for name in MODULES}


def _na(value: str) -> Row:
    return Row(NA_ROW, SECTION, Status.NA, value[:VALUE_CHARS], "no target: no remote host declares actor budgets")


def last_attempt(path: Path) -> dict[str, object] | None:
    """The newest attempt's outcome, None when no attempt was recorded; an unreadable file reads as a failure."""
    try:
        found: object = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"{path} is unreadable: {exc}"}
    return found if isinstance(found, dict) else {"ok": False, "error": f"{path} is not a JSON object"}


def _window(lines: Sequence[dict[str, object]],
            parse: Callable[[object], datetime | None]) -> list[dict[str, object]]:
    """The lines of the 24 h that end at the host's newest measure (the newest alone when it has no time)."""
    newest = parse(lines[-1].get("taken_at")) if lines else None
    if newest is None:
        return list(lines[-1:])
    return [line for line in lines if (when := parse(line.get("taken_at"))) is not None and when >= newest - WINDOW]


def _failed(attempt: Mapping[str, object] | None) -> str:
    """The error of a newest attempt that did not answer, else ``""``."""
    if attempt is None or attempt.get("ok") is True:
        return ""
    return str(attempt.get("error") or "the attempt recorded no error text")


def _notes(attempt: Mapping[str, object] | None) -> str:
    """What the newest attempt says of a research box's disk (its volume, its largest folder), else ``""``."""
    notes = attempt.get("notes") if attempt is not None else None
    return "".join(f"; {note}" for note in notes) if isinstance(notes, list) else ""


def _unbudgeted(document: Mapping[str, object], used: object) -> str:
    rows = document["actors"]
    assert isinstance(rows, list) and callable(used)
    names = [str(row["actor"]) for row in rows if row["kind"] in ("session", "repo") and not row["budgeted"]
             and used(row, "latest")]
    return f"; {len(names)} measured actor(s) with no budget: {', '.join(names[:6])}" if names else ""


def history_row(host: str, log: Path, lines: Sequence[dict[str, object]], unreadable: Sequence[int],
                attempt: Mapping[str, object] | None, extra: str, ctx: Context, mods: Mapping[str, ModuleType]) -> Row:
    """The host's freshness: a failed newest attempt (UNKNOWN) outranks the age of its last good measure."""
    rid = f"{HISTORY_ROW}/{host}"
    newest = mods["actor_budgets_history"].parse_time(lines[-1].get("taken_at")) if lines else None
    age = None if newest is None else ctx.now - newest
    held = "no measure" if newest is None else f"newest measure {local_time(ctx, newest)} ({_hours(age)} h old)"
    error = _failed(attempt)
    if error:
        return Row(rid, SECTION, Status.UNKNOWN, f"{host} did not answer its newest reading: {error}; {held}"
                   [:VALUE_CHARS], HISTORY_TARGET, (str(log),),
                   f"read why `{RECORD} --host {host}` failed (a CI box: its read-only ssh reading; "
                   "a research box: the research brain's facts file, missing, unreadable or past its age bound) "
                   "and rerun it; until it answers its actors are not graded")
    if age is None:
        status = Status.UNKNOWN if unreadable else Status.UNMEASURED
        return Row(rid, SECTION, status, f"{log} holds no readable measure", HISTORY_TARGET, (str(log),),
                   f"schedule the hourly recorder `{RECORD}` on the measuring host, then read this row again")
    status = (Status.FAIL if age > STALE_FAIL else Status.UNKNOWN if unreadable
              else Status.WARN if age > STALE_WARN else Status.PASS)
    value = f"{host}: {held}, {len(lines)} measure(s) kept" + extra
    if unreadable:
        value += f"; unreadable line(s) {', '.join(map(str, unreadable[:10]))} of {log}"
    action = "" if status is Status.PASS else (f"the recorder `{RECORD}` has not written {log} for {_hours(age)} h "
                                               "(or a line is unreadable): read its log and schedule, then record")
    return Row(rid, SECTION, status, value[:VALUE_CHARS], HISTORY_TARGET, (str(log),), action)


def _hours(age: timedelta | None) -> str:
    return "?" if age is None else f"{round(age.total_seconds() / 3600, 1):g}"


def actor_row(host: str, row: Mapping[str, object], labels: Mapping[str, str], error: str, age: timedelta | None,
              log: Path) -> Row:
    """One budgeted actor of ``host`` at the host's newest measure."""
    resources = row["resources"]
    assert isinstance(resources, dict)
    cells = {name: cell for name, cell in resources.items() if cell["budget"] is not None}
    over = [name for name, cell in cells.items() if cell["state"] == "OVER"]
    blind = [labels[name] for name, cell in cells.items() if cell["state"] in ("unmeasured", "partial")]
    text = "; ".join(_cell_text(labels[name], cell) for name, cell in cells.items())
    rid, source = f"{ACTOR_ROW}/{host}/{row['repo']}/{row['runtime']}", str(row["budget_source"])
    if error or age is None or age > STALE_FAIL:
        why = error or ("no measure" if age is None else f"the newest measure is {_hours(age)} h old")
        return Row(rid, SECTION, Status.UNKNOWN, f"{row['actor']} on {host}: not graded, {why}"[:VALUE_CHARS],
                   f"{ACTOR_TARGET} ({source})", (str(log), source), f"see {HISTORY_ROW}/{host}")
    status = Status.FAIL if over else Status.UNMEASURED if blind else Status.PASS
    actions = {Status.FAIL: (f"bring {row['actor']} on {host} under budget: queue or shed its new jobs with a named "
                             f"reason (never kill a running job), clean its runner's _work tree; or revise the "
                             f"budget at {source} with a new DECIDED"),
               Status.UNMEASURED: f"the newest reading of {host} took no {', '.join(blind)}: run `{REPORT} {host}`"}
    return Row(rid, SECTION, status, f"{row['actor']} on {host}: {text}"[:VALUE_CHARS], f"{ACTOR_TARGET} ({source})",
               (str(log), source), actions.get(status, ""))


def _expired_facts(attempt: Mapping[str, object] | None, age: timedelta | None, facts_source: str,
                   facts_max_age_hours: float) -> Mapping[str, object] | None:
    """``attempt``, or a failed one naming the facts file when the last stored research measure outlived the
    facts' own age bound with no newer attempt: the recorder stopped, so the old sample is no reading (the hard
    stale FAIL of the history row stays past ``STALE_FAIL``)."""
    if (facts_source and age is not None and age <= STALE_FAIL and not _failed(attempt)
            and age.total_seconds() / 3600 > facts_max_age_hours):
        return {"ok": False, "error": f"{facts_source}: stored measure is {_hours(age)} h old, "
                f"past the {facts_max_age_hours:g} h research facts bound"}
    return attempt


def host_rows(name: str, log: Path, last: Path, budgets: object, ctx: Context,
              mods: Mapping[str, ModuleType], facts_source: str = "", facts_max_age_hours: float = 0.0) -> list[Row]:
    """The freshness row of host ``name``, then one row per budgeted actor (``budgets`` its ``Budgets``).
    ``facts_source`` and its age bound are a research box's: past it the stored measure is not graded."""
    history, report = mods["actor_budgets_history"], mods["actor_budgets_report"]
    lines, unreadable = history.scan(log)
    attempt = last_attempt(last)
    document = report.build(_window(lines, history.parse_time), budgets, WINDOW_TEXT, ctx.now)
    newest = history.parse_time(lines[-1].get("taken_at")) if lines else None
    age = None if newest is None else ctx.now - newest
    attempt = _expired_facts(attempt, age, facts_source, facts_max_age_hours)
    extra = _notes(attempt) + _unbudgeted(document, report.used)
    rows = [history_row(name, log, lines, unreadable, attempt, extra, ctx, mods)]
    actors = document["actors"]
    assert isinstance(actors, list)
    error = _failed(attempt)
    if unreadable:  # an older readable sample is not the host's newest reading
        damage = f"unreadable history line(s) {', '.join(map(str, unreadable[:10]))} in {log}"
        error = f"{error}; {damage}" if error else damage
    return rows + [actor_row(name, row, report.LABELS, error, age, log) for row in actors if row["budgeted"]]


def _rows(ctx: Context, config: Path) -> list[Row]:
    try:
        mods = _modules()
    except ModuleNotFoundError as exc:
        if exc.name not in MODULES:  # a reader that ships but cannot import a dependency: a broken install
            raise ImportError(f"the remote actor budget reader for {config} cannot import `{exc.name}`") from exc
        return [_na(f"this checkout does not ship the remote actor budget reader (`{exc.name}` is missing)")]
    if not config.is_file():
        return [_na(f"{config} does not exist, so no `actor_budgets.remote` block is declared here")]
    cli = mods["actor_budgets_remote"]
    loaded = cli.load_optional(config)
    if loaded is None:
        return [_na(f"{config} declares no `actor_budgets.remote` block: no remote CI host is measured here")]
    _layout, remote = loaded
    rows: list[Row] = []
    for host in remote.hosts:
        build = functools.partial(host_rows, str(host.name), remote.history(host.name, ctx.home),
                                  remote.last(host.name, ctx.home), cli.host_budgets(remote, host), ctx, mods,
                                  host.facts or "", host.facts_max_age_hours)
        rows += guarded(f"{HISTORY_ROW}/{host.name}", SECTION, HISTORY_TARGET, build)
    return rows


def collect(ctx: Context, config: Path | None = None) -> list[Row]:
    """The remote actor budget rows of the board repository's config (``config`` replaces it in tests)."""
    path = config if config is not None else ctx.repo_root / CONFIG_NAME
    return guarded(NA_ROW, SECTION, "the remote hosts' actor budgets and their stored histories read",
                   lambda: _rows(ctx, path))
