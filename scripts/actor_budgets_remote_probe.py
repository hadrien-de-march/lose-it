"""One read-only reading of a remote CI host, as a measure document ``actor_budgets_history.compact`` accepts.

The model is the research brain's box facts (QTP ``chain/remote/<host>.facts.json``): ONE ssh call per host, which
only reads (``nproc``, ``/proc/meminfo``, ``df``, ``systemctl show``, ``du``), stamped with the Mac time it was
taken; a host that does not answer is an error naming it, never a reading of 0, and the board refuses a reading
past its age. What it adds is the per-actor split the Mac measure makes:

* actors: each running ``actions.runner.*`` systemd unit (the units the pool's provisioning installs), charged to
  the layout repo its unit name ends with (``actions.runner.<owner>-<Repo>.<runner>.service``), under no agent
  (runtime ``none``); runners of one repo on one host sum into its row. A unit whose repo the layout does not know
  keeps the unit's own owner-repo text as its name, so it is shown and never budgeted by accident;
* RAM: the ``anon`` bytes of the unit's cgroup ``memory.stat`` (its processes' own memory; the page cache its
  ``MemoryCurrent`` also counts is reclaimable, so it is left out); CPUs: its ``CPUUsageNSec`` growth over
  :data:`SAMPLE_SECONDS` divided by the elapsed time; disk: ``du -skx`` of its ``WorkingDirectory`` (the runner and
  its ``_work`` tree), bounded by :data:`DU_SECONDS`. A path that a running job removed during the walk
  (:data:`VANISHED`) holds nothing, so a total that names no other fault stands;
* ``other processes``: what the host uses beyond its runners (Docker job containers, system services), RAM only;
* totals: the cores (and how many the whole box had in use over the sample), the RAM and the root file system, with no
  research floor (none is reserved on a CI box).

A reading the host could not give is ``null`` with its cause, never 0. Nothing here writes on the host.
"""
from __future__ import annotations

import datetime
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence

