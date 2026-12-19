"""Rows, totals and the text tables of ``actor_resources.py measure``.

One row per actor, joined from independent readings: the process table (RAM, CPU), the Claude transcripts and the
Codex and Grok meters (AI, each in its own runtime's weekly limit: ``actor_resources_meters``) and the trees on
disk (DISK). A reading that could not be taken reads UNMEASURED with its reason in ``note``; a quantity an actor
does not have reads ``n/a``. Nothing is printed as 0 that was not measured as 0."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction

from actor_resources_ai import ClaudeAi
from actor_resources_config import RUNTIMES, Floor
from actor_resources_disk import GIB, MISSING_READER, DiskUsage
from actor_resources_meters import NEVER_SUMMED, STALE_HOURS, Meter, absent_cell
from actor_resources_procs import OTHER, Actor, Usage

KIB_PER_GIB = 1024 ** 2
_KIND_ORDER = {"session": 0, "repo": 1, "job": 2, OTHER: 3, "measure": 4}
_TOP_COMMANDS = 5
_TOP_SESSIONS = 10
#: The rows a launchd job process lands in: its job's own row, or, with no job pid to match, its repo's no-agent
#: row or ``other``. An agent session is found by its own runtime process, so its row never needs a job pid.
JOB_KINDS = ("repo", "job", OTHER)
JOB_ROWS_UNMEASURED = "RAM and CPUs UNMEASURED for the no-agent, launchd job and other rows (no job pid to match)"
SESSION_ROWS_UNMEASURED = ("RAM and CPUs UNMEASURED for this session row: a session a launchd job started outside "
                           "every repo root is counted under `other` while the job pids are unknown")
Row = dict[str, object]


@dataclass(frozen=True)
class Capacity:
    cores: int
    ram_bytes: int
    disk_free_bytes: int
    disk_total_bytes: int


@dataclass(frozen=True)
class Readings:
    usage: Mapping[Actor, Usage]
    elapsed: float
    ai: ClaudeAi
    disk: Mapping[tuple[str, str], DiskUsage]
    disk_reader: bool
    net: Mapping[tuple[str, str], tuple[float | None, int]]
    net_note: str
    #: False when the worktree event log does not exist: silence is then no measure, never a 0 (hstack#5655).
    net_log: bool = True
    #: Why the process listing was not read (a ``ps`` past its deadline); then every RAM, CPUs and CPU-hours cell
    #: is null, never the 0 an empty listing would sum to.
    procs_note: str = ""
    #: Why the launchd job pids are unknown (a ``launchctl list`` past its deadline); then the rows a job process
    #: could land in (``JOB_KINDS``) read RAM and CPUs null, while the agent sessions keep theirs.
    jobs_note: str = ""
    #: The repos of the launchd jobs read: with the job pids unknown, a session such a job started outside every
    #: repo root lands in ``other x <runtime>`` instead of ``<repo> x <runtime>`` (hstack#5739).
    job_owner_repos: frozenset[str] = frozenset()


def _uncertain_session(actor: Actor, readings: Readings) -> bool:
    """Whether ``actor`` is a session row whose RAM and CPUs a job-started session may have moved: the job pids
    are unknown, its runtime has usage under ``other``, and the row is ``other`` or the repo of a job."""
    stray = readings.usage.get(Actor("session", OTHER, actor.runtime))
    return (actor.kind == "session" and bool(readings.jobs_note) and stray is not None and stray.procs > 0
            and bool(readings.job_owner_repos) and (actor.repo == OTHER or actor.repo in readings.job_owner_repos))


def disk_actor(key: tuple[str, str]) -> Actor:
    """The row a (repo, runtime) disk or AI reading belongs to."""
    repo, runtime = key
    return Actor("session", repo, runtime) if runtime in RUNTIMES else Actor("repo", repo)


def _ai_cell(actor: Actor, ai: ClaudeAi, meters: Mapping[str, Meter]) -> Row:
    """The AI cell, in the weekly limit of the actor's OWN runtime: the three limits are never summed."""
    if actor.kind != "session":
        return {"status": "na", "percent_per_hour": None, "note": ""}
    if actor.runtime != "claude":
        meter = meters.get(actor.runtime)
        return meter.cell(actor.repo) if meter is not None else absent_cell(actor.runtime)
    if ai.note:
        return {"status": "unmeasured", "percent_per_hour": None, "note": ai.note}
    total = sum(session.percent_per_hour for session in ai.sessions if session.repo == actor.repo)
    return {"status": "measured", "percent_per_hour": round(total, 3), "note": ""}


