"""``actor_budgets.py check``: is ONE actor over its budget now? (actor-budgets-2026-12, row 4).

    actor_budgets.py check [--repo NAME] [--cwd PATH] [--runtime claude|codex|grok|none|auto]
                           [--resource NAME]... [--max-age-hours 2] [--no-measure] [--override REASON] [--json]

The actor is ``<repo> x <runtime>``. ``--repo`` takes the layout's repo name or any alias of it (its slug, its
environment-variable prefix, its GitHub name); without it the repo is the one whose root holds ``--cwd``, else
``other``. ``--runtime auto`` (the default) reads the runtime from the worktree pool ``--cwd`` sits in.

The budget is the actor's entry (actor_budgets_config.py: the host's entry, else the repo's own, else ``default``).
The reading is the actor's row in the NEWEST line of the measure history. When that line is older than
``--max-age-hours``, the check measures now (``actor_resources.py measure``, appended to the history) and says so;
``--no-measure`` (the claim and launch paths: a measure takes minutes) reads it as UNKNOWN instead. The held-disk
reading is credited with the private bytes every release and reap of the actor freed since that measure (the
worktree event log, worktree_events.py), so a reap shows at once; claims since then are not charged.

The verdict, on the first line of the text and in ``verdict`` of ``--json``:

* ``OK``: no budgeted resource of the request is above its budget. With no budget at all, an OK says so.
* ``OVER``: at least one is; each is named with its reading, its budget and the measure's time. A lower bound (a
  partial disk sum) above the budget is OVER.
* ``UNKNOWN``: the check cannot tell (no history, a stale one under ``--no-measure``, an unreadable config, a
  budgeted reading the measure could not take, a lower bound under the budget, an unknown runtime, or a measure
  with no row of any actor of the repo: an actor missing BESIDE another of its repo was idle and reads 0).

Exit status: 0 for OK and for UNKNOWN (which warns on stderr and NEVER refuses), 75 for OVER (EX_TEMPFAIL: shed or
refuse NEW work and try later; running work is never stopped), 2 for a usage error. ``--override REASON`` turns an
OVER into exit 0 and appends the override to ``$HSTACK_ACTOR_BUDGET_OVERRIDE_LOG`` (default
``~/.hstack/actor-resources/overrides.jsonl``); an override that cannot be logged keeps exit 75. A scheduled job
starts with ``python3 scripts/actor_budgets.py check --repo <name> --runtime <runtime> --no-measure || exit 75``.

The config is ``--config``, else ``$HSTACK_ACTOR_BUDGETS_CONFIG``, else ``$HSTACK_REPO/.hstack.yaml`` (the host's
hstack checkout, whose config the hourly recorder measures with) when that file exists, else the ``.hstack.yaml``
above this script. Nothing here signals a process.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import actor_budgets_history as history
from actor_budgets_cells import note_text, reading_notes
from actor_budgets_config import OTHER_REPO, RESOURCES, Budget, Budgets
from actor_budgets_credit import freed_since, layout_name, of_actor
from actor_budgets_newest import Newest, newest_due, unseen_causes
from actor_resources_config import ConfigError, Layout
from actor_resources_procs import repo_of_path
from worktree_events import log_path as events_log
from worktree_events_net import read_events

EXIT_OK, EXIT_OVER = 0, 75
CONFIG_ENV, HOST_REPO_ENV, OVERRIDE_LOG_ENV = ("HSTACK_ACTOR_BUDGETS_CONFIG", "HSTACK_REPO",
                                               "HSTACK_ACTOR_BUDGET_OVERRIDE_LOG")
DEFAULT_OVERRIDE_LOG = "~/.hstack/actor-resources/overrides.jsonl"
#: UNVALIDATED: twice the hourly recorder's period, so one missed tick does not turn every check UNKNOWN.
DEFAULT_MAX_AGE_HOURS = 2.0
RUNTIME_CHOICES = ("claude", "codex", "grok", "none", "auto")
#: The worktree pool directory names that carry a runtime (the same names worktree_events.py reads).
POOL_RUNTIMES = (("CodexWorktrees", "codex"), ("GrokWorktrees", "grok"), ("ClaudeWorktrees", "claude"))
GIB = 1024 ** 3
CHECK_ERRORS = (ConfigError, history.HistoryError, OSError, ValueError)
LABELS = {"ai_percent_per_hour": "AI %/h", "ram_gib": "RAM GiB", "cpus": "CPUs", "disk_gib": "disk GiB",
          "disk_net_gib_per_hour": "net disk GiB/h"}


@dataclass
class Check:
    """What one check found; ``problems`` are the reasons for an UNKNOWN, ``standing`` is what an OK means."""

    repo: str
    runtime: str
    config: str
    measure: dict[str, object] = field(default_factory=dict)
    cells: list[dict[str, object]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    standing: str = "within its budget"


def config_path(explicit: str, env: Mapping[str, str], fallback: Path) -> tuple[Path, str]:
    """The config the check reads, and where that choice came from (see the module docstring)."""
    if explicit:
        return Path(explicit), "--config"
    if env.get(CONFIG_ENV):
        return Path(env[CONFIG_ENV]), f"${CONFIG_ENV}"
    host = Path(env[HOST_REPO_ENV]) / ".hstack.yaml" if env.get(HOST_REPO_ENV) else None
    if host is not None and host.is_file():
        return host, f"${HOST_REPO_ENV}/.hstack.yaml"
    return fallback, "the .hstack.yaml above this script"


def resolve_repo(layout: Layout, repo: str, cwd: str) -> tuple[str, str]:
    """``(repo, how it was found)``: ``--repo`` by name or alias, else the root holding ``--cwd``, else ``other``."""
    if repo:
        if (known := layout_name(layout, repo)) is not None:
            return known, f"--repo {repo}"
        return repo, f"--repo {repo}, a name the layout does not know (only `default` can budget it)"
    if cwd:
        from actor_resources import build_roots  # here: the measuring modules are half the import cost of a check that names its repo

        found = repo_of_path(os.path.realpath(cwd), build_roots(layout))
        if found is not None:
            return found, f"the root holding {cwd}"
        return OTHER_REPO, f"{cwd} is under no repo root, so the actor is `{OTHER_REPO}`"
    return OTHER_REPO, f"no --repo and no --cwd, so the actor is `{OTHER_REPO}`"


def resolve_runtime(runtime: str, cwd: str) -> str | None:
    """The runtime asked, or for ``auto`` the one of the pool ``cwd`` sits in; None when it cannot be told."""
    if runtime != "auto":
        return runtime
    parts = Path(cwd).parts if cwd else ()
    for directory, name in POOL_RUNTIMES:
        if directory in parts:
            return name
    return "claude" if ".claude" in parts and "worktrees" in parts else None


def actor_row(line: history.Line, layout: Layout, repo: str, runtime: str) -> dict[str, object] | None:
    """The actor's row of one history line (a ``none`` runtime is the repo's no-agent row), else None. A row's repo
    is matched through the layout's aliases: a measure taken where the ``<PREFIX>_REPO`` variables are unset (a
    LaunchAgent) names a repo by its GitHub name, one taken in a shell by its slug."""
    kind = "repo" if runtime == "none" else "session"
    rows = line.get("actors")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or (row.get("kind"), row.get("runtime")) != (kind, runtime):
            continue
        if (layout_name(layout, str(row.get("repo") or "")) or row.get("repo")) == repo:
            return row
    return None


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def judge(name: str, budget: float, row: Mapping[str, object] | None, credit_gib: float | None,
          unread: Collection[str] = ()) -> dict[str, object]:
    """One resource's cell. An actor absent from the measure had no process and no tree then: it reads 0, unless
    the measure read that resource for no actor (``unread``: then UNKNOWN). A ``credit_gib`` of None (the event log
    could not be read whole) leaves a held disk above its budget UNKNOWN: the unread releases might bring it under."""
    used = (None if name in unread else 0.0) if row is None else _number(row.get(name))
    marked = row.get("partial") if row is not None else None
    partial = isinstance(marked, list) and name in marked
    if used is not None and name == "disk_gib":
        used = max(0.0, used - (credit_gib or 0.0))
    uncredited = name == "disk_gib" and credit_gib is None
    if used is None:
        state = "UNKNOWN"
    elif used > budget:
        state = "UNKNOWN" if uncredited else "OVER"
    else:
        state = "UNKNOWN" if partial else "OK"
    return {"resource": name, "budget": budget, "used": None if used is None else round(used, 3),
            "partial": partial, "state": state, **(reading_notes(row).get(name, {}) if row is not None else {})}


def cells_of(budget: Budget, row: Mapping[str, object] | None, resources: Sequence[str],
             credit_gib: float | None, unread: Collection[str] = ()) -> list[dict[str, object]]:
    return [judge(name, budget.limits[name], row, credit_gib, unread) for name in resources if name in budget.limits]


def verdict(check: Check) -> str:
    states = {str(cell["state"]) for cell in check.cells}
    if "OVER" in states:
        return "OVER"
    return "UNKNOWN" if check.problems or "UNKNOWN" in states else "OK"


def cell_text(cell: Mapping[str, object]) -> str:
    used = "unmeasured" if cell["used"] is None else f"{'>=' if cell['partial'] else ''}{cell['used']:g}"
    against = f"against a budget of {cell['budget']:g} ({cell['state']})"
    return f"{LABELS[str(cell['resource'])]} {used} {against}{note_text(cell)}"


@dataclass(frozen=True)
class Sources:
    """Where a check reads its inputs; each callable raises an ``OSError`` or a history error when it cannot."""

    budgets: Budgets
    layout: Layout
    newest: Callable[[datetime.datetime], Newest]
    #: (events in log order, unreadable lines), as ``worktree_events_net.read_events`` answers.
    events: Callable[[], tuple[list[dict[str, object]], int]]
    measure_now: Callable[[], history.Line] | None


def _measure_line(check: Check, sources: Sources, max_age_hours: float,
                  now: datetime.datetime) -> history.Line | None:
    """The newest usable history line, or one measured now when it is stale and measuring is allowed."""
    newest = _newest(check, sources.newest(now), now)
    when = history.parse_time(newest.get("taken_at")) if newest is not None else None
    age = (now - when).total_seconds() / 3600 if when is not None else None
    if age is not None and 0 <= age <= max_age_hours:
        check.measure = {"taken_at": newest.get("taken_at") if newest else None, "age_hours": round(age, 2),
                         "source": "history"}
        return newest
    stale = "no measure in the history" if age is None else f"the newest measure is {age:.1f} h old"
    if age is not None and age < 0:  # a future stamp would sort last and decide every check until it came due
        stale = f"the newest measure is dated in the future ({newest.get('taken_at') if newest else None}, check " \
                f"time {now.isoformat(timespec='seconds')})"
    if sources.measure_now is None:
        check.problems.append(f"{stale} (bound {max_age_hours:g} h) and --no-measure was given; record one with "
                              "`actor_budgets.py history record`")
        return None
    line = sources.measure_now()
    check.measure = {"taken_at": line.get("taken_at"), "age_hours": 0.0, "source": f"measured now ({stale})"}
    return line


def _newest(check: Check, found: Newest, now: datetime.datetime) -> history.Line | None:
    """The line ``newest_due`` chose; the lines it could not read are noted, each future one named, on stderr too."""
    if found.unreadable:
        check.notes.append(f"the measure history holds at least {found.unreadable} unreadable line(s), skipped")
    for taken_at in found.future:
        warning = (f"skipped a measure dated in the future ({taken_at}, check time "
                   f"{now.isoformat(timespec='seconds')})")
        check.notes.append(warning)
        print(f"actor_budgets check: {warning}", file=sys.stderr)
    return found.line


def _unplaced(events: Sequence[Mapping[str, object]], layout: Layout, actor: tuple[str, str]) -> str:
    """Why the first event whose time cannot be read makes the credit unknown, else "". Such an event cannot be
    placed before or after the measure: skipping it could hide a release that brings the disk under (hstack#5640)."""
    for event in events:  # the actor is resolved only for an undated event: a dated one is freed_since's
        if history.parse_time(event.get("ts")) is None and of_actor(event, layout, actor):
            return (f"the worktree event log {events_log()} holds {event.get('event')!r} of {event.get('path')!r} "
                    f"with timestamp {event.get('ts')!r}; expected an ISO 8601 time with a zone, so the disk freed "
                    "since the measure is unknown; repair the log")
    return ""


def _credit(check: Check, sources: Sources, line: history.Line) -> tuple[float | None, str]:
    """(GiB freed since the measure, ""), or (None, why) when the event log cannot be read whole (hstack#5630)."""
    since = history.parse_time(line.get("taken_at"))
    if since is None:
        return 0.0, ""
    try:
        events, unreadable = sources.events()
    except CHECK_ERRORS as exc:
        return None, f"the worktree event log {events_log()} could not be read ({type(exc).__name__}: {exc})"
    if unreadable:
        return None, (f"the worktree event log {events_log()} holds {unreadable} unreadable line(s): the disk freed "
                      "since the measure is unknown; repair the log")
    if misplaced := _unplaced(events, sources.layout, (check.repo, check.runtime)):
        return None, misplaced
    freed, count = freed_since(events, sources.layout, (check.repo, check.runtime), since)
    if count:
        check.notes.append(f"{freed / GIB:.2f} GiB freed since the measure by {count} release(s) and reap(s) of "
                           "this actor (worktree event log), credited against its held disk")
    return freed / GIB, ""


def evaluate(check: Check, sources: Sources, resources: Sequence[str], max_age_hours: float,
             now: datetime.datetime) -> Check:
    """Fill ``check`` with its cells, or with the problems that leave it UNKNOWN."""
    budget = sources.budgets.of(check.repo, check.runtime)
    asked = [name for name in resources if name in budget.limits]
    if not asked:
        check.standing = f"without a budget for {', '.join(LABELS[name] for name in resources)}, so nothing was checked"
        check.notes.append(f"no budget for {', '.join(resources)} of this actor ({budget.source}): nothing to check")
        return check
    line = _measure_line(check, sources, max_age_hours, now)
    if line is None:
        return check
    credit, why = _credit(check, sources, line) if "disk_gib" in asked else (0.0, "")
    row = actor_row(line, sources.layout, check.repo, check.runtime)
    unseen = unseen_causes(line, sources.layout, check.repo, asked) if row is None else {}
    unread = {**unseen, **history.unread_causes(line, check.runtime, row)}
    if row is None and not unseen:  # an unread resource is UNKNOWN, never 0: the note claims 0 only for what was read
        check.notes.append("the newest measure has no row for this actor: each reading the measure took is 0")
    for cause in dict.fromkeys(unread[name] for name in asked if name in unread):  # why a cell is UNKNOWN (#5737)
        check.notes.append(cause)
        print(f"actor_budgets check: {actor_name(check.repo, check.runtime)}: {cause}", file=sys.stderr)
    check.cells = cells_of(budget, row, asked, credit, unread)
    if why:  # a problem only where it left the held disk unknown; else a note, the other cells stand either way
        disk = [cell for cell in check.cells if cell["resource"] == "disk_gib" and cell["state"] == "UNKNOWN"]
        (check.problems if disk else check.notes).append(why)
        if not disk or verdict(check) != "UNKNOWN":  # else finish prints it with the problems: once either way
            print(f"actor_budgets check: {actor_name(check.repo, check.runtime)}: {why}", file=sys.stderr)
    check.notes.append(f"budget: {budget.source}; decided: {budget.decided or 'none'}")
    return check


def actor_name(repo: str, runtime: str) -> str:
    return f"{repo} (no agent)" if runtime == "none" else f"{repo} x {runtime}"


def document(check: Check, override: str = "", logged: str = "") -> dict[str, object]:
    found = verdict(check)
    return {"verdict": found, "actor": actor_name(check.repo, check.runtime), "repo": check.repo,
            "runtime": check.runtime, "config": check.config, "measure": check.measure, "resources": check.cells,
            "over": [cell["resource"] for cell in check.cells if cell["state"] == "OVER"],
            "problems": check.problems, "notes": check.notes, "standing": check.standing if found == "OK" else None,
            "override": override or None, "override_log": logged or None}


def render(found: Mapping[str, object]) -> str:
    """The text answer: the verdict line, then one line per budgeted resource and per note."""
    cells, measure, notes, why = (found[key] for key in ("resources", "measure", "notes", "problems"))
    assert isinstance(cells, list) and isinstance(measure, dict) and isinstance(notes, list) and isinstance(why, list)
    taken = f" (measure of {measure.get('taken_at')}, {measure.get('source')})" if measure else ""
    head = {"OVER": "over its budget: " + "; ".join(cell_text(cell) for cell in cells if cell["state"] == "OVER"),
            "OK": str(found["standing"]),
            "UNKNOWN": "of unknown standing: " + "; ".join(map(str, why or ["a budgeted reading is missing, "
                                                                                 "or a lower bound under its budget"]))}
    lines = [f"{found['verdict']}: {found['actor']} is {head[str(found['verdict'])]}{taken}"]
    if found["override"]:
        lines.append(f"- overridden ({found['override']}); logged to {found['override_log']}")
    lines += [f"- {cell_text(cell)}" for cell in cells] + [f"- {note}" for note in notes]
    return "\n".join(lines + [f"- config: {found['config']}"])


def override_log(env: Mapping[str, str], home: Path) -> Path:
    text = env.get(OVERRIDE_LOG_ENV) or DEFAULT_OVERRIDE_LOG
    return home / text[2:] if text.startswith("~/") else Path(text)


def log_override(log: Path, found: Mapping[str, object], reason: str, now: datetime.datetime) -> None:
    """Append one JSON line naming the actor, the OVER cells and the reason; an ``OSError`` propagates."""
    cells = found["resources"]
    assert isinstance(cells, list)
    entry = {"time": now.isoformat(timespec="seconds"), "actor": found["actor"], "reason": reason,
             "over": [cell for cell in cells if cell["state"] == "OVER"], "measure": found["measure"],
             "pid": os.getpid()}
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


Loader = Callable[[Path], tuple[Layout, Budgets]]


def history_log(args: argparse.Namespace, budgets: Budgets) -> Path:
    """The history the check reads: ``--log``, else ``$HSTACK_ACTOR_HISTORY_LOG``, else the configured path, the
    same file ``history record`` writes (hstack#5666: the callers no longer guess it)."""
    return Path(args.log) if args.log else history.history_path(budgets.history.path)


def _sources(args: argparse.Namespace, layout: Layout, budgets: Budgets, config: Path,
             measure: Callable[[Path, Path, float], history.Line]) -> Sources:
    log = history_log(args, budgets)
    return Sources(budgets, layout, lambda now: newest_due(log, now), lambda: read_events(events_log()),
                   None if args.no_measure else lambda: measure(config, log, budgets.history.horizon_days))


def check_of(args: argparse.Namespace, load: Loader, measure: Callable[[Path, Path, float], history.Line],
             fallback: Path, now: datetime.datetime) -> Check:
    """Run one check; whatever stops it (the config, the history, the measure) leaves it UNKNOWN, named."""
    config, source = config_path(args.config, os.environ, fallback)
    found = Check(args.repo or OTHER_REPO, args.runtime, f"{config} ({source})")
    try:
        layout, budgets = load(config)
        log = history_log(args, budgets)
        if args.if_history and history.absent(log):  # any other lookup error, a dangling link too, is UNKNOWN
            found.standing = "not checked: this host has no measure history"
            found.notes.append(f"no measure history at {log}: this host measures nothing, so nothing is checked")
            return found
        found.repo, how = resolve_repo(layout, args.repo, args.cwd)
        found.notes.append(f"repo: {how}")
        runtime = resolve_runtime(args.runtime, args.cwd)
        if runtime is None:
            found.problems.append(f"--runtime auto: {args.cwd or 'no --cwd'} is in no Claude, Codex or Grok pool")
            return found
        found.runtime = runtime
        evaluate(found, _sources(args, layout, budgets, config, measure), args.resource or RESOURCES,
                 args.max_age_hours, now)
    except CHECK_ERRORS as exc:
        found.problems.append(f"the check could not run: {type(exc).__name__}: {exc}")
    return found


def finish(found: Check, args: argparse.Namespace, now: datetime.datetime) -> int:
    """Print the answer and return the exit status; an OVER with ``--override`` is logged, then passes. The answer
    names an override only once it is logged: one given on an OK or UNKNOWN check overrode nothing."""
    answer, logged = document(found), ""
    status = EXIT_OVER if answer["verdict"] == "OVER" else EXIT_OK
    if status == EXIT_OVER and args.override:
        log = override_log(os.environ, Path.home())
        try:
            log_override(log, answer, args.override, now)
            logged, status = str(log), EXIT_OK
        except OSError as exc:
            problem = f"the override could not be logged to {log}: {exc}; it does not pass"
            found.problems.append(problem)
            print(f"actor_budgets check: {answer['actor']}: {problem}", file=sys.stderr)
        answer = document(found, args.override if logged else "", logged)
    print(json.dumps(answer, indent=2, sort_keys=True) if args.json else render(answer))
    if answer["verdict"] == "UNKNOWN":
        print(f"actor_budgets check: WARNING: {answer['actor']} UNKNOWN, nothing refused: "
              f"{'; '.join(found.problems) or 'a budgeted reading is missing or a lower bound'}", file=sys.stderr)
    return status