SCHEMA = 1
SAMPLE_SECONDS = 5
DU_SECONDS = 60
GIB = 1024 ** 3
KIB = 1024
SSH_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=10")
UNIT = re.compile(r"^actions\.runner\.(?P<repo>[^.]+)\.(?P<runner>.+)\.service$")
OTHER = "other processes"
#: What GNU ``du`` says of a path that was gone when it came to it; it goes on, ends with its total, and exits 1. Never
#: its ``fts_read failed``, after which the walk stopped short.
VANISHED = "^du: cannot \\(access\\|read directory\\) .*: No such file or directory$"
#: The shell the host runs, read-only. Each line is ``<tag>\t<fields...>``; ``end`` proves the reading finished.
PROBE = f"""set -u
printf 'nproc\\t%s\\n' "$(nproc)"
printf 'mem\\t%s\\t%s\\n' "$(awk '/^MemTotal:/{{print $2}}' /proc/meminfo)" \\
  "$(awk '/^MemAvailable:/{{print $2}}' /proc/meminfo)"
df -kP / | awk 'NR==2{{printf "df\\t%s\\t%s\\t%s\\n", $2, $3, $4}}'
inventory=$(systemctl list-units --type=service --state=running --no-legend --plain 'actions.runner.*') || exit $?
units=$(printf '%s\\n' "$inventory" | awk '{{print $1}}') || exit $?
diagnostic=$(mktemp) || exit $?
trap 'rm -f -- "$diagnostic" || exit 1' EXIT
# got <unit> <step> <cmd...>: $val is the output, or empty with an `err` line naming unit, step and cause
got() {{
  gu=$1; gs=$2; shift 2
  val=$("$@" 2>"$diagnostic"); grc=$?
  if [ "$grc" -ne 0 ]; then  # the cause is the stderr of THIS failed read, never of a second invocation
    why=$(tr '\\t\\r\\n' '   ' <"$diagnostic") || exit $?
    why=${{why:-no diagnostic}}
    printf 'err\\t%s\\t%s\\texit %s: %s\\n' "$gu" "$gs" "$grc" "$why"
    val=
  fi
}}
awk '/^cpu /{{busy=$2+$3+$4+$7+$8; printf "stat0\\t%.0f\\t%.0f\\n", busy, busy+$5+$6+$9}}' /proc/stat
t0=$(date +%s%N)
for u in $units; do
  got "$u" cpu0 systemctl show -p CPUUsageNSec --value "$u"; printf 'cpu0\\t%s\\t%s\\n' "$u" "$val"
done
sleep {SAMPLE_SECONDS}
t1=$(date +%s%N)
awk '/^cpu /{{busy=$2+$3+$4+$7+$8; printf "stat1\\t%.0f\\t%.0f\\n", busy, busy+$5+$6+$9}}' /proc/stat
for u in $units; do
  got "$u" cpu1 systemctl show -p CPUUsageNSec --value "$u"; printf 'cpu1\\t%s\\t%s\\n' "$u" "$val"
done
printf 'elapsed\\t%s\\n' "$((t1 - t0))"
for u in $units; do
  got "$u" WorkingDirectory systemctl show -p WorkingDirectory --value "$u"; dir=$val
  got "$u" ControlGroup systemctl show -p ControlGroup --value "$u"; group=$val
  anon=
  if [ -n "$group" ]; then got "$u" memory.stat awk '/^anon /{{print $2}}' "/sys/fs/cgroup$group/memory.stat"; anon=$val
  elif [ "$grc" -eq 0 ]; then printf 'err\\t%s\\tmemory.stat\\tno ControlGroup, so no cgroup to read\\n' "$u"; fi
  out=$(LC_ALL=C timeout {DU_SECONDS} du -skx -- "$dir" 2>"$diagnostic"); rc=$?
  value=${{out%%[[:space:]]*}}
  if [ "$rc" -eq 1 ] && [ -n "$value" ] && [ -s "$diagnostic" ]; then
    grep -qv '{VANISHED}' "$diagnostic"; other=$?  # 1: every line was read and names a removed path
    if [ "$other" -eq 1 ]; then rc=0
    elif [ "$other" -gt 1 ]; then
      printf 'grep exit %s: the lines of du were not checked\\n' "$other" >>"$diagnostic"
    fi
  fi
  if [ "$rc" -ne 0 ]; then value=$(tr '\\t\\r\\n' '   ' <"$diagnostic"); fi
  printf 'unit\\t%s\\t%s\\t%s\\t%s\\t%s\\n' "$u" "$anon" "$dir" "$value" "$rc"
done
printf 'end\\n'
"""
Runner = Callable[[Sequence[str], str, float], subprocess.CompletedProcess[str]]


class ProbeError(Exception):
    """The host gave no usable reading; the message names the host and what failed."""