def _net_rate(held_rate: tuple[float | None, int] | None, readings: Readings) -> float | None:
    """The actor's net GiB/h. An actor with no event in an intact log claimed and freed nothing: a measured 0, not
    a missing reading (the log is the measure). Null without the reader, without the log itself (a missing file is
    not an empty one, hstack#5655), or when its group has no tree size."""
    if held_rate is not None:
        return held_rate[0]
    return 0.0 if readings.disk_reader and readings.net_log else None


def _disk_cell(actor: Actor, readings: Readings) -> Row:
    key = (actor.repo, actor.runtime)
    held_rate = readings.net.get(key)
    rate = _net_rate(held_rate, readings)  # measured exactly when known, a known 0 included (hstack#5713)
    cell: Row = {"status": "na", "private_gib": None, "private_bytes": None, "trees": 0, "trees_measured": 0,
                 "note": "", "net_gib_per_h": rate, "held": held_rate[1] if held_rate else None,
                 "net_status": "measured" if rate is not None else "unmeasured"}
    if actor.kind not in ("session", "repo"):
        cell.update(net_status="na", net_gib_per_h=None, held=None)
        return cell
    disk = readings.disk.get(key, DiskUsage())
    status = disk.status()
    if status != "none" and not readings.disk_reader:
        status = "unmeasured"
    note = MISSING_READER if not readings.disk_reader else "; ".join(disk.reasons)
    sized = status in ("measured", "partial", "none")
    cell.update(status=status, trees=disk.trees, trees_measured=disk.measured, note=note if status != "none" else "",
                private_gib=disk.private_bytes / GIB if sized else None,  # unrounded: budgets compare it (QTP#23379)
                private_bytes=disk.private_bytes if sized else None, **disk.cache_fields())
    return cell


def _process_cells(actor: Actor, usage: Usage, readings: Readings) -> Row:
    """The cells the process listing reads; all null, with the cause, when it was not read, or when the row could
    hold a launchd job process whose pid is unknown, or a session such a job started (``_uncertain_session``)."""
    note = readings.procs_note or (readings.jobs_note if actor.kind in JOB_KINDS else "")
    if not note and _uncertain_session(actor, readings):
        note = f"{SESSION_ROWS_UNMEASURED} ({readings.jobs_note})"
    if note:
        return {"sessions": None, "procs": None, "ram_gib": None, "cpus": None, "cpu_hours": None,
                "processes": {"status": "unmeasured", "note": note}}
    return {"sessions": len(usage.sessions), "procs": usage.procs, "ram_gib": round(usage.rss_kib / KIB_PER_GIB, 3),
            "cpus": round(usage.cpu_delta / readings.elapsed, 3) if readings.elapsed > 0 else None,
            "cpu_hours": round(usage.cpu_seconds / 3600, 2), "processes": {"status": "measured", "note": ""}}


