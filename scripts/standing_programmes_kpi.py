#!/usr/bin/env python3
"""``scripts/standing_programmes_kpi.py``: the KPI block of the standing programmes, a stall with its age.

Ported from the reference consumer's retrospective finding "a programme stalled 35.6 h while
``check_standing_programmes`` failed" (its ``check_execution/kpi_programmes.py``): the check FAILed the stall,
but no check-in ran it, and another session found it. The rule (the managed instructions' "kpi" trigger): every
KPI read prints this block, so a stall shows in every KPI.

It grades the plan files with the check's OWN functions (the plan globs and plan files of the base ref, the open
PRs from ``gh``, the 6 h in-flight TTL, the ``operational`` rows' evidence), so the KPI and the check never
disagree on a verdict, and adds what the check does not print: how long each stalled programme has gone without
activity. The age runs from the later of its ``in_flight.at`` stamp and the last commit that touched its plan file
on the base ref (a merged PR records its state there); a programme with neither has no age and says so. A stalled
programme keeps the check's other findings on the lines under its stall line.

Exit 0 when no programme is STALLED or FAIL, 1 when one is, 2 when an input cannot be read: a failed read is
never a clean block, it prints one ``UNREADABLE`` line naming the cause. Every nonzero exit also prints the block's
lines on stderr, so a caller that saves the ``--json`` stdout as a report still logs which programme stalled or
failed; stdout stays the report alone, and exit 0 prints nothing on stderr. Every WARN is printed too, with its
programme and its reason, a stalled programme's under its stall line: at most ``MAX_WARN_LINES`` in all, then one line
counting the others and naming their programmes.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from check_standing_programmes import (
    DEFAULT_TTL_HOURS,
    EXIT_FINDINGS,
    EXIT_OK,
    EXIT_UNREADABLE,
    UNBUILT,
    HeaderError,
    PlannedPr,
    Programme,
    front_matter,
    grade,
    parse_programme,
    plan_globs,
    plan_texts,
)
from standing_programmes_owner import HstackListing, OwnerPolicy, declared_owner, lister, owner_policy, owner_review
from standing_programmes_prs import (
    CONFIG,
    Evidence,
    EvidenceReader,
    Unreadable,
    base_config_text,
    fetch_open_prs,
    load_listing,
    yaml_load,
)
from standing_programmes_reader import (
    MERGED_HELP,
    evidence_commands,
    evidence_reader,
    fetch_merged_prs,
    load_merged,
    merged_rows,
    unrecorded,
)

TIME_ZONE = ZoneInfo("Europe/Paris")
STALLED = "STALLED"
LEVELS = (STALLED, "FAIL", "WARN", "OK")
BASE_REF = "origin/main"
#: WARN lines the KPI block prints, those under a stall included, before it only counts and names the others.
MAX_WARN_LINES = 10

#: ``(repo root, ref, plan path) -> the instant of the last commit that touched it on ref``, or ``None``.
LastTouch = Callable[[Path, str, str], datetime | None]


@dataclass(frozen=True)
class ProgrammeVerdict:
    """One plan file's verdict: its worst level, the check's reasons, and for a stall its age and next PR."""

    path: str
    ident: str
    level: str
    reasons: tuple[str, ...]
    next_pr: str | None = None
    quiet_since: datetime | None = None
    #: The check's (level, reason) findings on the plan, the stall's own left out: shown under a stall line, and the
    #: source of the WARN lines of every other programme.
    others: tuple[tuple[str, str], ...] = ()
    #: The session the plan declares as its driver (``standing_programmes_owner.py``), ``None`` when it declares none.
    owner: str | None = None
    #: The plan's own state (``open``, ``done``, ``paused-by-operator``); ``None`` when its header cannot be read.
    status: str | None = None
    #: Planned PRs merged (recorded, or proved by a merged PR), planned PRs in all, and the first one not yet merged or
    #: dropped as ``(key, title)``.
    merged: int = 0
    total: int = 0
    upcoming: tuple[str, str] | None = None

    @property
    def readable(self) -> bool:
        return self.status is not None

    def age_hours(self, now: datetime) -> float | None:
        return None if self.quiet_since is None else (now - self.quiet_since).total_seconds() / 3600


def git_last_touch(repo_root: Path, ref: str, path: str) -> datetime | None:
    """The committer instant of the last commit on ``ref`` that touched ``path``; ``None`` when none did."""
    result = subprocess.run(["git", "--literal-pathspecs", "log", "-1", "--format=%cI", ref, "--", path],
                            cwd=repo_root, capture_output=True, text=True, check=False)
    if result.returncode:
        raise Unreadable(f"git log {ref} -- {path} failed (exit {result.returncode}): {result.stderr.strip()}")
    stamp = result.stdout.strip()
    return datetime.fromisoformat(stamp) if stamp else None


def _quiet_since(programme: Programme, touched: datetime | None) -> datetime | None:
    stamps = [stamp for stamp in (programme.in_flight_at, touched) if stamp is not None]
    return max(stamps) if stamps else None


def _recording_reader(rel: str, read: EvidenceReader, failures: list[str]) -> EvidenceReader:
    """``read`` that also records each failed read in ``failures``: the check makes a FAIL line of it, the KPI an
    UNREADABLE block. A reader that cannot start (``OSError``) is a failed read too."""

    def checked_read(evidence: Evidence) -> datetime:
        try:
            return read(evidence)
        except (Unreadable, OSError) as exc:
            cause = str(exc) if isinstance(exc, Unreadable) else f"{type(exc).__name__}: {exc}"
            failures.append(f"{rel}: {evidence}: {cause}")
            raise Unreadable(cause) from exc

    return checked_read


def verdict_of(rel: str, text: str, open_prs: Mapping[int, str], now: datetime,
               touched: Callable[[], datetime | None], read: EvidenceReader | None = None,
               owners: OwnerPolicy = OwnerPolicy(), hstack: HstackListing | None = None,
               merged: Mapping[int, str] | None = None) -> ProgrammeVerdict | None:
    """One plan file's verdict, graded by the check's own ``grade``; ``None`` for a file with no programme header.
    ``merged`` is the merged PRs' bodies (``None``: not read): a row one of them names is built, never next."""
    yaml_text = front_matter(text, rel)
    header = yaml_load(yaml_text, f"{rel} header") if yaml_text is not None else None
    try:
        programme = parse_programme(header)
    except HeaderError as exc:
        return ProgrammeVerdict(rel, rel, "FAIL", (f"bad header field: {exc}",))  # status None: unreadable
    if programme is None:
        return None
    failures: list[str] = []
    reader = _recording_reader(rel, read, failures) if read is not None else None
    graded = grade(programme, open_prs, now, timedelta(hours=DEFAULT_TTL_HOURS), reader, merged)
    if failures:
        raise Unreadable("; ".join(failures))
    lines = owner_review(header, programme, rel, graded, owners, hstack)
    owner = declared_owner(header, programme.status, rel, owners)
    reported = {found for found, _ in lines}
    level = next((severity for severity in ("FAIL", "WARN") if severity in reported), lines[0][0])
    reasons = tuple(reason for _, reason in lines)
    shape = _shape(programme, merged)
    others = tuple((found, reason) for found, reason in lines if not reason.startswith(STALLED))
    if not any(reason.startswith(STALLED) for reason in reasons):
        return ProgrammeVerdict(rel, programme.ident, level, reasons, others=others, owner=owner, **shape)
    unbuilt = _next_unbuilt(programme, merged)
    return ProgrammeVerdict(rel, programme.ident, STALLED, reasons, unbuilt.key, _quiet_since(programme, touched()),
                            others, owner, **shape)


