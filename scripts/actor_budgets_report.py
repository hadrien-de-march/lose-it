"""Used against budget per actor and resource over a window of the measure history (``actor_budgets.py report``).

For each actor and each of the five budgeted resources, over the history lines of the window:

* ``latest``: the reading of the NEWEST measure of the window (null when that measure could not take it);
* ``peak`` and ``p90``: the largest reading, and the nearest-rank 90th percentile (the ``ceil(0.9 n)``-th smallest);
* ``samples``, and ``over_samples``: how many readings there are, and how many were above the budget;
* ``state``: ``OVER`` when ``latest`` is above the budget, ``ok`` when it is not, ``partial`` when ``latest`` is a
  lower bound under the budget with no complete reading in the window (it cannot tell),
  ``unmeasured`` when the newest measure has no reading, and
  ``no budget`` when the actor's entry budgets no such resource. ``peak_over`` says the peak was above the budget.
* a PARTIAL reading (a lower bound) never replaces the last complete one: it is no sample, and a resource the
  newest measure read only in part shows the newest complete reading of the window (``complete_at``,
  ``complete_age_hours``, ``partial_coverage``); a bound above the budget is still OVER (``actor_budgets_cells``).
* ``reading_note``, only on a ``latest`` the measure marked: why it is weaker than a fresh measured reading.

Nothing here refuses, sheds or signals anything: the document is the data a board row or a gate reads.
"""
from __future__ import annotations

import datetime
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction

from actor_budgets_cells import Track, cell, coverage_of, grouped, note_text, reading_notes, settle, stamp_ages, track
from actor_budgets_cells import one_disk_source as one_disk_source
from actor_budgets_cells import percentile90 as percentile90  # re-exported: callers read it here
from actor_budgets_config import GENERIC_SOURCE, RESOURCES, Budget, Budgets
from actor_budgets_history import Line, attribution_unmeasured, disk_room, disk_slack, parse_time, unmeasured
from actor_resources_config import Floor

SCHEMA = 1
LABELS = {"ai_percent_per_hour": "AI %/h", "ram_gib": "RAM GiB", "cpus": "CPUs", "disk_gib": "disk GiB",
          "disk_net_gib_per_hour": "net GiB/h"}
#: The resources the measure's totals give a capacity for, by their key in ``totals``.
CAPACITY_KEYS = {"cpus": "cpus", "ram_gib": "ram_gib", "disk_gib": "disk_gib"}
#: A budget sum above a room that is only a lower bound: it cannot tell (the board reads it UNMEASURED).
EXCEEDS_BOUND = "exceeds a lower bound of what is left"
#: A sum within a legacy disk room's rounding either way (:func:`disk_slack`): neither a fit nor an excess.
UNPROVEN = "unproven: the disk measure has rounded GiB and no free_bytes and used_bytes"
BUDGETED_KINDS = ("session", "repo")
_KIND_ORDER = {"session": 0, "repo": 1, "job": 2, "other": 3, "measure": 4}
_UNITS = {"m": 1 / 60, "h": 1.0, "d": 24.0}
Key = tuple[str, str, str, str]
#: A job, ``other`` and the measure itself: rows the budget schema does not cover.
_NO_SCHEMA = Budget({}, "", "", "")


class ReportError(Exception):
    """The report could not be built; the message names the argument or the reading that is wrong."""


@dataclass
class Series:
    name: str
    values: dict[str, list[float]] = field(default_factory=dict)
    latest: dict[str, float | None] = field(default_factory=dict)
    partial: frozenset[str] = frozenset()
    #: A Codex or Grok session logged tokens in the window / in the newest measure (history ``used_tokens``; an
    #: older line without the flag is no evidence either way), even where its AI percent could not be converted.
    window_tokens: bool = False
    latest_tokens: bool = False
    tracks: dict[str, Track] = field(default_factory=dict)
    notes: Mapping[str, Mapping[str, object]] = field(default_factory=dict)  # of the newest measure's readings