def _row(actor: Actor, usage: Usage, readings: Readings, meters: Mapping[str, Meter]) -> Row:
    row: Row = {
        "actor": actor.name(), "kind": actor.kind, "repo": actor.repo, "runtime": actor.runtime,
        "label": actor.label, **_process_cells(actor, usage, readings),
        "ai": _ai_cell(actor, readings.ai, meters), "disk": _disk_cell(actor, readings)}
    if actor.kind == OTHER:  # a ranking only of a known membership: none while it is unmeasured (hstack#5739)
        top = sorted(usage.commands.items(), key=lambda item: (-item[1], item[0]))[:_TOP_COMMANDS]
        row["top_commands"] = ([{"command": name, "ram_gib": round(kib / KIB_PER_GIB, 3)} for name, kib in top]
                               if row["ram_gib"] is not None else [])
    return row


def declared_actors(repos: Sequence[str]) -> set[Actor]:
    """Every runtime's session and the no-agent row of each repo the layout declares, and ``other``'s sessions;
    nothing when no layout is given."""
    if not repos:
        return set()
    return ({Actor("session", repo, runtime) for repo in (*repos, OTHER) for runtime in RUNTIMES}
            | {Actor("repo", repo) for repo in repos})


def build_rows(readings: Readings, meters: Mapping[str, Meter] | None = None,
               declared: Sequence[str] = ()) -> list[Row]:
    """One row per actor seen by ANY reading: a repo with only trees, or only transcripts, or only the usage a
    Codex or Grok session logged (``meters``, by runtime), still has its row. Each ``declared`` repo (the
    layout's) has its rows even when idle: every reading here covers the whole host, so an actor none of them saw
    holds a measured 0, and a budget on it is graded instead of reading unmeasured (hstack#5627)."""
    meters = meters or {}
    actors = set(readings.usage) | declared_actors(declared)
    actors |= {Actor("session", repo, runtime) for runtime, meter in meters.items() for repo in meter.repos()}
    actors |= {disk_actor(key) for key in readings.disk}
    actors |= {disk_actor(key) for key in readings.net}
    actors |= {Actor("session", session.repo, "claude") for session in readings.ai.sessions}
    actors.add(Actor(OTHER, OTHER))
    ordered = sorted(actors, key=lambda actor: (_KIND_ORDER[actor.kind], actor.repo, actor.runtime, actor.label))
    return [_row(actor, readings.usage.get(actor, Usage()), readings, meters) for actor in ordered]


def totals(rows: Sequence[Row], capacity: Capacity, floor: Floor) -> Row:
    """The host's capacity, the research floor reserved, what is left for every other actor, and what is used."""
    whole = all(row["ram_gib"] is not None for row in rows)  # a sum missing a row is no total
    cpus = [float(str(row["cpus"])) for row in rows if row["cpus"] is not None] if whole else []
    rams = [float(str(row["ram_gib"])) for row in rows if row["ram_gib"] is not None] if whole else []
    ram_gib = capacity.ram_bytes / GIB
    free_gib = capacity.disk_free_bytes / GIB
    return {
        "cpus": {"capacity": capacity.cores, **_reserved(capacity.cores, floor.cpus, floor.declared, digits=None),
                 "used": round(sum(cpus), 2) if cpus else None},
        "ram_gib": {"capacity": round(ram_gib, 1), **_reserved(ram_gib, floor.ram_gib, floor.declared),
                    "used": round(sum(rams), 1) if rams else None},
        "disk_gib": {"capacity": round(capacity.disk_total_bytes / GIB, 1), "free": round(free_gib, 1),
                     "free_bytes": capacity.disk_free_bytes,  # exact: the budget sum is graded on bytes (#5768)
                     **_reserved(free_gib, floor.disk_gib, floor.declared), **disk_used(rows)}}


def _reserved(room: float, floor: float, declared: bool, *, digits: int | None = 1) -> Row:
    """What the floor leaves of ``room``, nulls if undeclared; ``digits`` None: the exact decimal (CPUs, #5768)."""
    left = float(Fraction(str(room)) - Fraction(str(floor))) if digits is None else round(room - floor, digits)
    return {"research_floor": floor, "left": left} if declared else {"research_floor": None, "left": None}


