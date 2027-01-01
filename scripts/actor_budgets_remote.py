#!/usr/bin/env python3
"""Actor budgets of the remote CI hosts (programme actor-budgets-2026-12, row 8): record and report.

    python3 scripts/actor_budgets_remote.py record [--host NAME]... [--config PATH] [--json]
    python3 scripts/actor_budgets_remote.py report --host NAME [--window 24h] [--config PATH] [--json]

``record`` reads each host of ``actor_budgets.remote`` once and appends the measure: a CI box of
``linux_runners.pool.guest_boxes`` read-only over ssh (``actor_budgets_remote_probe``), a research box
(``actor_budgets.remote.research``, row 8b) from the research brain's facts file, no ssh
(``actor_budgets_remote_facts``). It appends the measure to THAT host's own history,
``<actor_budgets.remote.history_dir>/<host>.jsonl``, in the line format of the Mac's history: one history per host,
so ``actor_budgets_report.build`` grades a remote host exactly as it grades the Mac. Each attempt, answered or not,
is written to ``<host>.last.json`` (``attempted_at``, ``ok``, ``error``): a host that did not answer is an error
naming it, and the board reads it UNKNOWN, never a pass on its older measure. Exit 1 when any host failed.

``report`` prints one host's used against its budgets over the window, with the host named in its header.

Reads: the config, the hosts over ssh (read-only), the per-host histories. Writes: the per-host history and its
``.last.json``, nothing on the hosts.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import actor_budgets_history as history
import actor_budgets_remote_facts as facts
import actor_budgets_remote_probe as probe
import actor_budgets_report as report
from actor_budgets import canonical_repo, load, repo_names
from actor_budgets_config import GENERIC_DEFAULT, Budgets, HistoryConfig
from actor_budgets_remote_config import RemoteConfig, RemoteHost, load_remote
from actor_resources_config import ConfigError, Layout, repo_named

CONFIG_NAME = ".hstack.yaml"
FRESH_HOURS = 24
ERRORS = (ConfigError, history.HistoryError, report.ReportError, probe.ProbeError, OSError)


def default_config() -> str:
    """``$HSTACK_ACTOR_BUDGETS_CONFIG``, else the host's hstack checkout's, else the one above this script AS INVOKED.

    ``scripts/actor_budgets_remote.py`` is a symlink into ``templates/scripts/``: ``.absolute()`` keeps the invoked
    path, where ``.resolve()`` would land in ``templates/``, which holds no ``.hstack.yaml`` (hstack#6289)."""
    given = os.environ.get("HSTACK_ACTOR_BUDGETS_CONFIG") or ""
    shared = os.environ.get("HSTACK_REPO") or ""
    if given:
        return given
    if shared and (Path(shared) / CONFIG_NAME).is_file():
        return str(Path(shared) / CONFIG_NAME)
    return str(_invoked_script().parents[1] / CONFIG_NAME)


def _invoked_script() -> Path:
    """This module's path, or the invoked script's folder copy of it when a symlinked sibling CLI imported us.

    The rebase and storage CLIs import this module through ``sys.path[0]`` (resolved into ``templates/scripts/``),
    so ``__file__`` loses the invoking repository's ``scripts/`` folder. ``sys.argv[0]`` keeps it, and the sibling
    link there counts only when it resolves to this very file (hstack#6516, section of #6513)."""
    here = Path(__file__).absolute()
    if not sys.argv or not sys.argv[0]:
        return here
    sibling = Path(sys.argv[0]).absolute().with_name(here.name)
    if sibling.is_file() and sibling.resolve() == here.resolve():
        return sibling
    return here


def load_optional(config: Path) -> tuple[Layout, RemoteConfig] | None:
    """The layout and the remote block, None when ``config`` declares no ``actor_budgets.remote`` (the board's NA)."""
    layout, _budgets = load(config)
    names = repo_names(layout)
    remote = load_remote(config, lambda name: canonical_repo(names, name, config))
    return None if remote is None else (layout, remote)


def load_all(config: Path) -> tuple[Layout, RemoteConfig]:
    """The layout and the remote block; a config with no ``actor_budgets.remote`` is refused naming it."""
    loaded = load_optional(config)
    if loaded is None:
        raise ConfigError(f"{config}: declares no `actor_budgets.remote` block, so no remote host is measured")
    return loaded


def host_budgets(remote: RemoteConfig, host: RemoteHost) -> Budgets:
    """The budgets of one host in the shape ``actor_budgets_report.build`` grades: its entries, no default."""
    return Budgets(host.budgets, GENERIC_DEFAULT, "caps", HistoryConfig(str(remote.history(host.name)),
                                                                          remote.horizon_days), ())


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def write_last(path: Path, outcome: dict[str, object]) -> None:
    """The newest attempt's outcome, written beside the history and renamed over the old one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(outcome, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def _measure(layout: Layout, remote: RemoteConfig, host: RemoteHost, attempted: datetime.datetime,
             runner: probe.Runner) -> tuple[dict[str, object], list[str]]:
    """(the measure document of ``host``, the causes of a disk reading that was not complete): its research facts
    file (row 8b), else one read-only ssh reading."""
    if host.facts:
        age = datetime.timedelta(hours=host.facts_max_age_hours)
        document = facts.document(host.name, Path(host.facts), host.facts_repo, attempted, age)
        return document, []
    text = probe.read_host(host.name, host.target, remote.ssh_seconds, runner)
    return probe.document(host.name, text, attempted, lambda name: repo_named(layout, name)), probe.incomplete(text)


def record_host(layout: Layout, remote: RemoteConfig, host: RemoteHost,
                runner: probe.Runner = probe.ssh_runner,
                clock: Callable[[], datetime.datetime] = _now) -> dict[str, object]:
    """Read one host and append its measure; the outcome names the host, and the error when it did not answer.

    A research box's facts file the brain has not rewritten since the last record is not appended twice.
    ``clock`` is the time of the attempt (a test passes a fixed one)."""
    attempted = clock()
    outcome: dict[str, object] = {"host": host.name, "target": host.target,
                                  "attempted_at": attempted.isoformat(timespec="seconds")}
    try:
        document, incomplete = _measure(layout, remote, host, attempted, runner)
        line = history.compact(document)
        rows = line["actors"]
        outcome.update({"ok": True, "taken_at": line["taken_at"], "actors": len(rows) if isinstance(rows, list) else 0})
        appended = history.append(remote.history(host.name), line, remote.horizon_days, attempted)
        outcome["pruned"] = appended.pruned
        if "disk_notes" in document:
            outcome["notes"] = document["disk_notes"]
        if host.facts and appended.duplicate:
            outcome["unchanged"] = True
        problems = [f"partial reading stored: {'; '.join(incomplete)}"] if incomplete else []
        if appended.unreadable:  # the sample is stored; the cut line stays and the board reads UNKNOWN
            problems.append(f"{remote.history(host.name)} retained {appended.unreadable} unreadable history line(s)")
        if problems:  # the partial sample stays (null, never 0), the attempt is not a success
            where = Path(host.target).name if host.facts else host.target  # a facts path would crowd the cause out
            raise probe.ProbeError(f"{host.name} ({where}): {'; '.join(problems)}")
    except ERRORS as exc:
        outcome.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    write_last(remote.last(host.name), outcome)
    return outcome


def cmd_record(args: argparse.Namespace) -> int:
    layout, remote = load_all(Path(args.config))
    hosts = [remote.host(name) for name in args.host] if args.host else list(remote.hosts)
    with ThreadPoolExecutor(max_workers=max(1, len(hosts))) as pool:
        outcomes = list(pool.map(lambda host: record_host(layout, remote, host), hosts))
    if args.json:
        print(json.dumps(outcomes, indent=2, sort_keys=True))
    for outcome in outcomes:
        stream = sys.stdout if outcome["ok"] and not args.json else sys.stderr
        said = (f"recorded {outcome['actors']} actors at {outcome['taken_at']}"
                f"{' (unchanged since the last record, not appended)' if outcome.get('unchanged') else ''}"
                if outcome["ok"]
                else f"record failed: {outcome['error']}")
        print(f"actor_budgets_remote: {outcome['host']}: {said}", file=stream)
        notes = outcome.get("notes")
        for note in notes if isinstance(notes, list) else []:  # a folder with no size fails no record: say its cause
            print(f"actor_budgets_remote: {outcome['host']}: {note}", file=stream)
    return 0 if all(outcome["ok"] for outcome in outcomes) else 1


def last_attempt(path: Path) -> dict[str, object] | None:
    """The newest attempt's outcome, None when none was recorded; an unreadable file reads as a failure."""
    try:
        found: object = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"{path} is unreadable: {exc}"}
    return found if isinstance(found, dict) else {"ok": False, "error": f"{path} is not a JSON object"}


