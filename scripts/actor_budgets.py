#!/usr/bin/env python3
"""Each actor's budget, the rolling history of the measure, and used against budget (actor-budgets-2026-12, row 3).

    actor_budgets.py budgets [--json] [--config PATH]
    actor_budgets.py history record [--from PATH|-] [--measure-option=OPT]... [--horizon-days N] [--log PATH]
    actor_budgets.py history show [--window 7d] [--json] [--log PATH]
    actor_budgets.py report [--window 24h] [--json] [--all] [--log PATH]
    actor_budgets.py check [--repo NAME] [--cwd PATH] [--runtime R] [--resource NAME]... [--no-measure]
                           [--max-age-hours H] [--override REASON] [--json]

* ``budgets`` prints the budget of every actor the config names, with its basis and the ruling that decided it.
  The numbers live in ``actor_budgets:`` of ``.hstack.yaml`` (actor_budgets_config.py), never in code.
* ``history record`` takes one ``actor_resources.py measure --json`` (run here, or read with ``--from``; each
  ``--measure-option=--ai-seconds=120`` is passed to the measure; the deadlines it leaves unset are the
  recorder's, sized for a throttled background run: RECORDER_DEADLINES) and appends it as one line of the
  per-host history, pruning the lines older than the horizon (actor_budgets_history.py).
* ``history show`` lists the measures of a window; ``report`` prints, per actor and resource, the budget against
  the latest, peak and p90 readings of the window with an OVER flag (actor_budgets_report.py).

``report`` and ``history show`` exit 1, saying so on stderr, when the window holds no measure; all three of them
and ``history record`` exit 1 on an unreadable history line, naming the file and count (the JSON on stdout stays JSON).

``check`` answers OK, OVER or UNKNOWN for one actor, exit 75 on OVER (actor_budgets_check.py, row 4): the claim, the
launch gate and a job's start read it to shed or refuse NEW work, signalling no process. ``storage-check`` (row 9,
actor_budgets_storage.py) gates a storage write likewise.

WHAT WRITES HOST STATE (the actor-budget scripts are not all read-only; QTP#23379). Read-only: ``budgets``,
``history show``, ``report``, ``check --no-measure`` without ``--override``, and ``actor_resources.py measure``.
Writes: ``history record`` appends one line to the per-host history and prunes lines past the horizon; ``check``
without ``--no-measure`` does the same when the newest measure is stale; ``check --override`` appends to the
override log; ``storage-check`` rewrites its target's reading file when stale. Every worktree claim, release and GC
reap also appends one line to the worktree event log (``worktree_events.py``), with no budget command run.
"""
from __future__ import annotations

import argparse
import datetime
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import actor_budgets_check as check
import actor_budgets_history as history
import actor_budgets_report as report
import actor_budgets_storage as storage
from actor_budgets_config import RESOURCES, Budget, Budgets, load_budgets
from actor_resources import CONFIG_NAME, default_config
from actor_resources_config import ConfigError, Layout, load_layout, normal

MEASURE = Path(__file__).absolute().with_name("actor_resources.py")
MEASURE_TOTAL_SECONDS = 1620.0  # the measure's own ``--total-seconds``: every phase shares it
#: How long after that total the child still answers (stops a tool, abandons a stuck reader, prints). A whole
#: measure was discarded past the outer bound by the SUM of phases (hstack#5762) and, on 2026-12-09, by a stuck
#: tree reader, the bound then being a second literal tied to nothing.
MEASURE_ANSWER_MARGIN_SECONDS = 180.0
#: Stops the child whatever it does: DERIVED from the total plus the margin, below the hourly interval (pinned
#: by tests/test_actor_resources_disk_stuck_reader.py).
MEASURE_TIMEOUT_SECONDS = MEASURE_TOTAL_SECONDS + MEASURE_ANSWER_MARGIN_SECONDS
#: The deadlines ``history record`` gives the measure it runs, each unless ``--measure-option`` sets it. The hourly
#: recorder runs as a launchd Background job (throttled CPU and I/O, Nice 10), where the interactive defaults (a
#: 120 s transcript scan, 20 s of tree measuring, 20 s per tree) left 0 of 54 AI cells measured, while the same
#: measure run by hand took 46 s and measured nearly every cell (hstack#5645). From 2026-12-02 ~05:00 Paris, at a
#: load of ~240 on 16 cores, every hourly run also failed on ``ps -axww`` timing out at its fixed 30 s, so the
#: process listings get a background ``--ps-seconds`` too. Those phases add up to about
#: max(ai, LISTINGS x ps + max(sample, jobs) + disk) seconds, where ``jobs`` (the launchd job discovery between the
#: two snapshots) has only a bound per ``plutil`` call; so ``--total-seconds`` bounds their SUM, each phase getting
#: what is left of it. The measure takes the smaller of two ``--total-seconds``, so no caller can lengthen it.
RECORDER_DEADLINES = (("--ai-seconds", "600"), ("--disk-seconds", "480"), ("--tree-seconds", "120"),
                      ("--ps-seconds", "180"), ("--total-seconds", f"{MEASURE_TOTAL_SECONDS:g}"))