def measured_any(rows: Sequence[Row]) -> bool:
    """Whether the measure read anything at all: a RAM reading, a measured AI cell, a sized disk cell (an actor
    with no tree is a measured 0) or a measured net disk rate."""
    for row in rows:
        ai, disk = row["ai"], row["disk"]
        if row["ram_gib"] is not None or (isinstance(ai, dict) and ai["status"] == "measured"):
            return True
        if isinstance(disk, dict) and (disk["status"] in ("measured", "partial", "none")
                                       or disk["net_status"] == "measured"):
            return True
    return False


def disk_used(rows: Sequence[Row]) -> Row:
    """The private GiB of every measured tree, with the completeness of that sum: ``measured`` (every tree found
    was measured), ``partial`` (a lower bound) or ``unmeasured`` (``used`` is null: no tree was measured)."""
    cells = [row["disk"] for row in rows]
    sized = [cell for cell in cells if isinstance(cell, dict) and cell["private_bytes"] is not None]
    found = sum(int(str(cell["trees"])) for cell in cells if isinstance(cell, dict))
    measured = sum(int(str(cell["trees_measured"])) for cell in sized)
    status = "measured" if measured >= found else ("partial" if measured else "unmeasured")
    total = sum(int(str(cell["private_bytes"])) for cell in sized)  # bytes summed BEFORE any rounding
    used = {"measured": round(total / GIB, 1), "partial": (total * 10 // GIB) / 10}.get(status)  # a bound: floored
    return {"used": used, "used_bytes": None if used is None else total, "status": status, "trees": found,
            "trees_measured": measured}


def _ai_text(cell: Row) -> str:
    if cell["status"] == "measured":
        old = " stale" if cell.get("stale") and cell["percent_per_hour"] else ""  # a reading past STALE_HOURS
        return f"{float(str(cell['percent_per_hour'])):.2f}{old}"
    return "UNMEASURED" if cell["status"] == "unmeasured" else "n/a"


def _disk_text(cell: Row) -> tuple[str, str, str]:
    """(private GiB, trees, net GiB/h) cells."""
    status = cell["status"]
    trees = f"{cell['trees_measured']}/{cell['trees']}" if status == "partial" else str(cell["trees"])
    size = {"na": "n/a", "unmeasured": "UNMEASURED", "none": "0"}.get(str(status), "")
    if status == "partial":  # a bound: floored from the BYTES like the total, never the 0.1 of a rounded 0.06
        tenths = int(str(cell["private_bytes"])) * 10 // GIB
        size = f">={tenths // 10}.{tenths % 10}"
    elif status == "measured":
        size = f"{float(str(cell['private_gib'])):.1f}"
    net = {"na": "n/a", "unmeasured": "UNMEASURED"}.get(str(cell["net_status"]), "")
    if cell["net_status"] == "measured":
        net = "null" if cell["net_gib_per_h"] is None else f"{float(str(cell['net_gib_per_h'])):+.2f}"
    return size, trees if status != "na" else "n/a", net


def _table(headers: Sequence[str], lines: Sequence[Sequence[str]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    return out + ["| " + " | ".join(line) + " |" for line in lines]


def _shown(row: Row) -> bool:
    """An idle row with nothing measured on it (a declared tree-less, process-less actor) is not printed. A row the
    event log reads (``held`` set, even to 0: a repo that released its last worktree) is printed with its rate."""
    disk = row["disk"]
    ai = row["ai"]
    if isinstance(ai, dict) and ai.get("tokens_per_hour"):
        return True  # usage a Codex or Grok session logged, even while its percent reads UNMEASURED
    if (row["kind"] == "job" and row["procs"] is None) or _session_note(row):
        return True  # a job, or a session a job may have moved, whose processes are unknown: named (#5754)
    return bool(row["procs"] or row["kind"] in (OTHER, "measure")
                or (isinstance(disk, dict) and (disk["trees"] or disk["held"] is not None))
                or (isinstance(ai, dict) and ai["status"] == "measured" and ai["percent_per_hour"]))


def _session_note(row: Row) -> str:
    """The process cause of a session row whose own attribution alone is unknown (``SESSION_ROWS_UNMEASURED``); the
    host-wide causes are said once in the notes instead."""
    processes = row.get("processes")
    note = processes.get("note") if isinstance(processes, dict) else None
    return note if isinstance(note, str) and note.startswith(SESSION_ROWS_UNMEASURED) else ""


def _process_text(row: Row) -> list[str]:
    """(procs, RAM GiB, CPUs, CPU h) cells; UNMEASURED when the process listing was not read."""
    if row["ram_gib"] is None:
        return ["UNMEASURED"] * 4
    cpus = "n/a" if row["cpus"] is None else f"{float(str(row['cpus'])):.2f}"
    return [str(row["procs"]), f"{float(str(row['ram_gib'])):.2f}", cpus, f"{float(str(row['cpu_hours'])):.1f}"]


def actor_lines(rows: Sequence[Row]) -> list[str]:
    headers = ("actor", "sessions", "procs", "AI %/h", "RAM GiB", "CPUs", "CPU h", "disk GiB", "trees", "net GiB/h")
    lines: list[list[str]] = []
    for row in rows:
        ai, disk = row["ai"], row["disk"]
        if not _shown(row) or not isinstance(ai, dict) or not isinstance(disk, dict):
            continue
        procs, *readings = _process_text(row)
        sessions = "UNMEASURED" if row["sessions"] is None else str(row["sessions"])
        lines.append([str(row["actor"]), sessions, procs, _ai_text(ai), *readings, *_disk_text(disk)])
    return _table(headers, lines)


def _disk_used_text(cell: Mapping[str, object]) -> str:
    """A partial sum reads as a lower bound and an unmeasured one as UNMEASURED, never as a whole or a 0."""
    counted = f"{cell['trees_measured']}/{cell['trees']} trees measured"
    if cell["status"] == "unmeasured":
        return f"UNMEASURED ({counted})"
    return f"{'>=' if cell['status'] == 'partial' else ''}{cell['used']} private ({counted})"


def totals_lines(total: Row) -> list[str]:
    headers = ("resource", "capacity", "research floor", "left for the other actors", "used now (all rows)")
    lines: list[list[str]] = []
    for key, label in (("cpus", "CPUs"), ("ram_gib", "RAM GiB"), ("disk_gib", "disk GiB free")):
        cell = total[key]
        if not isinstance(cell, dict):
            continue
        capacity = cell["free"] if key == "disk_gib" else cell["capacity"]
        used = "UNMEASURED" if cell["used"] is None else str(cell["used"])
        used = _disk_used_text(cell) if key == "disk_gib" else used
        floor = "UNDECLARED" if cell["research_floor"] is None else str(cell["research_floor"])
        lines.append([label, str(capacity), floor, "UNMEASURED" if cell["left"] is None else str(cell["left"]), used])
    return _table(headers, lines)


def session_lines(ai: ClaudeAi) -> list[str]:
    """The Claude sessions of the AI window, largest first; empty when the scan was not measured."""
    if ai.note or not ai.sessions:
        return []
    ranked = sorted(ai.sessions, key=lambda session: (-session.percent_per_hour, session.session))
    lines = [[session.session, session.repo, f"{session.percent_per_hour:.2f}", str(session.calls)]
             for session in ranked]
    return _table(("Claude session", "repo", "AI %/h", "calls"), lines)


def meter_session_lines(meters: Mapping[str, object]) -> list[str]:
    """One table per Codex or Grok meter that logged usage in the AI window: its largest sessions, by repo."""
    lines: list[str] = []
    for name, meter in sorted(meters.items()):
        sessions = meter["sessions"] if isinstance(meter, dict) else []
        if not isinstance(sessions, list) or not sessions:
            continue
        found = []
        for item in sessions[:_TOP_SESSIONS]:
            percent = item["percent_per_hour"]
            found.append([str(item["session"]), str(item["repo"]), str(item["kind"]) or "-",
                          "UNMEASURED" if percent is None else f"{float(percent):.2f}", str(item["tokens_per_hour"])])
        lines += _table((f"{name.capitalize()} session", "repo", "kind", "AI %/h", "tokens/h"), found)
        more = len(sessions) - _TOP_SESSIONS
        lines += ([f"({more} more {name} sessions in --json)"] if more > 0 else []) + [""]
    return lines


def _meter_line(name: str, meter: Mapping[str, object], said: bool) -> str:
    """One meter in words: its newest reading with its age and source, its conversion, the account's movement."""
    reading, conversion, direct = meter["reading"], meter["conversion"], meter["direct"]
    parts = ["no weekly reading logged"]
    if isinstance(reading, dict):
        age = float(str(reading["age_seconds"])) / 3600
        old = f" (STALE: older than {STALE_HOURS:g} h)" if meter["stale"] else ""
        parts = [f"weekly reading {reading['used_percent']:g} % seen {age:.1f} h ago{old} in "
                 f"{meter['reading_source']}"]
    if isinstance(conversion, dict):
        parts.append(f"conversion {conversion['points']:g} points over {float(str(conversion['weight'])):.3g} "
                     f"{conversion['weight_unit']} logged on this host "
                     f"(+-{float(str(conversion['relative_error'])):.0%})")
    if isinstance(direct, dict):
        parts.append(f"the account moved {direct['points']:g} points over the {direct['hours']:g} h up to its "
                     f"newest reading, every host counted")
    if meter["note"] and not said:
        parts.append(str(meter["note"]))
    return f"- AI {name}, in {meter['unit']}: " + "; ".join(parts)


def meter_note_lines(meters: Mapping[str, object], rows: Sequence[Row]) -> list[str]:
    """One line per Codex or Grok meter, then the never-summed line. A reason an actor row's cell already carries
    (printed by ``note_lines``) is not repeated; with no such row it is said here, so it is never lost."""
    lines = []
    for name, meter in sorted(meters.items()):
        if not isinstance(meter, dict):
            continue
        cells = [row["ai"] for row in rows if _shown(row)]  # only a printed row's reason is printed
        said = any(isinstance(cell, dict) and cell.get("meter") == name and cell["status"] == "unmeasured"
                   for cell in cells)
        lines.append(_meter_line(name, meter, said))
    return [*lines, f"- {NEVER_SUMMED}"]


def _top_commands(row: Row) -> list[dict[str, object]]:
    found = row.get("top_commands")
    return [entry for entry in found if isinstance(entry, dict)] if isinstance(found, list) else []


def note_lines(rows: Sequence[Row]) -> list[str]:
    """Each distinct reason a cell of a printed row reads UNMEASURED or PARTIAL, once, with the actors it applies
    to; an idle declared row is not printed, so its reason is said by the scan-wide or meter line instead."""
    reasons: dict[str, list[str]] = {}
    top = [f"{entry['command']} {entry['ram_gib']}" for row in rows for entry in _top_commands(row)]
    largest = [f"- other, largest commands by RAM (GiB): {', '.join(top)}"] if top else []
    for row in filter(_shown, rows):
        if _session_note(row):
            reasons.setdefault(f"PROCESSES {_session_note(row)}", []).append(str(row["actor"]))
        for key in ("ai", "disk"):
            cell = row[key]
            if isinstance(cell, dict) and cell["note"] and cell["status"] in ("unmeasured", "partial"):
                reasons.setdefault(f"{key.upper()} {cell['note']}", []).append(str(row["actor"]))
    return largest + [f"- {reason} [{', '.join(actors[:4])}{', ...' if len(actors) > 4 else ''}]"
                      for reason, actors in sorted(reasons.items())]