def _require_fresh(remote: RemoteConfig, host: RemoteHost, lines: list[dict[str, object]],
                   now: datetime.datetime) -> None:
    """Refuse to grade a host whose newest attempt failed or whose newest measure is over 24 h old, whatever the
    window asked for: an older within-budget sample is no reading of the host now. A measure dated in the future is
    refused too: it sorts last, so it would hide every later measure until its time came."""
    attempt = last_attempt(remote.last(host.name))
    if attempt is not None and attempt.get("ok") is not True:
        raise report.ReportError(f"{host.name} ({host.target}): newest attempt failed: "
                                 f"{attempt.get('error') or 'no error text recorded'}")
    if not lines:
        raise report.ReportError(f"{host.name}: no readable measure in {remote.history(host.name)}")
    newest = history.parse_time(lines[-1].get("taken_at"))
    limit = min(FRESH_HOURS, host.facts_max_age_hours) if host.facts else FRESH_HOURS
    source = f" from {host.facts}" if host.facts else ""
    if newest is None or now - newest > datetime.timedelta(hours=limit):
        raise report.ReportError(f"{host.name}: newest measure at {newest}{source} is outside the {limit:g} h "
                                 "freshness limit")
    if newest > now:
        raise report.ReportError(f"{host.name}: newest measure at {newest}{source} is dated in the future of {now}: "
                                 f"check the clock, then remove that line from {remote.history(host.name)}")