#: The process listings one measure runs in sequence, each bounded by ``--ps-seconds`` (actor_resources.sample).
LISTINGS = 4
ERRORS = (ConfigError, history.HistoryError, report.ReportError, OSError)


def load(config: Path) -> tuple[Layout, Budgets]:
    """The host's layout and budgets, with each other repo's own ``.hstack.yaml`` where its checkout has one.

    A budget key may be the layout's repo name or any alias of it, and is stored under the layout's name: where a
    ``<PREFIX>_REPO`` variable is unset (a LaunchAgent) the layout names a repo by its GitHub name, while the config
    may key it by its slug, and the measured rows carry the layout's name (hstack#5630)."""
    layout = load_layout(config)
    own = {repo.name: repo.checkout / CONFIG_NAME for repo in layout.repos[1:]
           if repo.checkout is not None and (repo.checkout / CONFIG_NAME).is_file()}
    names = repo_names(layout)
    return layout, load_budgets(config, sorted(names), own, lambda name: canonical_repo(names, name, config))


def repo_names(layout: Layout) -> dict[str, set[str]]:
    """Every name and alias of the layout's repos, each with the layout names it stands for."""
    names: dict[str, set[str]] = {}
    for repo in layout.repos:
        for alias in {repo.name, normal(repo.name), *repo.aliases}:
            names.setdefault(alias, set()).add(repo.name)
    return names


def canonical_repo(names: dict[str, set[str]], name: str, config: Path) -> str:
    """The layout's name for a budget key; an alias two repos share is refused, naming both."""
    found = names.get(name) or names.get(normal(name)) or {name}
    if len(found) > 1:
        raise ConfigError(f"{config}: the `actor_budgets.actors` key {name!r} is an alias of {len(found)} repos "
                          f"({', '.join(sorted(found))}); key it by one repo's own name")
    return next(iter(found))


def _zone(layout: Layout) -> datetime.tzinfo:
    try:
        return ZoneInfo(layout.timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"`kpi.timezone` {layout.timezone!r} is not a known time zone") from exc


def _log(args: argparse.Namespace, budgets: Budgets) -> Path:
    return Path(args.log) if args.log else history.history_path(budgets.history.path)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def budget_rows(budgets: Budgets) -> list[dict[str, object]]:
    """Every configured entry, then the default, as JSON rows."""
    named: list[tuple[str, Budget]] = [(f"{repo} x {runtime}" if runtime != "none" else f"{repo} (no agent)", budget)
                                       for (repo, runtime), budget in sorted(budgets.actors.items())]
    return [{"actor": name, "limits": dict(budget.limits), "basis": budget.basis, "decided": budget.decided,
             "note": budget.note, "source": budget.source}
            for name, budget in [*named, ("(any other actor)", budgets.default)]]