def _built_rows(programme: Programme, merged: Mapping[int, str] | None) -> frozenset[str]:
    """The keys of the todo/building rows a merged PR built, whatever the plan still says."""
    named = merged_rows(merged, programme.ident) if merged is not None else {}
    return frozenset(pr.key for pr in programme.prs if pr.state in UNBUILT and pr.key in named)


def _next_unbuilt(programme: Programme, merged: Mapping[int, str] | None) -> PlannedPr:
    """The first row the stall waits on: unbuilt or operational, and not a todo/building row a merged PR built."""
    built = _built_rows(programme, merged)
    return next(pr for pr in programme.prs if pr.state in UNBUILT | {"operational"} and pr.key not in built)


def _shape(programme: Programme, merged: Mapping[int, str] | None) -> dict[str, object]:
    """The plan's status, merged/total count and next unfinished row, for the board's one row per programme. A row a
    merged PR built counts as merged, so the board agrees with the verdict."""
    built = _built_rows(programme, merged)
    upcoming = next((pr for pr in programme.prs if pr.state not in ("merged", "dropped") and pr.key not in built), None)
    return {"status": programme.status, "merged": sum(pr.state == "merged" or pr.key in built for pr in programme.prs),
            "total": len(programme.prs), "upcoming": None if upcoming is None else (upcoming.key, upcoming.title)}