def build_report(remote: RemoteConfig, host: RemoteHost, window: str,
                 now: datetime.datetime) -> dict[str, object]:
    """The report document of ``host`` over ``window`` ending now.

    An unreadable history line may be the newest sample, so the report is refused (no grades from an older
    sample) and the error names the host, the file and the line numbers."""
    hours = report.window_hours(window)
    log = remote.history(host.name)
    lines, unreadable = history.scan(log)
    if unreadable:
        numbers = ", ".join(map(str, unreadable[:10]))
        raise report.ReportError(f"{host.name}: {log} has {len(unreadable)} unreadable history line(s), "
                                 f"first affected lines: {numbers}")
    _require_fresh(remote, host, lines, now)  # against the whole history, so a stale sample is named by its time
    since = now - datetime.timedelta(hours=hours)
    selected = [line for line in lines if (taken := history.parse_time(line.get("taken_at"))) is not None
                and taken >= since]
    if not selected:
        raise report.ReportError(f"{host.name}: no measure in the {window} window starting at {since.isoformat()}")
    return report.build(selected, host_budgets(remote, host), window, now)


def cmd_report(args: argparse.Namespace) -> int:
    _layout, remote = load_all(Path(args.config))
    host = remote.host(args.host)
    document = build_report(remote, host, args.window, _now())
    if args.json:
        print(json.dumps(document, indent=2, sort_keys=True))
    else:
        print(report.render(document, datetime.datetime.now().astimezone().tzinfo or datetime.UTC))
    return 0 if document["samples"] else 1


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = top.add_subparsers(dest="command", required=True)
    rec = commands.add_parser("record", help="read each remote host once and append to its history")
    rec.add_argument("--host", action="append", default=[], help="a host of linux_runners.pool.guest_boxes")
    rep = commands.add_parser("report", help="one remote host's used against its budgets")
    rep.add_argument("--host", required=True)
    rep.add_argument("--window", default="24h")
    for sub in (rec, rep):
        sub.add_argument("--config", default=default_config())
        sub.add_argument("--json", action="store_true")
    rec.set_defaults(run=cmd_record)
    rep.set_defaults(run=cmd_report)
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return int(args.run(args))
    except ERRORS as exc:
        print(f"actor_budgets_remote: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