def render_budgets(rows: list[dict[str, object]], budgets: Budgets) -> str:
    rulings: list[tuple[object, object]] = []
    lines = ["| actor | " + " | ".join(report.LABELS[name] for name in RESOURCES) + " | ruling |",
             "|" + "---|" * (len(RESOURCES) + 2)]
    for row in rows:
        limits = row["limits"]
        assert isinstance(limits, dict)
        ruling = (row["basis"], row["decided"])
        if ruling not in rulings:
            rulings.append(ruling)
        cells = [f"{limits[name]:g}" if name in limits else "no budget" for name in RESOURCES]
        lines.append(f"| {row['actor']} | " + " | ".join(cells) + f" | [{rulings.index(ruling) + 1}] |")
    lines += ["", f"CPU budgets are {budgets.cpu_budgets}; history {budgets.history.path}, kept "
                  f"{budgets.history.horizon_days:g} days"]
    lines += [f"[{index}] basis: {basis}; decided: {decided or 'none'}"
              for index, (basis, decided) in enumerate(rulings, 1)]
    return "\n".join(lines + [f"- {row['actor']}: {row['note']}" for row in rows if row["note"]]
                     + [f"- {note}" for note in budgets.notes])


def cmd_budgets(args: argparse.Namespace) -> int:
    _layout, budgets = load(Path(args.config))
    rows = budget_rows(budgets)
    if args.json:
        print(json.dumps({"cpu_budgets": budgets.cpu_budgets, "history": vars(budgets.history), "budgets": rows,
                          "notes": list(budgets.notes)}, indent=2, sort_keys=True))
    else:
        print(render_budgets(rows, budgets))
    return 0


def _parse(text: str, origin: str) -> object:
    try:
        parsed: object = json.loads(text)
    except ValueError as exc:
        raise history.HistoryError(f"{origin}: is not JSON: {exc}") from exc
    return parsed


def read_measure(args: argparse.Namespace) -> object:
    """The measure document: ``--from`` a file or stdin, else one run of ``actor_resources.py measure --json``."""
    if args.source == "-":
        return _parse(sys.stdin.read(), "stdin")
    if args.source:
        return _parse(Path(args.source).read_text(encoding="utf-8"), args.source)
    command = [sys.executable, str(MEASURE), "measure", "--json", "--config", args.config, *args.measure_option]
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=MEASURE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise history.HistoryError(f"`{' '.join(command)}` did not end within {MEASURE_TIMEOUT_SECONDS:g} s") from exc
    if done.returncode != 0:
        raise history.HistoryError(f"`{' '.join(command)}` exited {done.returncode}: {done.stderr.strip()}")
    sys.stderr.write(done.stderr)  # relayed to the recorder log: a successful measure still says what it fell back on
    return _parse(done.stdout, "the measure's output")


def recorder_options(given: Sequence[str]) -> list[str]:
    """The measure options of a recording: the recorder deadlines FIRST, then the given ones. The measure's
    argparse keeps the last value of an option, so a caller's deadline wins in any spelling it accepts
    (``--tree-seconds=5``, ``--tree-seconds 5``, the abbreviation ``--tree-sec=5``), with no matching here;
    ``--total-seconds`` alone keeps the SMALLER value, so a caller may shorten it, never lengthen it (#5762)."""
    return [*(f"{name}={value}" for name, value in RECORDER_DEADLINES), *given]


#: The note prefix of a measure whose worktree event log is missing (``actor_resources_disk.net_rates``).
MISSING_NET_NOTE = "UNMEASURED net disk:"


def missing_net_notes(document: object) -> list[str]:
    """The measure's notes that say its net disk is unmeasured because the worktree event log is missing."""
    notes = document.get("notes") if isinstance(document, dict) else None
    if not isinstance(notes, list):
        return []
    return [note for note in notes if isinstance(note, str) and note.startswith(MISSING_NET_NOTE)]


def degraded_notes(document: object) -> list[str]:
    """What a recorded measure could not read: each resource no actor has a reading of, and each launchd plist
    skipped past its deadline. A recording does not show the measure's own stderr, so it is said again here."""
    if not isinstance(document, dict):
        return []
    unread = document.get("plists_unread")
    causes = sorted(set(history.unmeasured_causes(document).values()))
    skipped = unread if isinstance(unread, list) else []
    cuts = document.get("cut_by_total")  # each phase the measure's total deadline cut short (hstack#5762)
    return (causes + [f"launchd job skipped, its plist unread: {cause}" for cause in skipped if cause]
            + [str(cut) for cut in (cuts if isinstance(cuts, list) else []) if cut])


