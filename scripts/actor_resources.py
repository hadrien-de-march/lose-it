#!/usr/bin/env python3
"""One read-only measure of this host: AI, RAM, CPU and DISK per actor (programme actor-budgets-2026-12, row 2).

    actor_resources.py measure [--json] [--sample-seconds N] [--ai-hours H] [--ai-seconds N]
                               [--disk-seconds N] [--tree-seconds N] [--ps-seconds N] [--total-seconds N]
                               [--disk-window 3h] [--config PATH]

One row per actor:

* ``<repo> x <runtime>``: the claude, codex and grok sessions of a repo, with their subagents and every process
  they started; ``<repo> (no agent)``: processes in a repo's roots under no agent;
* ``job <label>``: a launchd agent declared in the LaunchAgents directory, with the processes under its pid;
* ``other``: whatever is attributed to none of them, never dropped; ``measure``: this command's own processes.

RAM is the RSS sum. CPUs is the CPU-time delta between two ``ps`` snapshots ``--sample-seconds`` apart (default
10) over the measured wall time, beside the cumulative CPU hours. AI is each runtime's %/h of ITS OWN weekly limit
over ``--ai-hours``, three limits never summed: Claude from ``claude_usage_burn``'s scanner and fit, Codex and Grok
from the weekly readings and the usage their sessions log (``actor_resources_meters``, plan row 7). DISK is
the APFS private bytes of the worktrees and cache roots, with the net GiB/h of the worktree event log
(programme row 1). The totals give the host's capacity, the research floor reserved (``research_floor``) and
what is left for every other actor.

It changes nothing: no file written, no process signalled but its own transcript-scan child, launchd only read.
It is bounded: the sample, then at most ``--disk-seconds`` of tree measuring, while the transcript scan runs
beside them for at most ``--ai-seconds`` from the start, whatever they take (defaults 10 + 20 beside 120 s); each
process listing of the sample gets at most ``--ps-seconds`` (default 30). ``--total-seconds`` bounds them ALL: each
phase gets at most what is left of it, and a phase it cuts short is named in ``cut_by_total`` (hstack#5762). A
reading that does not fit reads UNMEASURED or PARTIAL with its reason: a process listing past its deadline leaves
RAM and CPUs UNMEASURED for every actor (``unmeasured`` names the cause, on stderr too) while AI and DISK are still
read, and a launchd plist past its deadline is skipped and named (``plists_unread``). A measure that read nothing at
all, or an input that cannot be read for any other reason, stops the command, exit 1, naming it.
The layout (repos, pools, caches, floor) is ``actor_resources:`` in ``.hstack.yaml`` (actor_resources_config.py).
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import shutil
import socket
import sys
import time
from pathlib import Path

import actor_resources_ai as ai_reader
import actor_resources_disk as disk_reader
import actor_resources_jobs as job_reader
import actor_resources_meters as meter_reader
import actor_resources_procs as proc_reader
import actor_resources_table as table
from actor_resources_config import ConfigError, Layout, default_config, load_layout
from actor_resources_disk import read_disk

SCHEMA = 1
#: The transcript scan took 52-56 s for a 1 h window on the loaded Mac this was written on (2026-12-01), so a
#: 40 s deadline read the Claude cells UNMEASURED there; 120 s measures them with room (hstack#5602).
DEFAULT_AI_SECONDS = 120.0
#: (usage, wall seconds, vanished processes (None when a listing was not read: unknown, never 0), jobs,
#: label-less plists, plists skipped past their deadline, why the job pids are unknown).
Sampled = tuple[dict[proc_reader.Actor, proc_reader.Usage], float, int | None, list[job_reader.Job], list[str],
                list[str], str]
#: The resources the process listing alone reads; a listing past its deadline leaves exactly these unmeasured.
PROCESS_RESOURCES = ("ram_gib", "cpus")
#: The ``unmeasured`` key of a ``launchctl list`` past its deadline: only the rows a job process could land in.
JOB_ATTRIBUTION = "job_attribution"
DiskByActor = dict[tuple[str, str], disk_reader.DiskUsage]
NetByActor = disk_reader.NetRates
Procs = dict[int, proc_reader.Proc]


def build_roots(layout: Layout) -> list[tuple[str, str]]:
    """(directory, repo) for every root a working directory may sit in, each also by its resolved path."""
    roots: set[tuple[str, str]] = set()
    for repo in layout.repos:
        for path in (repo.checkout, *layout.cache_roots.get(repo.name, ())):
            if path is not None:
                roots |= {(str(path), repo.name), (os.path.realpath(path), repo.name)}
    for directory, _runtime, name in disk_reader.pool_directories(layout):
        if name is not None:
            roots |= {(str(directory), name), (os.path.realpath(directory), name)}
    return sorted(roots)


def host_capacity(home: Path) -> table.Capacity:
    """Cores, physical RAM and the free and total bytes of the filesystem holding the home directory."""
    disk = shutil.disk_usage(home)
    ram = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    return table.Capacity(os.cpu_count() or 0, ram, disk.free, disk.total)


def settle_misread(before: Procs, after: Procs, seconds: float) -> Procs:
    """``before``, where a process ``ps`` misread (it reads as new, too old for ``seconds``) has its later time: 0 used."""
    old = {pid: proc for pid, proc in after.items() if proc.cpu_seconds > seconds * (os.cpu_count() or math.inf)
           and (pid not in before or before[pid].cpu_seconds > proc.cpu_seconds)}
    for pid, proc in old.items():
        print(f"actor_resources: pid {pid} ({proc.comm}): {proc.cpu_seconds:.0f} CPU seconds and no usable earlier time, "
              f"more than the host can run in {seconds:.1f} s; its CPU use counts 0", file=sys.stderr)
    return {**before, **old}


def _deadline_cause(exc: proc_reader.DeadlineError) -> str:
    return f"RAM and CPUs UNMEASURED for every actor: {exc}"


def sample(args: argparse.Namespace, layout: Layout, roots: list[tuple[str, str]],
           total: proc_reader.Total | None = None) -> tuple[Sampled, str]:
    """((usage per actor, wall seconds between the snapshots, vanished processes, launchd jobs, label-less plists,
    plists skipped past their deadline, why the job pids are unknown), why RAM and CPUs are unmeasured). A process
    listing past its deadline AFTER the jobs were read keeps the jobs and their plist causes (hstack#5737)."""
    total = total or proc_reader.Total(None)
    run = proc_reader.listing_run(args.ps_seconds, total)
    before = proc_reader.snapshot(run)
    started = proc_reader.now()
    jobs, unlabelled, unread, jobs_note = read_jobs(layout, roots, total)
    pause, _flag = total.bound(max(args.sample_seconds - (proc_reader.now() - started), 0.0), "--sample-seconds",
                               "the CPU sample interval")
    time.sleep(pause)
    try:
        after = proc_reader.snapshot(run)
    except proc_reader.DeadlineError as exc:
        usage = job_rows(jobs, jobs_note, procs_unread=True)
        return (usage, 0.0, None, jobs, unlabelled, unread, jobs_note), _deadline_cause(exc)
    elapsed = proc_reader.now() - started
    try:
        ctx = proc_reader.Context(
            cwds=proc_reader.read_cwds(run), commands=proc_reader.read_commands(run), roots=roots,
            runtime_names=layout.runtime_names, self_pid=os.getpid(),
            job_pids={job.pid: (job.label, job.repo) for job in jobs if job.pid is not None})
    except proc_reader.DeadlineError as exc:  # both snapshots were read: their interval and vanished count stand
        usage, vanished = job_rows(jobs, jobs_note, procs_unread=True), sum(pid not in after for pid in before)
        return (usage, elapsed, vanished, jobs, unlabelled, unread, jobs_note), _deadline_cause(exc)
    usage, vanished = proc_reader.attribute(settle_misread(before, after, elapsed), after, ctx)
    usage = {**job_rows(jobs, jobs_note, procs_unread=False), **usage}
    return (usage, elapsed, vanished, jobs, unlabelled, unread, jobs_note), ""


def read_jobs(layout: Layout, roots: list[tuple[str, str]],
              total: proc_reader.Total | None = None) -> tuple[list[job_reader.Job], list[str], list[str], str]:
    """(launchd jobs, label-less plists, plists skipped past their deadline, why the job pids are unknown). Each
    ``plutil`` and ``launchctl list`` read gets its own bound or what is left of the measure's ``total``."""
    pid_causes: list[str] = []
    run = proc_reader.bounded_run(proc_reader.DEFAULT_LISTING_SECONDS, "", total or proc_reader.Total(None),
                                  "the launchd job reads")
    jobs, unlabelled, unread = job_reader.read_jobs(layout.launch_agents, roots, run, pid_causes=pid_causes)
    return jobs, unlabelled, unread, (f"{table.JOB_ROWS_UNMEASURED}: {pid_causes[0]}" if pid_causes else "")


def job_rows(jobs: list[job_reader.Job], jobs_note: str,
             procs_unread: bool) -> dict[proc_reader.Actor, proc_reader.Usage]:
    """An empty usage per job whose row must stand though no process of it was attributed: every job while the
    job pids are unknown (``jobs_note``), and every running job while the process listing was not read
    (``procs_unread``); their cells then read unmeasured with the cause, never dropped (hstack#5739, #5754)."""
    return {proc_reader.Actor("job", job.repo or proc_reader.OTHER, label=job.label): proc_reader.Usage()
            for job in jobs if jobs_note or (procs_unread and job.pid is not None)}


def sample_or_cause(args: argparse.Namespace, layout: Layout, roots: list[tuple[str, str]],
                    total: proc_reader.Total | None = None) -> tuple[Sampled, str]:
    """The sample, or the cause when the FIRST process listing passed its deadline: RAM and CPUs are then
    unmeasured, never 0, and the jobs are still read, so their count and rows are never a measured 0 (#5754).
    Any other failure of the listing still stops the measure."""
    try:
        return sample(args, layout, roots, total)
    except proc_reader.DeadlineError as exc:
        jobs, unlabelled, unread, jobs_note = read_jobs(layout, roots, total)
        usage = job_rows(jobs, jobs_note, procs_unread=True)
        return (usage, 0.0, None, jobs, unlabelled, unread, jobs_note), _deadline_cause(exc)


def ai_note(claude: ai_reader.ClaudeAi) -> str:
    """The scan-wide AI line of ``notes``: why the scan is UNMEASURED, else the calibration it was read with.

    Host-wide, so it is printed even when no actor row carries a Claude cell (a failed scan never reads as an
    empty window)."""
    if claude.note:
        return f"AI (Claude transcript scan): {claude.note}"
    return f"AI (Claude transcript scan): {claude.rate_note}" if claude.rate_note else ""


def take(args: argparse.Namespace, layout: Layout, total: proc_reader.Total | None = None) -> dict[str, object]:
    """Every reading of one measure, as the JSON document. ``total`` started at the very start of the measure
    (``cmd_measure``), so the layout load and root discovery count against it; else it starts here."""
    total = total or proc_reader.Total(args.total_seconds)
    roots = total.required("the root discovery", lambda: build_roots(layout))  # bounded too (hstack#5768)
    ai_end, ai_flag = total.phase_end(args.ai_seconds, "--ai-seconds")  # the end and its flag from one reading
    meters = meter_reader.Scan(args.ai_hours, max(ai_end - proc_reader.now(), 0.0), roots, proc_reader.OTHER,
                               flag=ai_flag, phase_end=ai_end)  # the END itself, never a duration (hstack#5768)
    started = total.started  # the wall time counts the layout load and the root discovery too (hstack#5760)

    def other_readings() -> tuple[tuple[Sampled, str], tuple[DiskByActor, bool], tuple[NetByActor | None, str]]:
        return (sample_or_cause(args, layout, roots, total), read_disk(args, layout, total),
                disk_reader.net_rates_within(args.disk_window, layout, total))

    ((sampled, procs_note), (disk, has_reader), (net, net_note)), claude = ai_reader.collect_within(
        args, total, roots, proc_reader.OTHER, other_readings)
    usage, elapsed, vanished, jobs, unlabelled, unread, jobs_note = sampled
    repo_names = tuple(repo.name for repo in layout.repos)
    readings = table.Readings(usage, elapsed, claude, disk, has_reader, net or {}, net_note, net is not None,
                              procs_note, jobs_note, job_reader.owner_repos(jobs, unread, repo_names))
    rows = table.build_rows(readings, meters.result(), repo_names)
    if meters.late() and meters.flag == proc_reader.TOTAL_SECONDS_FLAG:  # the scan's own end and flag (#5797)
        total.record_cut(ai_reader.AI_PHASE)
    cuts = sorted(total.cuts.values())
    notes = (*layout.notes, net_note, ai_note(claude), procs_note, jobs_note,
             *(f"launchd job skipped, its plist unread: {cause}" for cause in unread), *cuts)
    return {**_document(args, layout, (rows, claude, meters, sampled, procs_note), started),
            "cut_by_total": cuts, "notes": [note for note in notes if note]}


#: (actor rows, the Claude scan, the Codex and Grok meters, the sample, why RAM and CPUs are unmeasured).
Taken = tuple[list[dict[str, object]], ai_reader.ClaudeAi, meter_reader.Scan, Sampled, str]


def _document(args: argparse.Namespace, layout: Layout, taken: Taken, started: float) -> dict[str, object]:
    """The JSON document of one measure but its notes and total-deadline cuts, which ``take`` adds."""
    rows, claude, meters, sampled, procs_note = taken
    _usage, elapsed, vanished, jobs, unlabelled, unread, jobs_note = sampled
    unmatched = sorted(str(path) for path, _rt, name in disk_reader.pool_directories(layout) if name is None)
    return {
        "schema": SCHEMA, "host": socket.gethostname().split(".")[0],
        "taken_at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "sample_seconds": round(elapsed, 2), "ai_hours": args.ai_hours, "disk_window": args.disk_window,
        "actors": rows, "totals": table.totals(rows, host_capacity(Path.home()), layout.floor),
        "ai_sessions": [vars(session) for session in claude.sessions], "ai_rate": claude.rate_note,
        "ai_meters": meters.document(), "ai_units": meter_reader.UNITS,
        "jobs": [{"label": job.label, "repo": job.repo, "pid": job.pid, "plist": job.plist} for job in jobs],
        "vanished_processes": vanished, "unmatched_pool_directories": unmatched, "plists_without_label": unlabelled,
        "plists_unread": unread, "unmeasured": unmeasured(procs_note, jobs_note),
        "wall_seconds": round(proc_reader.now() - started, 1),
    }


def unmeasured(procs_note: str, jobs_note: str) -> dict[str, str]:
    """resource (or ``JOB_ATTRIBUTION``) -> why the measure could not read it."""
    found = dict.fromkeys(PROCESS_RESOURCES, procs_note) if procs_note else {}
    return {**found, JOB_ATTRIBUTION: jobs_note} if jobs_note else found


def _when(document: dict[str, object], zone_name: str) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"`kpi.timezone` {zone_name!r} is not a known time zone") from exc
    taken = datetime.datetime.fromisoformat(str(document["taken_at"]))
    return taken.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S %Z")