def window_hours(text: str) -> float:
    """``90m``, ``3h`` or ``2d`` as hours."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([mhd])", text.strip())
    if not match or float(match.group(1)) <= 0:
        raise ReportError(f"--window {text!r} is not a positive duration such as 90m, 24h or 7d")
    return float(match.group(1)) * _UNITS[match.group(2)]


def _key(row: Mapping[str, object]) -> Key:
    return (str(row.get("kind") or ""), str(row.get("repo") or ""), str(row.get("runtime") or ""),
            str(row.get("label") or ""))


def collect(lines: Sequence[Line]) -> dict[Key, Series]:
    """Every actor of the window with its readings oldest first; ``latest`` comes from the newest line only."""
    found: dict[Key, Series] = {}
    for index, line in enumerate(one_disk_source(lines)):
        rows = line.get("actors")
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            series = found.setdefault(_key(row), Series(str(row.get("actor") or "")))
            tokens = row.get("used_tokens") is True
            series.window_tokens |= tokens
            readings = {name: row.get(name) for name in RESOURCES}
            numbers = {name: float(value) for name, value in readings.items()
                       if isinstance(value, int | float) and not isinstance(value, bool)}
            marked = row.get("partial")
            bounds = frozenset(str(name) for name in marked) if isinstance(marked, list) else frozenset()
            for name, number in numbers.items():
                if name not in bounds:  # a lower bound is no sample of the whole (actor_budgets_cells)
                    series.values.setdefault(name, []).append(number)
            track(series.tracks, numbers, bounds, line.get("taken_at"), coverage_of(row))
            if index == len(lines) - 1:
                series.latest_tokens = tokens
                series.latest, series.notes = {name: numbers.get(name) for name in RESOURCES}, reading_notes(row)
                series.partial = bounds
    return found


def _entry_key(repo: str, runtime: str) -> tuple[Key, str]:
    """The measure's key and row name of a configured ``repo x runtime`` entry."""
    if runtime == "none":
        return ("repo", repo, runtime, ""), f"{repo} (no agent)"
    return ("session", repo, runtime, ""), f"{repo} x {runtime}"


def _budget_of(key: Key, budgets: Budgets) -> Budget | None:
    """The budget of a measured row; a job, ``other`` and the measure itself have no budget schema."""
    kind, repo, runtime, _label = key
    return budgets.of(repo, runtime) if kind in BUDGETED_KINDS else None


def _actor(key: Key, series: Series, budget: Budget | None) -> dict[str, object]:
    held = budget if budget is not None else _NO_SCHEMA
    cells = {name: _cell(held.limits.get(name), series, name) for name in RESOURCES}
    return {"actor": series.name, "kind": key[0], "repo": key[1], "runtime": key[2], "label": key[3],
            "budgeted": bool(held.limits), "budget_source": held.source, "basis": held.basis,
            "decided": held.decided, "note": held.note, "resources": cells,
            "window_tokens": series.window_tokens, "latest_tokens": series.latest_tokens,
            "over": sorted(name for name, found in cells.items() if found["over"])}


def _cell(budget: float | None, series: Series, name: str) -> dict[str, object]:
    """The cell of ``name``; one the newest measure read only in part settles on the last complete reading."""
    values = series.values.get(name, ())
    if name not in series.partial:
        return cell(budget, values, series.latest.get(name), False, series.notes.get(name))
    latest, bound, extra = settle(budget, series.tracks.get(name))
    return cell(budget, values, latest, bound, extra)


def actors(found: Mapping[Key, Series], budgets: Budgets) -> list[dict[str, object]]:
    """One document row per actor measured in the window or named by an entry, in the measure's order."""
    every = dict(found)
    for repo, runtime in budgets.actors:
        key, name = _entry_key(repo, runtime)
        every.setdefault(key, Series(name))
    ordered = sorted(every, key=lambda key: (_KIND_ORDER.get(key[0], len(_KIND_ORDER)), *key[1:]))
    return [_actor(key, every[key], _budget_of(key, budgets)) for key in ordered]


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _sum_state(name: str, total: Fraction, left: Fraction | float | None, semantics: str, bound: bool = False,
               slack: Fraction = Fraction(0)) -> str:
    if left is None:
        return "no capacity reading"
    room = left if isinstance(left, Fraction) else Fraction(str(left))
    if total <= room - slack:  # both exact: no rounding decides a fit
        return "fits"
    if bound:  # ``left`` is only a lower bound (the held bytes were partly measured): the true room may be larger
        return EXCEEDS_BOUND
    if total <= room + slack:  # inside the rounding of a legacy disk measure, either way (hstack#5768)
        return UNPROVEN
    if name != "cpus":
        return "exceeds what is left"
    return "oversubscribed, allowed: ceilings" if semantics == "caps" else "OVERSUBSCRIBED: reservations"