def history_status(log: Path, unreadable: int, available: bool) -> int:
    """The exit status of a command that read ``log``: 1 when a line was unreadable (named on stderr) or when
    nothing usable was found, else 0."""
    if unreadable:
        print(f"actor_budgets: {log} holds {unreadable} unreadable history line(s); they are kept, never pruned, "
              "until someone repairs or removes them", file=sys.stderr)
        return 1
    return 0 if available else 1


def cmd_record(args: argparse.Namespace) -> int:
    budgets = load_budgets(Path(args.config))  # the host's own block: recording never waits on another repo's
    log = _log(args, budgets)
    args.measure_option = recorder_options(args.measure_option)
    document = read_measure(args)
    line = history.compact(document)
    days = args.horizon_days if args.horizon_days is not None else budgets.history.horizon_days
    done = history.append(log, line, days, _now())
    rows = line["actors"]
    assert isinstance(rows, list)
    verb = "already recorded, not appended again:" if done.duplicate else "recorded"
    print(f"{verb} the measure of {line['taken_at']} on {line['host']}: {len(rows)} actors -> {log} "
          f"({done.kept} line(s) kept, {done.pruned} pruned past {days:g} days, {done.unreadable} unreadable)")
    # recorded with null cells, and still said: exit 1 (hstack#5655), so a degraded hour is never silent
    missing = missing_net_notes(document) + degraded_notes(document)
    for note in missing:
        print(f"actor_budgets: {note}", file=sys.stderr)
    return history_status(log, done.unreadable, True) or int(bool(missing))


def _window(args: argparse.Namespace, log: Path) -> tuple[list[history.Line], int]:
    since = _now() - datetime.timedelta(hours=report.window_hours(args.window))
    lines, unreadable = history.read(log, since)
    if not lines:
        print(f"actor_budgets: no measure in the last {args.window} of {log} ({unreadable} unreadable line(s)); "
              "record one with `actor_budgets.py history record`", file=sys.stderr)
    return lines, unreadable


def _measure_line(line: history.Line, zone: datetime.tzinfo) -> dict[str, object]:
    rows = [row for row in line["actors"] if isinstance(row, dict)] if isinstance(line["actors"], list) else []
    when = history.parse_time(line.get("taken_at"))
    return {"taken_at": line.get("taken_at"), "host": line.get("host"), "actors": len(rows),
            "local": when.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z") if when is not None else "-",
            "ai_measured": sum(1 for row in rows if row.get("ai_percent_per_hour") is not None),
            "partial": sum(1 for row in rows if row.get("partial"))}


def cmd_show(args: argparse.Namespace) -> int:
    layout, budgets = load(Path(args.config))
    log = _log(args, budgets)
    lines, unreadable = _window(args, log)
    found = [_measure_line(line, _zone(layout)) for line in lines]
    if args.json:
        print(json.dumps({"log": str(log), "window": args.window, "unreadable": unreadable, "measures": found},
                         indent=2, sort_keys=True))
    else:
        print(f"measure history {log}, window {args.window}: {len(found)} measure(s), {unreadable} unreadable "
              f"line(s), kept {budgets.history.horizon_days:g} days")
        print("\n".join(["| taken at | host | actors | AI cells measured | partial rows |", "|---|---|---|---|---|"]
                        + [f"| {row['local']} | {row['host']} | {row['actors']} | {row['ai_measured']} | "
                           f"{row['partial']} |" for row in found]))
    return history_status(log, unreadable, bool(lines))


def cmd_report(args: argparse.Namespace) -> int:
    layout, budgets = load(Path(args.config))
    log = _log(args, budgets)
    lines, unreadable = _window(args, log)
    try:
        document = report.build(lines, budgets, args.window, _now(), layout.floor)
    except report.ReportError:
        history_status(log, unreadable, bool(lines))  # name the unreadable lines too; main() prints the refusal
        raise
    document.update(log=str(log), unreadable=unreadable)
    if args.json:
        print(json.dumps(document, indent=2, sort_keys=True))
    else:
        print(report.render(document, _zone(layout), args.all))
        print(f"- history {log}: {unreadable} unreadable line(s)")
    return history_status(log, unreadable, bool(lines))