def _vanished_text(vanished: object) -> str:
    """The vanished-process count, or why it is unknown (a process listing past its deadline, #5754)."""
    return "unknown (a process listing was not read)" if vanished is None else str(vanished)


def _footer(document: dict[str, object]) -> list[str]:
    jobs, unmatched, notes = document["jobs"], document["unmatched_pool_directories"], document["notes"]
    unlabelled = document["plists_without_label"]
    assert isinstance(jobs, list) and isinstance(unmatched, list) and isinstance(notes, list)
    assert isinstance(unlabelled, list)
    unread = document.get("unmeasured")
    known = not (isinstance(unread, dict) and JOB_ATTRIBUTION in unread)  # a null pid then is no idle job (#5739)
    running = str(sum(1 for job in jobs if job["pid"] is not None)) if known else "an unknown number"
    lines = [f"- launchd jobs: {len(jobs)} declared, {running} running; an idle one has no row (see --json); "
             f"plists with no Label, declaring no job: {len(unlabelled)}",
             f"- processes that vanished during the sample (their last CPU is not counted): "
             f"{_vanished_text(document['vanished_processes'])}"]
    if unmatched:
        lines.append(f"- pool directories matching no repo, their trees counted under `other x <runtime>`: "
                     f"{len(unmatched)} (first: {unmatched[0]})")
    return lines + [f"- {note}" for note in notes if note]


