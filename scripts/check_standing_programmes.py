#!/usr/bin/env python3
"""``scripts/check_standing_programmes.py``: an operator-ruled plan never stalls with nothing in flight.

OPERATOR RULING 2026-11-14 ~12:58 Paris: a ruled seven-PR plan stalled for 11 h after its first PR. The rule ("Ruled
programmes never stall", canonical rules block): an open programme has an agent or a PR in flight until its plan is
done. The header format, the in-flight sources and the rows' states are ``docs/standing-programmes.md``.

Plan files are the ``standing_programmes.plan_globs`` of the BASE branch's ``.hstack.yaml`` (default
``["docs/plans/*.md"]``), read from that base ref too (hstack#5218); ``--working-tree`` grades the checkout's plan
files instead. An OPEN programme with a ``todo`` or ``building`` row FAILs (STALLED) unless something is in flight:
a planned PR ``open`` on GitHub, an OPEN PR whose body carries ``Programme: <id>``, an ``in_flight`` stamp younger
than the TTL (6 h), or an ``operational`` row with fresh ``evidence``. A ``deferred`` row is no stall while its
trigger is unmet. A ``todo``/``building`` row that a MERGED PR names with ``Programme: <id>/<row>``, not written since
that merge, is built: a WARN ``plan row stale``, never a stall (``standing_programmes_reader.py``). ``--offline``
validates the headers only; ``--open-prs``/``--open-prs-file`` and ``--merged-prs-file`` inject the listings instead of
asking ``gh`` (merged PRs are read from ``gh`` only when the open PRs are). A plan's ``owner``:
``standing_programmes_owner.py``.

Exit 0 ok, 1 findings (a stall, a bad field, a false ``open`` claim), 2 unreadable input.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import standing_programmes_reader
from standing_programmes_owner import HstackListing, OwnerPolicy, lister, owner_policy, owner_review
from standing_programmes_prs import (
    CONFIG,
    FUTURE_SKEW,
    Evidence,
    EvidenceReader,
    Unreadable,
    base_config_text,
    deferral_lines,
    fetch_open_prs,
    load_listing,
    malformed_lines,
    naming,
    operational_lines,
    parse_evidence,
    ref_texts,
    yaml_load,
)
from standing_programmes_prs import HeaderError as HeaderError  # re-exported: consumers import it from here
from standing_programmes_prs import plan_globs as plan_globs  # re-exported, as above
from standing_programmes_reader import MERGED_HELP, evidence_commands, evidence_reader, merged_listing, merged_unbuilt

EXIT_OK, EXIT_FINDINGS, EXIT_UNREADABLE, DEFAULT_TTL_HOURS = 0, 1, 2, 6.0
STATUSES = ("open", "done", "paused-by-operator")
PR_STATES = ("todo", "building", "open", "merged", "dropped", "deferred", "operational")
UNBUILT = frozenset({"todo", "building"})
PROGRAMME_REQUIRED = frozenset({"id", "ruling", "ruled", "status", "prs"})
PROGRAMME_OPTIONAL = frozenset({"in_flight", "paused", "owner", "hstack_rows"})
PR_REQUIRED = frozenset({"id", "title", "state"})
PR_OPTIONAL = frozenset({"pr", "until", "ruling", "evidence"})
IN_FLIGHT_KEYS = frozenset({"agent", "at"})
_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
PREFIX = "check_standing_programmes:"
LEVELS = ("FAIL", "WARN", "NOHEADER", "MALFORMED", "OK")


@dataclass(frozen=True)
class PlannedPr:
    """One PR of a plan."""

    key: str
    title: str
    state: str
    number: int | None
    until: object = None
    evidence: Evidence | None = None


@dataclass(frozen=True)
class Programme:
    """The validated ``programme`` header of one plan file."""

    ident: str
    status: str
    prs: tuple[PlannedPr, ...]
    in_flight_agent: str | None = None
    in_flight_at: datetime | None = None


def plan_files(repo_root: Path, globs: Sequence[str]) -> list[Path]:
    """Every regular file under ``repo_root`` matched by one of ``globs``, sorted, each once."""
    found = {path for pattern in globs for path in repo_root.glob(pattern) if path.is_file()}
    return sorted(found)


def plan_texts(repo_root: Path, globs: Sequence[str], ref: str | None) -> list[tuple[str, str]]:
    """(repo-relative path, text) of every plan file: from ``ref`` (the base), or the worktree when ``None``."""
    if ref is not None:
        return ref_texts(repo_root, ref, globs)
    texts = []
    for path in plan_files(repo_root, globs):
        rel = path.relative_to(repo_root).as_posix()
        try:
            texts.append((rel, path.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError) as exc:
            raise Unreadable(f"{rel}: cannot read: {exc}") from exc
    return texts


def front_matter(text: str, source: str) -> str | None:
    """The YAML between a leading ``---`` line and the next ``---`` line; ``None`` when the file opens without one."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "\n".join(lines[1:index])
    raise Unreadable(f"{source}: the front matter opened on line 1 never closes with a '---' line")


