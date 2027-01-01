#!/usr/bin/env python3
"""Storage targets of the actor budgets: record, report, and the pre-write check (actor-budgets-2026-12/9).

    python3 scripts/actor_budgets_storage.py record [--target NAME]... [--config PATH] [--json]
    python3 scripts/actor_budgets_storage.py report [--config PATH] [--json]
    python3 scripts/actor_budgets_storage.py check --target NAME --writer <repo>:<job> --bytes N
                                                   [--held-bytes N] [--no-measure] [--config PATH] [--json]
    python3 scripts/actor_budgets.py storage-check ...        (the same check, from the budgets command)

``record`` reads each target once, read-only (``df`` over ssh for a volume, ``rclone about`` for Dropbox and Drive,
``actor_budgets_storage_read``) and stores the attempt. ``check`` is the gate a writer (an archive, an upload, a
ship) calls BEFORE it writes N bytes to a target. It reads the stored reading (measuring once, read-only, when it
is stale, unless ``--no-measure``) and exits:

    0   fits: free space after the write stays at or above the target's reserve, and the writer's held bytes
        (``--held-bytes``, 0 when the writer does not report them) plus N stay within its decided budget
    75  would cross the reserve or the writer's budget: wait or shed, the reason is printed (as ``actor_budgets.py
        check`` does for the other resources)
    76  UNMEASURED: no fresh reading (the target is unreachable, its rclone remote is not configured, or the reading
        is stale with ``--no-measure``); nothing is known, so nothing is claimed to fit
    78  NO BUDGET: the target is not declared, its reserve is not decided, or the writer has no decided budget:
        no budget is not within budget

A writer adopts it as: ``python3 scripts/actor_budgets_storage.py check --target <t> --writer <repo:job> --bytes
<n>``; on 75 it waits or sheds and logs the printed reason; on 76 and 78 it warns and proceeds until the owner's
budget is decided (the same stance as ``actor_budgets.py check``: UNKNOWN warns, it never refuses). Nothing is
written on any target; the only file written is the reading's own ``<target>.last.json``.
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
from dataclasses import dataclass
from pathlib import Path

import actor_budgets_storage_read as read
from actor_budgets_storage_config import StorageConfig, Target, Writer, load_storage
from actor_resources_config import ConfigError

EXIT_OK, EXIT_WAIT, EXIT_UNMEASURED, EXIT_NO_BUDGET = 0, 75, 76, 78
STATES = {EXIT_OK: "OK", EXIT_WAIT: "WAIT", EXIT_UNMEASURED: "UNMEASURED", EXIT_NO_BUDGET: "NO BUDGET"}
ERRORS = (ConfigError, read.ReadError, OSError)


@dataclass(frozen=True)
class Verdict:
    code: int
    reasons: tuple[str, ...]

    @property
    def state(self) -> str:
        return STATES[self.code]


def _gib(count: float) -> str:
    return f"{count / read.GIB:.2f} GiB"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def default_config() -> str:
    """The config of this checkout's host: ``$HSTACK_ACTOR_BUDGETS_CONFIG``, else ``$HSTACK_REPO``'s, else ours."""
    import actor_budgets_remote as remote  # the one resolution rule of the budget tools

    return remote.default_config()


def undecided(target: Target, writer: Writer | None, name: str) -> list[str]:
    """What is not decided for this write: the reserve, the writer's budget (empty when both are)."""
    reasons = []
    if target.reserve_gib is None:
        reasons.append(f"{target.name} has no decided reserve_gib ({target.source})")
    if writer is None or writer.gib is None:
        reasons.append(f"writer {name} has no decided budget on {target.name} ({target.source}.writers)")
    return reasons


def _future(reading: dict[str, object]) -> str:
    return f"the newest reading is dated in the future ({reading.get('taken_at')})"


def fresh_reading(config: StorageConfig, target: Target, now: datetime.datetime, measure: bool, home: Path | None,
                  runner: read.Runner | None) -> tuple[dict[str, object] | None, str]:
    """(a fresh good reading, ``""``) or (None, why not); a stale one is measured once more when ``measure``.

    A reading dated in the future (the clock was ahead) is not fresh: it would decide every check until it came due."""
    path, limit = config.last(target.name, home), datetime.timedelta(hours=config.max_age_hours)
    for attempt in (0, 1):
        stored = read.load_last(path)
        found = read.reading_of(stored)
        age = None if found is None else read.age_of(found, now)
        if found is not None and age is not None and datetime.timedelta(0) <= age <= limit:
            return found, ""
        why = (str(stored.get("error")) if stored and stored.get("ok") is False
               else "no reading stored" if found is None
               else _future(found) if age is not None and age < datetime.timedelta(0)
               else f"the newest reading is {age} old (bound {config.max_age_hours:g} h)")
        if attempt or not measure:
            return None, why
        read.record_target(target, config, path, now, runner)
    return None, why