def render(document: dict[str, object], zone_name: str) -> str:
    """The text report: the actor table, the totals, the Claude sessions, then one line per note."""
    rows, totals, sessions = document["actors"], document["totals"], document["ai_sessions"]
    assert isinstance(rows, list) and isinstance(totals, dict) and isinstance(sessions, list)
    lines = [f"actor resources on {document['host']} at {_when(document, zone_name)}: CPU over "
             f"{document['sample_seconds']} s, AI over the last {document['ai_hours']:g} h, net disk over "
             f"{document['disk_window']} (took {document['wall_seconds']} s)", ""]
    lines += table.actor_lines(rows) + [""] + table.totals_lines(totals) + [""]
    claude = ai_reader.ClaudeAi(tuple(ai_reader.Session(**session) for session in sessions), 0.0)
    session_table = table.session_lines(claude)
    meters = document["ai_meters"]
    assert isinstance(meters, dict)
    lines += session_table + ([""] if session_table else []) + table.meter_session_lines(meters)
    return "\n".join(lines + _footer(document) + table.note_lines(rows) + table.meter_note_lines(meters, rows))


def nothing_causes(document: dict[str, object]) -> list[str]:
    """Every distinct cause of a measure that read nothing: its notes, then each actor's AI and disk cell note and
    each meter note, named, since the document itself is never printed then (hstack#5737)."""
    rows, notes, meters = document["actors"], document["notes"], document["ai_meters"]
    assert isinstance(rows, list) and isinstance(notes, list) and isinstance(meters, dict)
    causes = [str(note) for note in notes]
    for row in rows:
        for name in ("ai", "disk"):
            cell = row[name]
            if isinstance(cell, dict) and cell.get("note"):
                causes.append(f"{row['actor']} {name}: {cell['note']}")
    causes += [f"AI {name}: {meter['note']}" for name, meter in sorted(meters.items())
               if isinstance(meter, dict) and meter.get("note")]
    return list(dict.fromkeys(causes))