def effective_budgets(budgets: Budgets, measured: Sequence[Key] = ()) -> list[tuple[str, Mapping[str, float]]]:
    """The runtime and limits of each actor the report shows, once: every configured entry, and each measured agent
    or repo row (which gets the ``default`` when no entry names it). A job, ``other`` and the measure have none."""
    keys = {_entry_key(repo, runtime)[0] for repo, runtime in budgets.actors} | set(measured)
    return [(key[2], budget.limits) for key in sorted(keys) if (budget := _budget_of(key, budgets)) is not None]


def totals(newest: Line | None, budgets: Budgets, measured: Sequence[Key] = (),
           floor: Floor | None = None) -> list[dict[str, object]]:
    """Per resource: the sum of the shown actors' budgets against the host's capacity less the research floor;
    for disk, against :func:`disk_room` (free plus held, less the floor). AI has one row per ``runtime``: each % is of
    that runtime's own weekly limit, so the three are never summed.

    ``measured`` are the actor keys of the window (``collect``), so an actor budgeted by the ``default`` counts.
    ``floor`` is the reader's own config floor: when declared, it is the floor whatever the measure recorded
    (:func:`host_floor`).
    """
    host = newest.get("totals") if newest is not None else None
    effective = effective_budgets(budgets, measured)
    rows: list[dict[str, object]] = []
    for name, runtime, limits in ((name, *group) for name in RESOURCES for group in grouped(name, effective)):
        # Summed EXACTLY as the decimals the config states: 0.1 + 0.2 fits 0.3, 6 + 1.0004 exceeds 7 (#5626), and
        # 1 + 1e-30 exceeds 1, which a 28-digit Decimal sum would round away (hstack#5640)
        total = sum((Fraction(str(limit)) for limit in limits), Fraction(0))
        raw = host.get(CAPACITY_KEYS.get(name, "")) if isinstance(host, dict) else None
        reading = host_floor(raw, name, floor) if isinstance(raw, dict) else {}
        left, held, bound = _room(name, reading)
        slack = disk_slack(reading) if name == "disk_gib" else Fraction(0)
        capacity = _number(reading.get("free" if name == "disk_gib" else "capacity"))
        state = _sum_state(name, total, left, budgets.cpu_budgets, bound, slack) if name in CAPACITY_KEYS else "n/a"
        rows.append({"resource": name, **({"runtime": runtime} if runtime else {}),
                     "budget_sum": float(total), "entries": len(limits), "capacity": capacity,
                     "research_floor": _number(reading.get("research_floor")), "held": held,
                     "left": None if left is None else float(left),  # float only once graded (hstack#5768)
                     "left_bound_text": bound_text(left) if bound and isinstance(left, Fraction) else None,
                     "state": state, "room_is_lower_bound": bound,  # held and left are then minimums, shown >=
                     "room_is_estimate": bool(slack) and left is not None})  # rounded GiB, no bytes: shown ~
    return rows


def host_floor(reading: Mapping[str, object], name: str, floor: Floor | None) -> Mapping[str, object]:
    """The capacity reading with the floor the reader's config declares, and what it leaves (of ``free`` for disk).

    The history is one file per host, but any checkout can append to it: a config with no ``research_floor``
    block recorded a 0 floor (QTP's, on 2026-12-04), and that measure passed the disk sum falsely. The floor is
    the host's config, so a declared one replaces whatever the measure stamped; an undeclared one keeps it.
    """
    if floor is None or not floor.declared or not reading:
        return reading
    value = float(getattr(floor, name))
    base = _number(reading.get("free" if name == "disk_gib" else "capacity"))
    left = None if base is None else float(Fraction(str(base)) - Fraction(str(value)))
    return {**reading, "research_floor": value, "left": left}


def _room(name: str, reading: Mapping[str, object]) -> tuple[Fraction | float | None, float | None, bool]:
    """(room, held GiB, lower bound?): the disk room; for CPUs the exact cores less the floor when both are recorded,
    never a ``left`` an older measure rounded (hstack#5768); else the recorded ``left``."""
    if name == "disk_gib":
        return disk_room(reading)
    left, cores, floor = (_number(reading.get(key)) for key in ("left", "capacity", "research_floor"))
    if name == "cpus" and cores is not None and floor is not None:
        return Fraction(str(cores)) - Fraction(str(floor)), None, False
    return left, None, False