def read_verdicts(repo_root: Path, now: datetime, *, ref: str = BASE_REF, open_prs: Mapping[int, str] | None = None,
                  last_touch: LastTouch = git_last_touch,
                  hstack_prs: Mapping[int, str] | None = None,
                  merged_prs: Mapping[int, str] | None = None) -> list[ProgrammeVerdict]:
    """Every programme's verdict at ``ref``; raises ``Unreadable`` naming what could not be read. The merged PRs
    are ``merged_prs`` when given (never searched then), else read from ``gh`` when the open PRs are."""
    config = base_config_text(repo_root, ref)
    globs, owners = plan_globs(config, f"{ref}:{CONFIG}"), owner_policy(config, f"{ref}:{CONFIG}")
    listing = fetch_open_prs(repo_root) if open_prs is None else open_prs
    merged = merged_prs if merged_prs is not None or open_prs is not None else fetch_merged_prs(repo_root)
    hstack = lister(repo_root, owners, hstack_prs)
    commands = evidence_commands(config, f'{ref}:{CONFIG}')
    verdicts = (verdict_of(rel, text, listing, now, partial(last_touch, repo_root, ref, rel),
                           evidence_reader(repo_root, ref, commands, now), owners, hstack,
                           unrecorded(merged, repo_root, ref, globs, rel, text))
                for rel, text in plan_texts(repo_root, globs, ref))
    return [verdict for verdict in verdicts if verdict is not None]


def goal_line(verdicts: Sequence[ProgrammeVerdict], now: datetime) -> str:
    """The goal count of the programmes: ``FAIL`` when any is stalled (or failed), ``WARN`` while any is open."""
    graded = [v for v in verdicts if v.readable]
    opened = [v for v in graded if v.status == "open"]
    stalled = _ordered_stalls(verdicts, now)
    names = ", ".join(f"{v.ident} ({v.owner or 'no owner'}, "
                      f"{'no age' if v.age_hours(now) is None else f'{v.age_hours(now):.1f} h'})" for v in stalled)
    level = "FAIL" if stalled or any(v.level == "FAIL" for v in verdicts) else "WARN" if opened else "OK"
    return (f"{level} open programmes {len(opened)} of {len(verdicts)}; stalled {len(stalled)}"
            f"{': ' + names if names else ''}")


def _local(instant: datetime) -> str:
    return instant.astimezone(TIME_ZONE).strftime("%Y-%m-%d %H:%M Paris")


def _stall_line(verdict: ProgrammeVerdict, now: datetime) -> str:
    age = verdict.age_hours(now)
    since = ("no in_flight stamp and no commit on its plan file" if verdict.quiet_since is None
             else f"{age:.1f} h, quiet since {_local(verdict.quiet_since)}")
    owner = verdict.owner or "NONE DECLARED"
    return (f"  STALLED {verdict.ident} ({verdict.path}): {since}; next PR {verdict.next_pr} unbuilt, "
            f"nothing in flight; owner {owner}")


def _oldest_first(verdict: ProgrammeVerdict, now: datetime) -> float:
    age = verdict.age_hours(now)
    return -(float("inf") if age is None else age)


def _ordered_stalls(verdicts: Sequence[ProgrammeVerdict], now: datetime) -> list[ProgrammeVerdict]:
    """The STALLED verdicts, oldest first: the one order of the text lines and of the JSON ``stalled`` list."""
    return sorted((v for v in verdicts if v.level == STALLED), key=lambda v: _oldest_first(v, now))


def _warnings(verdict: ProgrammeVerdict) -> list[str]:
    return [reason for level, reason in verdict.others if level == "WARN"]


def programme_lines(verdicts: Sequence[ProgrammeVerdict], now: datetime, ref: str = BASE_REF) -> list[str]:
    """The KPI block: a count line, one line per STALLED programme (oldest first) with its other findings under it,
    every other FAIL, then the other WARNs. ``MAX_WARN_LINES`` bounds the WARN lines of the whole block."""
    counts = {level: sum(v.level == level for v in verdicts) for level in LEVELS}
    head = ", ".join(f"{count} {level}" for level, count in counts.items())
    lines = [f"standing programmes at {ref} ({len(verdicts)} plan headers, check_standing_programmes): {head}"]
    stalls, rest = _ordered_stalls(verdicts, now), [v for v in verdicts if v.level != STALLED]
    warned = [(v, reason) for v in (*stalls, *rest) for reason in _warnings(v)]
    shown = {(v.path, reason) for v, reason in warned[:MAX_WARN_LINES]}
    for verdict in stalls:
        lines.append(_stall_line(verdict, now))
        lines += [f"    {found} {verdict.ident}: {reason}" for found, reason in verdict.others
                  if found != "WARN" or (verdict.path, reason) in shown]
    lines += [f"  FAIL {v.ident}: {'; '.join(r for r in v.reasons if r not in _warnings(v))}"
              for v in rest if v.level == "FAIL"]  # its WARNs are printed once, on their own lines below
    lines += [f"  WARN {v.ident}: {reason}" for v in rest for reason in _warnings(v) if (v.path, reason) in shown]
    return lines + _hidden_line([v.ident for v, _ in warned[MAX_WARN_LINES:]])