def measure_now(config: Path, log: Path, horizon_days: float) -> history.Line:
    """One measure taken now, appended to the history (``check`` on a stale history without ``--no-measure``)."""
    line = history.compact(read_measure(argparse.Namespace(source="", config=str(config), measure_option=[])))
    history.append(log, line, horizon_days, _now())
    return line


def cmd_check(args: argparse.Namespace) -> int:
    now = _now()
    return check.finish(check.check_of(args, load, measure_now, default_config(), now), args, now)


def _check_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    found = sub.add_parser("check", help="OK, OVER (exit 75) or UNKNOWN for one actor now")
    found.add_argument("--repo", default="", help="the repo's layout name or alias (default: from --cwd)")
    found.add_argument("--cwd", default="", help="a path of the actor: its repo root and worktree pool")
    found.add_argument("--runtime", choices=check.RUNTIME_CHOICES, default="auto")
    found.add_argument("--resource", action="append", choices=RESOURCES, help="repeatable; default: all five")
    found.add_argument("--max-age-hours", type=_days, default=check.DEFAULT_MAX_AGE_HOURS)
    found.add_argument("--no-measure", action="store_true", help="a stale history is UNKNOWN, never measured")
    found.add_argument("--if-history", action="store_true", help="OK, checking nothing, when the history is absent")
    found.add_argument("--override", default="", help="an OVER passes (exit 0), logged with this reason")
    found.add_argument("--json", action="store_true")
    found.add_argument("--config", default="", help=f"default: ${check.CONFIG_ENV}, else $HSTACK_REPO's, else ours")
    found.add_argument("--log", default="", help=f"the history file (default: ${history.LOG_ENV}, else config)")
    found.set_defaults(func=cmd_check)


def _days(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"{text!r} must be above 0")
    return value


def _common(parser: argparse.ArgumentParser, with_log: bool = True) -> None:
    parser.add_argument("--config", default=str(default_config()), help="the .hstack.yaml holding actor_budgets:")
    if with_log:
        parser.add_argument("--log", default="", help=f"the history file (default: ${history.LOG_ENV}, else "
                                                      "actor_budgets.history.path)")


def _history_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    actions = sub.add_parser("history", help="the rolling history of the measure").add_subparsers(
        dest="action", required=True)
    record = actions.add_parser("record", help="append one measure and prune past the horizon")
    record.add_argument("--from", dest="source", default="", help="a `measure --json` file, or - for stdin")
    record.add_argument("--measure-option", action="append", default=[], metavar="OPT",
                        help="passed to the measure when it is run here, e.g. --measure-option=--ai-seconds=120")
    record.add_argument("--horizon-days", type=_days, default=None, help="default: actor_budgets.history")
    _common(record)
    record.set_defaults(func=cmd_record)
    show = actions.add_parser("show", help="the measures of a window")
    show.add_argument("--window", default="7d", help="e.g. 90m, 24h, 7d")
    show.add_argument("--json", action="store_true")
    _common(show)
    show.set_defaults(func=cmd_show)


def build_parser() -> argparse.ArgumentParser:
    doc = __doc__ or ""
    parser = argparse.ArgumentParser(description=doc.split("\n", 1)[0], epilog=doc.rpartition("\n\n")[2].strip(),
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    budgets = sub.add_parser("budgets", help="the budget of every actor, with its basis and ruling")
    budgets.add_argument("--json", action="store_true")
    _common(budgets, with_log=False)
    budgets.set_defaults(func=cmd_budgets)
    _history_parser(sub)
    used = sub.add_parser("report", help="used against budget per actor and resource over a window")
    used.add_argument("--window", default="24h", help="e.g. 90m, 24h, 7d")
    used.add_argument("--json", action="store_true")
    used.add_argument("--all", action="store_true", help="also list the job, other and measure rows")
    _common(used)
    used.set_defaults(func=cmd_report)
    _check_parser(sub)
    storage.add_storage_check(sub, "storage-check")  # resolved when run, as the storage `check` is
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result: int = args.func(args)
    except ERRORS as exc:
        print(f"actor_budgets: {exc}", file=sys.stderr)
        return 1
    return result


if __name__ == "__main__":
    sys.exit(main())