def degraded(document: dict[str, object]) -> list[str]:
    """What the measure could not read, one line each for stderr; refused (exit 1) when it read nothing at all."""
    rows, notes, unread = document["actors"], document["notes"], document["plists_unread"]
    assert isinstance(rows, list) and isinstance(notes, list) and isinstance(unread, list)
    if not table.measured_any(rows):
        raise proc_reader.MeasureError("nothing could be measured: " + "; ".join(nothing_causes(document)))
    unmeasured = document["unmeasured"]
    assert isinstance(unmeasured, dict)
    causes = sorted(set(unmeasured.values()))
    cuts = document.get("cut_by_total", [])
    assert isinstance(cuts, list)
    return [*causes, *(f"launchd job skipped, its plist unread: {cause}" for cause in unread), *map(str, cuts)]


def cmd_measure(args: argparse.Namespace) -> int:
    total = proc_reader.Total(args.total_seconds)  # the first instruction: the layout load counts (hstack#5760)
    layout = total.required(f"the layout load of {args.config}", lambda: load_layout(Path(args.config)))
    document = take(args, layout, total)
    for line in degraded(document):
        print(f"actor_resources: {line}", file=sys.stderr)
    print(json.dumps(document, indent=2, sort_keys=True) if args.json else render(document, layout.timezone))
    return 0