def crossings(target: Target, writer: Writer, reading: dict[str, object] | None, nbytes: int,
              held: int) -> list[str]:
    """The reserve and writer-budget crossings a write of ``nbytes`` has, from the data there is (empty: it fits).

    Without a reading the reserve is not judged (missing free space is no evidence of a crossing); the writer's
    budget needs no reading."""
    assert target.reserve_gib is not None and writer.gib is not None
    free = None if reading is None else int(str(reading["free_bytes"]))
    reserve, cap = target.reserve_gib * read.GIB, writer.gib * read.GIB
    reasons = []
    if free is not None and free - nbytes < reserve:
        reasons.append(f"{target.name}: free {_gib(free)} - write {_gib(nbytes)} = {_gib(free - nbytes)} is under "
                       f"the reserve {_gib(reserve)}")
    if held + nbytes > cap:
        reasons.append(f"writer {writer.name}: held {_gib(held)} + write {_gib(nbytes)} is over its budget "
                       f"{_gib(cap)} on {target.name}")
    return reasons


def verdict(config: StorageConfig, name: str, writer_name: str, nbytes: int, held: int, now: datetime.datetime,
            measure: bool = True, home: Path | None = None, runner: read.Runner | None = None) -> Verdict:
    """The answer of one pre-write check, in the order: undecided (78), unmeasured (76), crossing (75), fits (0)."""
    target = config.target(name)
    if target is None:
        known = ", ".join(t.name for t in config.targets) or "none"
        return Verdict(EXIT_NO_BUDGET, (f"no storage target {name!r} is declared; declared: {known}",))
    writer = target.writer(writer_name)
    missing = undecided(target, writer, writer_name)
    if missing:
        return Verdict(EXIT_NO_BUDGET, tuple(missing))
    assert writer is not None
    reading, why = fresh_reading(config, target, now, measure, home, runner)
    over = crossings(target, writer, reading, nbytes, held)
    if reading is None:
        gone = f"{name}: no fresh reading: {why}"
        return Verdict(EXIT_WAIT if over else EXIT_UNMEASURED, (*over, gone))
    return Verdict(EXIT_WAIT if over else EXIT_OK, tuple(over) or (f"{name}: the write of {_gib(nbytes)} fits",))


def _config_of(args: argparse.Namespace) -> str:
    """The ``--config`` given, else this module's resolver (``$HSTACK_ACTOR_BUDGETS_CONFIG``, ``$HSTACK_REPO``...)."""
    return str(args.config or default_config())


def _load(args: argparse.Namespace) -> StorageConfig:
    path = _config_of(args)
    config = load_storage(Path(path))
    if config is None:
        raise ConfigError(f"{path}: declares no `actor_budgets.storage` block, so no storage target is measured")
    return config


def cmd_check(args: argparse.Namespace) -> int:
    path = _config_of(args)
    config = load_storage(Path(path))
    if config is None:
        answer = Verdict(EXIT_NO_BUDGET, (f"no storage target {args.target!r} is declared: {path} has no "
                                          "`actor_budgets.storage` block",))
    else:
        answer = verdict(config, args.target, args.writer, args.bytes, args.held_bytes, _now(), not args.no_measure)
    if answer.code != EXIT_OK:  # the verdict stays on stdout; the cause is also on stderr for a log
        print(f"storage-check: {args.target}/{args.writer}: {answer.state}: {'; '.join(answer.reasons)}",
              file=sys.stderr)
    if args.json:
        print(json.dumps({"state": answer.state, "code": answer.code, "reasons": list(answer.reasons),
                          "target": args.target, "writer": args.writer, "bytes": args.bytes}, sort_keys=True))
    else:
        print(f"storage-check: {answer.state}: {'; '.join(answer.reasons)}")
    return answer.code


def _record_one(config: StorageConfig, name: str, args: argparse.Namespace) -> bool:
    target = config.target(name)
    if target is None:
        raise ConfigError(f"{_config_of(args)}: no storage target {name!r}; declared: "
                          f"{', '.join(t.name for t in config.targets) or 'none'}")
    done = read.record_target(target, config, config.last(name), _now())
    ok = done["ok"] is True
    said = "recorded" if ok else f"NOT recorded: {done['error']}"
    print(json.dumps(done, sort_keys=True) if args.json else f"actor_budgets_storage: {name}: {said}",
          file=sys.stdout if ok else sys.stderr)
    return ok


def cmd_record(args: argparse.Namespace) -> int:
    config = _load(args)
    names = args.target or [target.name for target in config.targets]
    return 0 if all([_record_one(config, name, args) for name in names]) else 1