def bound_text(room: Fraction) -> str:
    """A lower bound as ``>=`` its hundredths rounded DOWN from the exact room, never from a float (hstack#5768)."""
    cents = math.floor(room * 100)
    whole, part = divmod(abs(cents), 100)
    return f">={'-' if cents < 0 else ''}{whole}.{part:02d}".rstrip("0").rstrip(".")


def _host_names(lines: Sequence[Line], window: str) -> set[str]:
    """The host names of the window's measures; a measure with a missing or blank host is refused naming its time."""
    names: set[str] = set()
    for line in lines:
        host = line.get("host")
        if not isinstance(host, str) or not host.strip():
            raise ReportError(f"window {window}: the measure taken at {line.get('taken_at')!r} names no host "
                              f"(found {host!r}), so it cannot be compared with any host's capacity")
        names.add(host)
    return names


def build(lines: Sequence[Line], budgets: Budgets, window: str, now: datetime.datetime,
          floor: Floor | None = None) -> dict[str, object]:
    """The report document of the history ``lines`` (already cut to the window, oldest first); ``floor`` is the
    reader's config floor (:func:`host_floor`).

    A window holding the measures of more than one host, or a measure that names no host, is refused: one host's
    readings are never set against another's capacity, and a nameless measure cannot be placed on any host.
    """
    hosts = sorted(_host_names(lines, window))
    if len(hosts) > 1:
        raise ReportError(f"window {window} holds the measures of {len(hosts)} hosts: {', '.join(map(repr, hosts))}; "
                          "a report compares one host's readings with that host's capacity (keep one history per host)")
    found = collect(lines)
    rows = actors(found, budgets)
    stamp_ages(rows, now)
    newest = lines[-1] if lines else None
    latest_at = parse_time(newest.get("taken_at")) if newest is not None else None
    over = [{"actor": row["actor"], "resource": name} for row in rows
            for name in (row["over"] if isinstance(row["over"], list) else [])]
    return {
        "schema": SCHEMA, "window": window, "hours": window_hours(window), "samples": len(lines),
        "host": str(newest.get("host") or "") if newest is not None else "",
        "first_at": lines[0].get("taken_at") if lines else None,
        "latest_at": newest.get("taken_at") if newest is not None else None,
        "latest_age_hours": round((now - latest_at).total_seconds() / 3600, 2) if latest_at is not None else None,
        "cpu_budgets": budgets.cpu_budgets, "default_source": budgets.default.source,
        "actors": rows, "over": over, "totals": totals(newest, budgets, tuple(found), floor),
        "notes": [*budgets.notes, *(f"the newest measure read no {LABELS[name]} for any actor: {cause}"
                                     for name, cause in (unmeasured(newest) if newest is not None else {}).items()),
                  *attribution_notes(newest)],
    }


def attribution_notes(newest: Line | None) -> list[str]:
    """Why the newest measure read no RAM and CPUs for the no-agent actors, when its launchd job pids were unknown."""
    cause = attribution_unmeasured(newest) if newest is not None else ""
    return [f"the newest measure read no RAM GiB or CPUs for the no-agent actors: {cause}"] if cause else []


def used(row: Mapping[str, object], statistic: str = "peak") -> bool:
    """Whether the actor used anything: a reading above 0, at its window ``peak`` (the report) or its ``latest``
    (the board, which grades the newest measure). The measure gives every repo the layout declares its rows even
    when idle (a measured 0), and an idle actor with no budget is not worth naming. Tokens a Codex or Grok session
    logged count as use even while their AI percent reads unmeasured (hstack#5655)."""
    if row.get("latest_tokens" if statistic == "latest" else "window_tokens") is True:
        return True
    cells = row["resources"]
    assert isinstance(cells, dict)
    return any(isinstance(cell[statistic], int | float) and cell[statistic] > 0 for cell in cells.values())


def unbudgeted(rows: Sequence[Mapping[str, object]]) -> list[str]:
    """The agent and repo actors that used something in the window and that no entry and no ``default`` budgets."""
    return [str(row["actor"]) for row in rows
            if row["kind"] in BUDGETED_KINDS and row["budget_source"] == GENERIC_SOURCE and used(row)]


def _shown(value: object) -> str:
    number = _number(value)
    return "-" if number is None else f"{round(number, 2):g}"


def _when(value: object, zone: datetime.tzinfo) -> str:
    when = parse_time(value)
    return "-" if when is None else when.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")