def ssh_runner(argv: Sequence[str], script: str, seconds: float) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` with ``script`` on its stdin, bounded by ``seconds`` (TimeoutExpired propagates)."""
    return subprocess.run(list(argv), input=script, capture_output=True, text=True, timeout=seconds, check=False)


def read_host(name: str, target: str, seconds: float, runner: Runner = ssh_runner) -> str:
    """The probe's output from host ``name`` (ssh ``target``); a timeout, a failed ssh or a cut output raises."""
    argv = ["ssh", *SSH_OPTIONS, target, "sh", "-s"]
    try:
        done = runner(argv, PROBE, seconds)
    except subprocess.TimeoutExpired as exc:
        raise ProbeError(f"{name} ({target}): the read-only reading did not finish within {seconds:g} s") from exc
    except OSError as exc:
        raise ProbeError(f"{name} ({target}): ssh could not start: {exc}") from exc
    if done.returncode != 0 or not done.stdout.rstrip().endswith("end"):
        tail = (done.stderr.strip().splitlines() or ["no stderr"])[-1]
        raise ProbeError(f"{name} ({target}): ssh exited {done.returncode} before the reading ended: {tail}")
    return done.stdout


def _int(text: str) -> int | None:
    return int(text) if text.strip().isdigit() else None


def _fields(text: str) -> dict[str, list[list[str]]]:
    tagged: dict[str, list[list[str]]] = {}
    for line in text.splitlines():
        tag, *rest = line.split("\t")
        tagged.setdefault(tag, []).append(rest)
    return tagged


def disk_errors(text: str) -> list[str]:
    """One line per runner whose ``du`` did not finish: its unit, directory and cause (124 is the timeout)."""
    errors = []
    for row in _fields(text).get("unit", []):
        if len(row) != 5:
            continue
        unit, _anon, directory, kib, status = row
        if status != "0" or _int(kib) is None:
            if status == "0":
                cause = f"invalid size {kib!r}"
            else:  # on a failed du the size field carries its diagnostic (Permission denied, No such file...)
                cause = ("timed out" if status == "124" else f"exit {status}") + (f": {kib}" if kib else "")
            errors.append(f"{unit}: du for {directory!r}: {cause}")
    return errors


def read_errors(text: str) -> list[str]:
    """One line per per-unit read that failed (``systemctl show``, the cgroup ``memory.stat``): unit, step, cause."""
    return [f"{row[0]}: {row[1]} read failed: {row[2].strip() or 'no diagnostic'}"
            for row in _fields(text).get("err", []) if len(row) == 3]


def incomplete(text: str) -> list[str]:
    """Every cause that left part of the reading null: the failed per-unit reads, then the ``du`` errors."""
    return [*read_errors(text), *disk_errors(text)]


def _one(tagged: Mapping[str, list[list[str]]], tag: str, size: int, name: str) -> list[int]:
    rows = tagged.get(tag) or [[]]
    values = [_int(value) for value in rows[0]]
    if len(values) != size or any(value is None for value in values):
        raise ProbeError(f"{name}: the `{tag}` reading is malformed: {rows[0]!r}")
    return [value for value in values if value is not None]


def repo_of(unit_repo: str, resolve: Callable[[str], str | None]) -> str:
    """The layout name of a unit's ``<owner>-<Repo>`` text: its longest dash suffix the layout knows, else the text
    itself, lower case (the owner may hold dashes, so ``hadrien-de-march-hstack`` is tried from each dash)."""
    parts = unit_repo.split("-")
    for start in range(len(parts)):
        found = resolve("-".join(parts[start:]))
        if found is not None:
            return found
    return unit_repo.lower()


def _cpus(tagged: Mapping[str, list[list[str]]], unit: str, elapsed: int | None) -> float | None:
    first = {row[0]: _int(row[1]) for row in tagged.get("cpu0", []) if len(row) == 2}
    last = {row[0]: _int(row[1]) for row in tagged.get("cpu1", []) if len(row) == 2}
    start, end = first.get(unit), last.get(unit)
    if start is None or end is None or not elapsed or end < start:
        return None
    return round((end - start) / elapsed, 3)


def _units(tagged: Mapping[str, list[list[str]]], resolve: Callable[[str], str | None],
           elapsed: int | None) -> dict[str, dict[str, float | int | None]]:
    """repo -> summed ``ram_bytes``, ``cpus`` and ``disk_bytes`` of its runners; a part one runner lacks is None."""
    repos: dict[str, dict[str, float | int | None]] = {}
    for row in tagged.get("unit", []):
        match = UNIT.match(row[0]) if len(row) == 5 else None
        if match is None:
            continue
        ram, kib, rc = _int(row[1]), _int(row[3]), _int(row[4])
        parts = {"ram_bytes": ram, "cpus": _cpus(tagged, row[0], elapsed),
                 "disk_bytes": kib * KIB if kib is not None and rc == 0 else None}
        held = repos.setdefault(repo_of(match.group("repo"), resolve), {"ram_bytes": 0, "cpus": 0.0, "disk_bytes": 0})
        for key, value in parts.items():
            old = held[key]
            held[key] = None if value is None or old is None else old + value
    return repos


def _row(repo: str, parts: Mapping[str, float | int | None]) -> dict[str, object]:
    ram, disk = parts["ram_bytes"], parts["disk_bytes"]
    sized = {"status": "measured", "private_bytes": int(disk), "net_status": "unmeasured"} if disk is not None else {
        "status": "unmeasured", "net_status": "unmeasured"}
    return {"actor": f"{repo} (no agent)", "kind": "repo", "repo": repo, "runtime": "none", "label": "",
            "ai": {"status": "unmeasured"}, "ram_gib": None if ram is None else round(ram / GIB, 3),
            "cpus": parts["cpus"], "disk": sized}


def _busy_cpus(tagged: Mapping[str, list[list[str]]], name: str, cores: int) -> dict[str, float]:
    """``used``, the cores in use over the sample window; empty when the counters are absent or did not move, so
    the reading is missing and never 0. Idle, I/O wait and the time stolen by the hypervisor are not use."""
    if not tagged.get("stat0") or not tagged.get("stat1"):
        return {}
    (busy0, all0), (busy1, all1) = _one(tagged, "stat0", 2, name), _one(tagged, "stat1", 2, name)
    if all1 <= all0 or busy1 < busy0:
        return {}
    return {"used": round(cores * (busy1 - busy0) / (all1 - all0), 2)}


def _totals(tagged: Mapping[str, list[list[str]]], name: str, held: int | None) -> dict[str, object]:
    (cores,) = _one(tagged, "nproc", 1, name)
    total_kib, available_kib = _one(tagged, "mem", 2, name)
    size_kib, _used_kib, free_kib = _one(tagged, "df", 3, name)
    ram_total, ram_used = total_kib * KIB / GIB, (total_kib - available_kib) * KIB / GIB
    disk: dict[str, object] = {"capacity": round(size_kib * KIB / GIB, 1), "free": round(free_kib * KIB / GIB, 1),
                               "free_bytes": free_kib * KIB, "research_floor": 0.0,
                               "status": "measured" if held is not None else "unmeasured"}
    if held is not None:
        disk.update({"used": round(held / GIB, 1), "used_bytes": held,
                     "left": round((free_kib * KIB) / GIB, 1)})
    return {"cpus": {"capacity": cores, "research_floor": 0.0, "left": float(cores),
                     **_busy_cpus(tagged, name, cores)},
            "ram_gib": {"capacity": round(ram_total, 1), "research_floor": 0.0, "left": round(ram_total, 1),
                        "used": round(ram_used, 1)},
            "disk_gib": disk}


def document(name: str, text: str, taken_at: datetime.datetime,
             resolve: Callable[[str], str | None]) -> dict[str, object]:
    """The measure document of host ``name`` from the probe's ``text``; a malformed reading raises naming it."""
    tagged = _fields(text)
    elapsed = (_one(tagged, "elapsed", 1, name)[0] if tagged.get("elapsed") else None)
    repos = _units(tagged, resolve, elapsed)
    rows = [_row(repo, parts) for repo, parts in sorted(repos.items())]
    disks = [parts["disk_bytes"] for parts in repos.values()]
    held = None if any(size is None for size in disks) else int(sum(size for size in disks if size is not None))
    totals = _totals(tagged, name, held)
    ram = totals["ram_gib"]
    runners = [parts["ram_bytes"] for parts in repos.values()]
    rest = None
    if isinstance(ram, dict) and all(size is not None for size in runners):
        rest = round(max(0.0, float(ram["used"]) - sum(float(size or 0) for size in runners) / GIB), 3)
    rows.append({"actor": OTHER, "kind": "other", "repo": "", "runtime": "", "label": OTHER,
                 "ai": {"status": "unmeasured"}, "ram_gib": rest, "cpus": None,
                 "disk": {"status": "unmeasured", "net_status": "unmeasured"}})
    return {"schema": SCHEMA, "taken_at": taken_at.isoformat(timespec="seconds"), "host": name, "ai_hours": None,
            "disk_window": None, "totals": totals, "actors": rows}