def _seconds(age: datetime.timedelta | None) -> int | None:
    return None if age is None else int(age.total_seconds())


def _row_error(config: StorageConfig, name: str, stored: dict[str, object] | None,
               elapsed: datetime.timedelta | None) -> object:
    """Why this target's row is no clean report: a failed attempt, no attempt at all, or an expired reading."""
    if stored is None:
        return f"no measurement attempt recorded at {config.last(name)}"
    if stored.get("ok") is False:
        return stored.get("error")
    if elapsed is not None and elapsed < datetime.timedelta(0):
        return _future(read.reading_of(stored) or {})
    if elapsed is not None and elapsed > datetime.timedelta(hours=config.max_age_hours):  # the fresh_reading bound
        return f"stored reading is stale ({elapsed.total_seconds() / 3600:.1f} h old, limit {config.max_age_hours:g} h)"
    return None


def report_rows(config: StorageConfig, now: datetime.datetime) -> list[dict[str, object]]:
    """One row per target from its stored reading: used, free, reserve and the writers' budgets."""
    rows: list[dict[str, object]] = []
    for target in config.targets:
        stored = read.load_last(config.last(target.name))
        found = read.reading_of(stored)
        elapsed = None if found is None else read.age_of(found, now)
        error, age = _row_error(config, target.name, stored, elapsed), _seconds(elapsed)
        rows.append({"target": target.name, "kind": target.kind, "reserve_gib": target.reserve_gib,
                     "reading": found, "age_seconds": age,
                     "error": error, "writers": {w.name: w.gib for w in target.writers}})
    return rows


def _row_text(row: dict[str, object]) -> list[str]:
    reading, writers = row["reading"], row["writers"]
    assert isinstance(writers, dict)
    seen = "UNMEASURED" if not isinstance(reading, dict) else (
        f"used {_gib(int(str(reading['used_bytes'])))}, free {_gib(int(str(reading['free_bytes'])))}")
    reserve = "no reserve decided" if row["reserve_gib"] is None else f"{row['reserve_gib']} GiB"
    head = f"{row['target']} ({row['kind']}): {seen}; reserve {reserve}" + (f"; {row['error']}" if row["error"] else "")
    return [head] + [f"  {who}: {'no budget' if gib is None else f'{gib} GiB'}" for who, gib in writers.items()]


def cmd_report(args: argparse.Namespace) -> int:
    rows = report_rows(_load(args), _now())
    print(json.dumps(rows, indent=2, sort_keys=True) if args.json else "\n".join(
        line for row in rows for line in _row_text(row)))
    failed = [row for row in rows if row["error"]]
    for row in failed:
        print(f"actor_budgets_storage: {row['target']}: {row['error']}", file=sys.stderr)
    return 1 if failed else 0


def _natural(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number of bytes") from exc
    if value < 0:
        raise argparse.ArgumentTypeError(f"{text!r} must be 0 or more")
    return value


def add_storage_check(commands: argparse._SubParsersAction[argparse.ArgumentParser], name: str,
                      config: str | None = None) -> None:
    """Register the pre-write check as ``name`` (``check`` here, ``storage-check`` under actor_budgets.py).

    With no ``config`` the path resolves when the check runs, through :func:`default_config`, so both names read
    the same host config."""
    check = commands.add_parser(name, help="0 fits, 75 would cross, 76 unmeasured, 78 no budget")
    check.add_argument("--target", required=True)
    check.add_argument("--writer", required=True, help="<repo>:<job>, the name under the target's writers")
    check.add_argument("--bytes", type=_natural, required=True, help="the bytes about to be written")
    check.add_argument("--held-bytes", type=_natural, default=0, help="what the writer already holds there, default 0")
    check.add_argument("--no-measure", action="store_true", help="a stale reading is UNMEASURED, never measured")
    check.add_argument("--json", action="store_true")
    check.add_argument("--config", default=config, help="default: $HSTACK_ACTOR_BUDGETS_CONFIG, else $HSTACK_REPO's")
    check.set_defaults(func=cmd_check)


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = top.add_subparsers(dest="command", required=True)
    rec = commands.add_parser("record", help="read each target once, read-only, and store the attempt")
    rec.add_argument("--target", action="append", default=[])
    rec.set_defaults(func=cmd_record)
    rep = commands.add_parser("report", help="each target's stored reading, reserve and writers")
    rep.set_defaults(func=cmd_report)
    for sub in (rec, rep):
        sub.add_argument("--config", default=default_config())
        sub.add_argument("--json", action="store_true")
    add_storage_check(commands, "check")
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return int(args.func(args))
    except ERRORS as exc:
        print(f"actor_budgets_storage: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