def _hidden_line(idents: Sequence[str]) -> list[str]:
    """One line counting the WARNs left out and naming their programmes. It points at this command's own JSON: another
    command would grade another ref, listing or instant than the block did."""
    if not idents:
        return []
    return [f"  {len(idents)} more WARN not shown, on {', '.join(dict.fromkeys(idents))}: run this same command with "
            "--json and read programmes[].reasons"]


def programme_block(repo_root: Path, now: datetime, ref: str = BASE_REF,
                    read: Callable[[Path, datetime, str], list[ProgrammeVerdict]] | None = None) -> dict[str, object]:
    """``{"read": "ok"|"unreadable", "lines": [...], "stalled": [...], "failed": N}``; a failed read is a loud line."""
    try:
        verdicts = (read or _default_read)(repo_root, now, ref)
    except Unreadable as exc:
        return _unreadable(str(exc))
    except OSError as exc:  # git or gh cannot start (FileNotFoundError: not installed): no return code to read
        return _unreadable(f"cannot run git or gh in {repo_root}: {type(exc).__name__}: {exc}")
    stalled = [{"id": v.ident, "path": v.path, "next_pr": v.next_pr, "age_hours": v.age_hours(now),
                "owner": v.owner, "other_findings": [f"{found} {reason}" for found, reason in v.others]}
               for v in _ordered_stalls(verdicts, now)]
    failed = sum(v.level == "FAIL" for v in verdicts)
    return {"read": "ok", "stalled": stalled, "failed": failed, "lines": programme_lines(verdicts, now, ref),
            "goal_line": goal_line(verdicts, now), "programmes": [_entry(v, now) for v in verdicts]}


def _entry(verdict: ProgrammeVerdict, now: datetime) -> dict[str, object]:
    """One programme as the board reads it: ``readable`` False means its header could not be parsed."""
    return {"id": verdict.ident, "path": verdict.path, "level": verdict.level, "status": verdict.status,
            "readable": verdict.readable, "owner": verdict.owner, "merged": verdict.merged, "total": verdict.total,
            "next": None if verdict.upcoming is None else list(verdict.upcoming),
            "age_hours": verdict.age_hours(now), "reasons": list(verdict.reasons)}


def _default_read(repo_root: Path, now: datetime, ref: str) -> list[ProgrammeVerdict]:
    return read_verdicts(repo_root, now, ref=ref)


def _unreadable(cause: str) -> dict[str, object]:
    return {"read": "unreadable", "stalled": [], "failed": 0, "goal_line": "", "programmes": [],
            "lines": [f"standing programmes: UNREADABLE {cause} (run python3 scripts/check_standing_programmes.py)"]}


def exit_code(block: Mapping[str, object]) -> int:
    """2 for a failed read, 1 when a programme is STALLED or FAIL, else 0."""
    if block["read"] != "ok":
        return EXIT_UNREADABLE
    return EXIT_FINDINGS if block["stalled"] or block["failed"] else EXIT_OK


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="repository to read (default: cwd)")
    parser.add_argument("--base-ref", default=BASE_REF, help="git ref whose plan files and .hstack.yaml are graded")
    parser.add_argument("--open-prs-file", type=Path, help="a saved 'gh pr list --json number,body' instead of gh")
    parser.add_argument("--merged-prs-file", type=Path, help=MERGED_HELP)
    parser.add_argument("--now", type=datetime.fromisoformat, help="the instant to grade at (ISO, with offset)")
    parser.add_argument("--json", action="store_true", help="print the block as JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    root, now = Path(args.repo_root).resolve(), args.now or datetime.now(UTC)
    if now.tzinfo is None:
        print("standing programmes: UNREADABLE --now needs a UTC offset", file=sys.stderr)
        return EXIT_UNREADABLE
    listing, merged = args.open_prs_file, args.merged_prs_file
    read = None if listing is None and merged is None else (  # either saved file alone replaces its own gh read
        lambda repo, at, ref: read_verdicts(repo, at, ref=ref, open_prs=None if listing is None else
                                            load_listing(listing),
                                            merged_prs=None if merged is None else load_merged(merged)))
    block = programme_block(root, now, args.base_ref, read)
    code = exit_code(block)
    lines = block["lines"]
    assert isinstance(lines, list)
    if code != EXIT_OK:  # in both modes, so a caller that redirects stdout to a file still sees the cause
        print("\n".join(map(str, lines)), file=sys.stderr)
        if block["goal_line"]:
            print(f"  {block['goal_line']}", file=sys.stderr)
    if args.json:
        print(json.dumps(block, indent=2, sort_keys=True))
    elif code != EXIT_UNREADABLE:
        print("\n".join(map(str, lines)))
        print(f"  {block['goal_line']}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