def _positive(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"{text!r} must be finite and above 0")
    return value


def _not_negative(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"{text!r} must be finite and not negative")
    return value


class Smallest(argparse.Action):
    """Keeps the SMALLEST of the values given, so a caller can shorten the recorder's ``--total-seconds`` but
    never lengthen it past the recorder's own outer deadline (hstack#5762)."""

    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: object,
                 option_string: str | None = None) -> None:
        assert isinstance(values, float)
        given = getattr(namespace, self.dest, None)
        setattr(namespace, self.dest, values if given is None else min(given, values))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    measure = sub.add_parser("measure", help="one row per actor: AI, RAM, CPU and DISK (read-only)")
    measure.add_argument("--json", action="store_true")
    measure.add_argument("--sample-seconds", type=_positive, default=10.0, help="between the two ps snapshots")
    measure.add_argument("--ai-hours", type=_positive, default=1.0, help="the Claude burn window")
    measure.add_argument("--ai-seconds", type=_not_negative, default=DEFAULT_AI_SECONDS,
                         help="deadline of the transcript scan, counted from the start of the measure")
    measure.add_argument("--disk-seconds", type=_not_negative, default=20.0, help="deadline of the tree measuring")
    measure.add_argument("--tree-seconds", type=_positive, default=disk_reader.TREE_TIMEOUT_SECONDS,
                         help="bound of ONE tree, within the --disk-seconds deadline")
    measure.add_argument("--ps-seconds", type=_positive, default=proc_reader.DEFAULT_LISTING_SECONDS,
                         help="deadline of EACH process listing of the sample (two ps snapshots, the ps command "
                              "listing, lsof)")
    measure.add_argument(proc_reader.TOTAL_SECONDS_FLAG, type=_positive, default=None, action=Smallest,
                         help="deadline of the WHOLE measure, every phase included; given twice, the smaller wins "
                              "(default: none; `actor_budgets.py history record` gives one under its own)")
    measure.add_argument("--disk-window", default="3h", help="window of the net GiB/h, e.g. 90m, 3h, 2d")
    measure.add_argument("--config", default=str(default_config()), help="the .hstack.yaml holding actor_resources:")
    measure.add_argument("--ai-root", default=None, help="transcript root (default: claude_usage_burn's)")
    measure.add_argument("--ai-state-file", default=None, help="calibration file (default: claude_usage_burn's)")
    measure.set_defaults(func=cmd_measure)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result: int = args.func(args)
    except (ConfigError, proc_reader.MeasureError, RuntimeError, OSError) as exc:
        print(f"actor_resources: {exc}", file=sys.stderr)
        return 1
    return result


if __name__ == "__main__":
    sys.exit(main())