def _table(headers: Sequence[str], lines: Sequence[Sequence[str]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    return out + ["| " + " | ".join(line) + " |" for line in lines]


def _cell_line(actor: str, name: str, found: Mapping[str, object]) -> list[str]:
    latest = (">=" if found["latest_partial"] else "") + _shown(found["latest"]) + note_text(found)
    state = str(found["state"]) + (", peak over" if found["peak_over"] and not found["over"] else "")
    return [actor, LABELS[name], _shown(found["budget"]), latest, _shown(found["peak"]), _shown(found["p90"]),
            f"{found['over_samples']}/{found['samples']}", state]


def actor_lines(rows: Sequence[Mapping[str, object]], show_all: bool) -> list[str]:
    """One line per actor x resource that has a budget, or a peak that does not print as 0 in the window."""
    lines: list[list[str]] = []
    for row in rows:
        cells = row["resources"]
        if not isinstance(cells, dict) or not (show_all or row["kind"] in BUDGETED_KINDS):
            continue
        for name in RESOURCES:
            found = cells[name]
            if found["budget"] is not None or _shown(found["peak"]) not in ("-", "0"):
                lines.append(_cell_line(str(row["actor"]), name, found))
    return _table(("actor", "resource", "budget", "latest", "peak", "p90", "over/n", "state"), lines)


def totals_lines(rows: Sequence[Mapping[str, object]]) -> list[str]:
    def least(row: Mapping[str, object], key: str) -> str:  # a lower bound reads >=, left from its exact room
        text = row.get("left_bound_text") if key == "left" else None
        prefix = ">=" if row.get("room_is_lower_bound") and row.get(key) is not None else ""
        prefix = "~" if key == "left" and row.get("room_is_estimate") else prefix  # rounded GiB, no bytes (#5768)
        return text if isinstance(text, str) else prefix + _shown(row.get(key))

    lines = [[LABELS[str(row["resource"])] + (f" ({row['runtime']})" if row.get("runtime") else ""),
              _shown(row["budget_sum"]), str(row["entries"]), _shown(row["capacity"]),
              least(row, "held"), _shown(row["research_floor"]), least(row, "left"), str(row["state"])]
             for row in rows]
    return _table(("resource", "budget sum", "entries", "capacity", "held", "research floor", "left", "sum vs left"),
                  lines)


def _footer(document: Mapping[str, object], rows: Sequence[Mapping[str, object]], show_all: bool) -> list[str]:
    over, notes = document["over"], document["notes"]
    assert isinstance(over, list) and isinstance(notes, list)
    named = ", ".join(f"{found['actor']} {LABELS[found['resource']]}" for found in over)
    lines = [f"- OVER now: {len(over)} cell(s){': ' + named if over else ''}"]
    bare = unbudgeted(rows)
    if bare:
        lines.append(f"- no budget entry and no `default` ({GENERIC_SOURCE}) for {len(bare)} actor(s): "
                     f"{', '.join(bare[:8])}{', ...' if len(bare) > 8 else ''}")
    lines += [f"- {row['actor']}: {row['note']}" for row in rows if row["note"] and row["budgeted"]]
    hidden = sum(1 for row in rows if row["kind"] not in BUDGETED_KINDS)
    if hidden and not show_all:
        lines.append(f"- {hidden} job, other and measure row(s) have no budget schema yet and are not listed "
                     "(--all lists their readings)")
    return lines + [f"- {note}" for note in notes]


def render(document: Mapping[str, object], zone: datetime.tzinfo, show_all: bool = False) -> str:
    """The text report: the actor x resource table, the budget sums against the host, then one line per note."""
    rows, sums = document["actors"], document["totals"]
    assert isinstance(rows, list) and isinstance(sums, list)
    age = document["latest_age_hours"]
    head = (f"actor budgets on {document['host'] or 'this host'}, window {document['window']}: "
            f"{document['samples']} measure(s), {_when(document['first_at'], zone)} to "
            f"{_when(document['latest_at'], zone)}"
            + (f" (the newest is {age} h old)" if age is not None else ""))
    legend = ("latest is the newest measure of the window; over/n counts the readings above the budget; "
              f"CPU budgets are {document['cpu_budgets']}")
    return "\n".join([head, legend, "", *actor_lines(rows, show_all), "", *totals_lines(sums), "",
                      *_footer(document, rows, show_all)])