def _keys(where: str, value: object, required: frozenset[str], optional: frozenset[str]) -> dict[object, object]:
    if not isinstance(value, dict):
        raise HeaderError(f"{where} must be a mapping, got {type(value).__name__}")
    missing, unknown = sorted(required - set(value)), sorted(set(map(str, value)) - required - optional)
    if missing or unknown:
        raise HeaderError(f"{where}: missing {missing}, unknown {unknown}" if missing
                          else f"{where}: unknown {unknown}")
    return value


def _text(where: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HeaderError(f"{where} must be a non-empty string, got {value!r}")
    return value


def _choice(where: str, value: object, allowed: Sequence[str]) -> str:
    if value not in allowed:
        raise HeaderError(f"{where} must be one of {list(allowed)}, got {value!r}")
    return str(value)


def _instant(where: str, value: object) -> datetime:
    parsed = value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            parsed = None
    if not isinstance(parsed, datetime) or parsed.tzinfo is None:
        raise HeaderError(f"{where} must be an ISO date-time with a UTC offset, got {value!r}")
    return parsed


def parse_pr(where: str, value: object) -> PlannedPr:
    """One ``prs[i]`` entry; ``pr`` (a positive number) is required in state ``open`` or ``merged``."""
    entry = _keys(where, value, PR_REQUIRED, PR_OPTIONAL)
    key = entry["id"]
    if isinstance(key, bool) or not isinstance(key, (int, str)) or not str(key).strip():
        raise HeaderError(f"{where}.id must be a number or a non-empty string, got {key!r}")
    state = _choice(f"{where}.state", entry["state"], PR_STATES)
    number = entry.get("pr")
    if number is not None and (isinstance(number, bool) or not isinstance(number, int) or number < 1):
        raise HeaderError(f"{where}.pr must be a positive PR number, got {number!r}")
    if number is None and state in ("open", "merged"):
        raise HeaderError(f"{where}.pr is required in state {state!r}")
    if state != "deferred" and {"until", "ruling"} & set(entry):
        raise HeaderError(f"{where}: until and ruling belong to state 'deferred', not {state!r}")
    missing = [name for name in ("until", "ruling") if state == "deferred"  # `until: 0` is supplied, not missing
               and (entry.get(name) is None or not str(entry.get(name)).strip())]
    if missing:
        raise HeaderError(f"{where} (id {key!r}) is deferred without {missing}: until names its trigger, ruling "
                          "the DECIDED comment")
    if state == "deferred":
        _text(f"{where} (id {key!r}).ruling (the DECIDED comment)", entry["ruling"])
    evidence = parse_evidence(f"{where} (id {key!r})", state, entry.get("evidence"))
    return PlannedPr(str(key), _text(f"{where}.title", entry["title"]), state, number, entry.get("until"), evidence)


def _prs(value: object) -> tuple[PlannedPr, ...]:
    if not isinstance(value, list) or not value:
        raise HeaderError("programme.prs must be a non-empty list")
    prs = tuple(parse_pr(f"programme.prs[{index}]", item) for index, item in enumerate(value))
    keys = [pr.key for pr in prs]
    duplicated = sorted({key for key in keys if keys.count(key) > 1})
    if duplicated:
        raise HeaderError(f"programme.prs: id declared twice: {duplicated}")
    return prs


def _check_status(status: str, block: dict[object, object], prs: Sequence[PlannedPr]) -> None:
    if status == "paused-by-operator":
        _text("programme.paused (the operator ruling that paused it)", block.get("paused"))
    elif "paused" in block:
        raise HeaderError(f"programme.paused is set but status is {status!r}")
    unfinished = [f"{pr.key}={pr.state}" for pr in prs if pr.state in UNBUILT | {"open", "deferred", "operational"}]
    if status == "done" and unfinished:
        raise HeaderError(f"programme.status is 'done' but PR(s) are not merged or dropped: {unfinished}")


def parse_programme(header: object) -> Programme | None:
    """The validated header, or ``None`` when the front matter carries no ``programme`` key."""
    if not isinstance(header, dict) or "programme" not in header:
        return None
    block = _keys("programme", header["programme"], PROGRAMME_REQUIRED, PROGRAMME_OPTIONAL)
    ident = _text("programme.id", block["id"])
    if not _ID.fullmatch(ident):
        raise HeaderError(f"programme.id must match {_ID.pattern}, got {ident!r}")
    _text("programme.ruling", block["ruling"])
    ruled = block["ruled"]
    if not isinstance(ruled, date) and not (isinstance(ruled, str) and _iso_date(ruled)):
        raise HeaderError(f"programme.ruled must be an ISO date (YYYY-MM-DD), got {ruled!r}")
    status = _choice("programme.status", block["status"], STATUSES)
    prs = _prs(block["prs"])
    _check_status(status, block, prs)
    if "in_flight" not in block:
        return Programme(ident, status, prs)
    flight = _keys("programme.in_flight", block["in_flight"], IN_FLIGHT_KEYS, frozenset())
    return Programme(ident, status, prs, _text("programme.in_flight.agent", flight["agent"]),
                     _instant("programme.in_flight.at", flight["at"]))


def _iso_date(value: str) -> bool:
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return len(value) == 10


def grade(programme: Programme, open_prs: Mapping[int, str], now: datetime, ttl: timedelta,
          read: EvidenceReader | None = None, merged: Mapping[int, str] | None = None) -> list[tuple[str, str]]:
    """(level, reason) lines for one open programme: FAIL on a stall or a false ``open`` claim, else OK or WARN.
    ``read`` measures the ``operational`` rows' evidence; without it none counts as in flight. ``merged`` (the
    merged PRs' bodies; ``None``: not read) marks a row a merged PR names as built (a stale-row WARN).

    A programme that is not open is not graded for a stall, but its deferred triggers still are."""
    found: list[tuple[str, str]] = []
    held = [(pr.key, pr.until) for pr in programme.prs if pr.state == "deferred"]
    waiting = deferral_lines(held, now, found)
    if programme.status != "open":
        return _naming_waiting(found or [("OK", f"status {programme.status}: not graded")], waiting)
    declared = [pr for pr in programme.prs if pr.state == "open"]
    live = [pr for pr in declared if pr.number in open_prs]
    for pr in declared:
        if pr.number not in open_prs:
            found.append(("FAIL", f"PR {pr.key} (#{pr.number}) is declared open but is not open on GitHub: "
                                  "record it merged or dropped"))
    fresh, flight = _flight(programme, now, ttl, found)
    counted, stale = _counted(programme, open_prs, live, read, now, found)
    built = merged_unbuilt(programme.ident, [(pr.key, pr.state) for pr in programme.prs], merged, found)
    unbuilt = [pr for pr in programme.prs if pr.state in UNBUILT | {"operational"} and pr.key not in built]
    if unbuilt and not counted and not fresh:
        nxt = unbuilt[0]
        found.append(("FAIL", f"STALLED: {len(unbuilt)} planned PR(s) unbuilt, next is {nxt.key} ({nxt.title!r}), "
                              f"and nothing is in flight: no planned PR is open on GitHub and no open PR has "
                              f"the line 'Programme: {programme.ident}' in its body, {flight}{stale}. "
                              "Launch the next PR's builder now and record it in programme.in_flight"))
    elif not unbuilt and not declared and not counted and not held and not built:
        found.append(("WARN", "every planned PR is merged or dropped: set programme.status to done"))
    elif not found:
        found.append(("OK", f"in flight: {', '.join(counted) or flight}"))
    return _naming_waiting(found, waiting)


def _counted(programme: Programme, open_prs: Mapping[int, str], live: Sequence[PlannedPr], read: EvidenceReader | None,
             now: datetime, found: list[tuple[str, str]]) -> tuple[list[str], str]:
    """(what keeps the programme in flight: open planned PRs, marked PRs, fresh operational rows; the stale note)."""
    counted = [f"#{pr.number}" for pr in live]
    counted += [f"#{n} (its body names the programme)" for n in naming(open_prs, programme.ident)
                if f"#{n}" not in counted]
    running, stale = operational_lines([(pr.key, pr.evidence) for pr in programme.prs if pr.evidence is not None],
                                       read, now, found)
    return counted + running, stale


def _naming_waiting(found: list[tuple[str, str]], waiting: str) -> list[tuple[str, str]]:
    """``found`` with the waiting deferred rows named on its first line, whatever that line's level."""
    if waiting:
        level, reason = found[0]
        found[0] = (level, f"{reason}{waiting}")
    return found


def _flight(programme: Programme, now: datetime, ttl: timedelta, found: list[tuple[str, str]]) -> tuple[bool, str]:
    at = programme.in_flight_at
    if at is None:
        return False, "no in_flight declaration"
    if at > now + FUTURE_SKEW:
        found.append(("FAIL", f"programme.in_flight.at {at.isoformat()} is in the future"))
        return False, "an in_flight declaration from the future"
    age_hours = (now - at).total_seconds() / 3600
    label = f"in_flight {programme.in_flight_agent!r} stamped {age_hours:.1f} h ago"
    if now - at > ttl:
        return False, f"{label}, older than the {ttl.total_seconds() / 3600:g} h TTL"
    return True, label


def check_file(rel: str, text: str, open_prs: Mapping[int, str] | None, now: datetime, ttl: timedelta,
               read: EvidenceReader | None = None, owners: OwnerPolicy = OwnerPolicy(),
               hstack: HstackListing | None = None, merged: Mapping[int, str] | None = None) -> list[tuple[str, str]]:
    """Lines for one plan file's text; ``open_prs`` ``None`` validates the header only (offline)."""
    yaml_text = front_matter(text, rel)
    header = yaml_load(yaml_text, f"{rel} header") if yaml_text is not None else None
    try:
        programme = parse_programme(header)
    except HeaderError as exc:
        return [("FAIL", f"{rel}: bad header field: {exc}")]
    if programme is None:
        return [("NOHEADER", f"{rel}: no programme header, so it cannot be checked (docs/standing-programmes.md)")]
    graded = ([("OK", f"header valid ({programme.status}); stall not graded offline")] if open_prs is None
              else grade(programme, open_prs, now, ttl, read, merged))
    return [(level, f"{rel}:{programme.ident}: {reason}")
            for level, reason in owner_review(header, programme, rel, graded, owners, hstack)]


def run(repo_root: Path, config_text: str, config_source: str, open_prs: Mapping[int, str] | None,
        now: datetime, ttl: timedelta, *, plans_ref: str | None,
        hstack_prs: Mapping[int, str] | None = None, merged: Mapping[int, str] | None = None) -> tuple[int, list[str]]:
    """Check every plan file at ``plans_ref`` (``None``: the worktree); (exit code, report lines)."""
    try:
        globs, owners = plan_globs(config_text, config_source), owner_policy(config_text, config_source)
        hstack = lister(repo_root, owners, hstack_prs) if open_prs is not None else None
        read = evidence_reader(repo_root, plans_ref, evidence_commands(config_text, config_source), now)
        lines = [line for rel, text in plan_texts(repo_root, globs, plans_ref)
                 for line in check_file(rel, text, open_prs, now, ttl, read, owners, hstack,
                                        standing_programmes_reader.unrecorded(merged, repo_root, plans_ref, globs,
                                                                              rel, text))]
        lines += malformed_lines(open_prs or {})
    except Unreadable as exc:
        return EXIT_UNREADABLE, [f"{PREFIX} UNREADABLE {exc}"]
    counts = {level: sum(found == level for found, _ in lines) for level in LEVELS}
    report = [f"{PREFIX} {level} {reason}" for level, reason in lines]
    report.append(f"{PREFIX} {len(lines)} line(s) over plan globs {list(globs)} at {plans_ref or 'the worktree'}; "
                  + ", ".join(f"{count} {level}" for level, count in counts.items()))
    return (EXIT_FINDINGS if counts["FAIL"] else EXIT_OK), report


def _open_prs_arg(value: str) -> dict[int, str]:
    try:
        return {int(item): "" for item in value.split(",") if item.strip()}
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"--open-prs takes comma-separated PR numbers, got {value!r}") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="repository to check (default: cwd)")
    parser.add_argument("--base-ref", default="origin/main",
                        help="git ref whose .hstack.yaml names the plan globs and whose plan files are graded")
    parser.add_argument("--working-tree", action="store_true",
                        help="grade the checkout's plan files, not the base ref's (a PR that edits a header)")
    parser.add_argument("--config", type=Path, help="read the knob from this file instead of the base branch")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--offline", action="store_true", help="validate headers only; never call gh")
    source.add_argument("--open-prs", type=_open_prs_arg, help="comma-separated open PR numbers instead of gh")
    source.add_argument("--open-prs-file", type=Path, help="a saved 'gh pr list --json number,body' instead of gh")
    parser.add_argument("--merged-prs-file", type=Path, help=MERGED_HELP)
    parser.add_argument("--hstack-open-prs-file", type=Path, help="the other repository's saved PR listing, as above")
    parser.add_argument("--ttl-hours", type=float, default=DEFAULT_TTL_HOURS, help="in_flight freshness (default 6)")
    parser.add_argument("--now", type=datetime.fromisoformat, help="the instant to grade at (ISO, with offset)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    root = Path(args.repo_root).resolve()
    now = args.now or datetime.now(UTC)
    try:
        if args.config is not None:
            text, source = args.config.read_text(encoding="utf-8"), str(args.config)
        else:
            text, source = base_config_text(root, args.base_ref), f"{args.base_ref}:{CONFIG}"
        open_prs = None if args.offline else args.open_prs
        searched = open_prs is None and args.open_prs_file is None and not args.offline
        other = None if args.hstack_open_prs_file is None else load_listing(args.hstack_open_prs_file)
        if args.open_prs_file is not None:
            open_prs = load_listing(args.open_prs_file)
        elif searched:
            open_prs = fetch_open_prs(root)
        merged = merged_listing(root, args.merged_prs_file, searched)  # a saved listing replaces the search
    except (Unreadable, OSError) as exc:
        print(f"{PREFIX} UNREADABLE {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    if now.tzinfo is None or args.ttl_hours <= 0:
        print(f"{PREFIX} UNREADABLE --now needs a UTC offset and --ttl-hours must be positive", file=sys.stderr)
        return EXIT_UNREADABLE
    code, lines = run(root, text, source, open_prs, now, timedelta(hours=args.ttl_hours),
                      plans_ref=None if args.working_tree else args.base_ref, hstack_prs=other, merged=merged)
    for line in lines:
        print(line, file=sys.stdout if code == EXIT_OK else sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
