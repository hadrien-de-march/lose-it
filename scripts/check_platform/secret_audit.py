"""``host`` rows ``secret_audit/<host>``: where each host can hold a secret, from the stored ``hstack secret audit``.

Programme agent-secrets-2026-12, row 6. The board audits nothing: it reads ``~/.hstack/secret-audit/<host>.json``, which
``hstack secret audit --store`` writes for this host (``this_host``) and a person copies there from another one. That
file holds names, file modes and counts, never a value, and so does the row. One row for this host, for every machine
``actor_budgets.remote`` declares, and for every other result in the folder. The audit covers the whole host, so on a
host several repositories share only the board that owns its cost rows (``check_platform.cost_scope: owner``) grades
it: every other board shows this host as NA, grades the machines it declares, and leaves the other results out.

* UNMEASURED without a result, or when it is older than :data:`MAX_AGE`: nothing measures by itself, no timer is set;
* UNKNOWN when the result is unreadable or dated after now, and when the audit could not look at some place: that is
  never a clean one. The value then still counts what was found;
* WARN when another user can read a place that can hold a secret, or a container's or a launchd job's environment
  names one;
* PASS otherwise.
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Final

from check_platform.actor_budget_rows import BOARD_RUN
from check_platform.context import Context, guarded, parse_instant
from check_platform.machine_config import THIS_HOST
from check_platform.machine_readings import CONFIG_NAME, absent
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status
from check_platform.shared_checkout import listed

SECTION: Final = "host"
PLACE: Final = 250
ROW: Final = "secret_audit"
FOLDER: Final = Path(".hstack") / "secret-audit"
SCHEMA: Final = 1
MAX_AGE: Final = timedelta(days=8)
#: The kinds of place that should name no secret at all, whoever can read them.
NEVER: Final = ("container environment", "launchd plist")
#: Every kind an audit counts: a result without one of them did not look there.
KINDS: Final = (*NEVER, "dotenv file", "dotenv file of a CI runner", "shell profile", "this process's environment",
                "bot state folder", "token file")
COUNTS: Final = ("looked", "holding")
LISTS: Final = ("readable", "names", "unknown")
SHOWN: Final = 3
COMMAND: Final = "hstack secret audit --store"
OWNER: Final = "owner"
TARGET: Final = (f"audited within {MAX_AGE.days} days, every place looked at; no place that can hold a secret readable "
                 "by others, no secret in a container's or a launchd job's environment")
Kind = Mapping[str, object]


def _measure(host: str, folder: Path) -> str:
    if host == THIS_HOST:
        return f"run `{COMMAND}` on this host"
    return (f"run `hstack secret audit --json` on {host}, save what it prints as a new file, and move that to "
            f"{folder / host}.json once it is complete")


def _kinds(raw: object, path: Path) -> dict[str, Kind]:
    """The kinds of a result by name; a shape this reader does not know raises, naming the file and never its text."""
    where = f"read {path}"
    entries = raw.get("kinds") if isinstance(raw, dict) and raw.get("schema") == SCHEMA else None
    if not isinstance(entries, list):
        raise MeasureError(where, f"it is no result of schema {SCHEMA}")
    found: dict[str, Kind] = {}
    for number, entry in enumerate(entries, start=1):
        if not (isinstance(entry, dict) and isinstance(entry.get("kind"), str)
                and all(type(entry.get(key)) is int for key in COUNTS)
                and all(isinstance(entry.get(key), list) for key in LISTS)):
            raise MeasureError(where, f"its kind {number} is malformed")
        found[entry["kind"]] = entry
    if missing := [kind for kind in KINDS if kind not in found]:
        raise MeasureError(where, f"it has no count for: {', '.join(missing)}")
    return found


def _listed(kinds: Mapping[str, Kind], key: str) -> list[str]:
    return [f"{name}: {entry}" for name, kind in kinds.items() for entry in kind[key]]  # type: ignore[attr-defined]


def _first(entries: list[str]) -> str:
    more = f" (+{len(entries) - SHOWN} more)" if len(entries) > SHOWN else ""
    return "; ".join(entries[:SHOWN]) + more


def _load(path: Path) -> object:
    """What ``path`` holds, ``None`` only when it is not there."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:  # the text of a JSON error names a position, never the file's content
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc
    if raw is None:
        raise MeasureError(f"read {path}", "it holds null, not an audit")
    return raw


def host_row(ctx: Context, host: str, folder: Path) -> Row:
    rid, path = f"{ROW}/{host}", folder / f"{host}.json"
    raw = _load(path)
    if raw is None:
        return Row(rid, SECTION, Status.UNMEASURED, f"no audit of {host} in {folder}", TARGET, (str(path),),
                   _measure(host, folder))
    kinds = _kinds(raw, path)
    taken = parse_instant(str(raw.get("taken_at")))  # type: ignore[attr-defined]  # _kinds refused a non-object
    if taken > ctx.now + BOARD_RUN:  # an audit may end while a board runs
        raise MeasureError(f"read {path}", f"it is dated {ctx.when(taken)}, after now")
    if ctx.now - taken > MAX_AGE:
        return Row(rid, SECTION, Status.UNMEASURED, f"the audit of {ctx.when(taken)} is over {MAX_AGE.days} days old",
                   TARGET, (str(path),), _measure(host, folder))
    return _graded(rid, ctx.when(taken), kinds, path)


def _graded(rid: str, when: str, kinds: Mapping[str, Kind], path: Path) -> Row:
    unknown, readable = _listed(kinds, "unknown"), _listed(kinds, "readable")
    named = _listed({name: kinds[name] for name in NEVER}, "names")
    holding = sum(int(str(kind["holding"])) for kind in kinds.values())
    value = (f"{when}: {holding} place(s) can hold a secret, {len(readable)} readable by others, {len(named)} "
             f"line(s) naming secrets in containers and launchd jobs, {len(unknown)} UNKNOWN")
    if unknown:
        return Row(rid, SECTION, Status.UNKNOWN, f"{value}: {_first(unknown)}"[:VALUE_CHARS], TARGET, (str(path),),
                   "clear the cause named for each place that could not be looked at, then audit that host again")
    if readable or named:
        return Row(rid, SECTION, Status.WARN, f"{value}: {_first(named + readable)}"[:VALUE_CHARS], TARGET,
                   (str(path),), "`chmod go-rwx` each file other users can read, move each named variable out of the "
                   "container or plist (`hstack secret run`, or a file only the service reads), then audit "
                   "that host again")
    return Row(rid, SECTION, Status.PASS, value, TARGET, (str(path),))


def _hosts(ctx: Context, folder: Path) -> list[str]:
    """This host, the declared remote machines, then whatever else has a result; only the machines where another
    board owns this host."""
    owner = ctx.board.cost_scope == OWNER
    config, names = ctx.repo_root / CONFIG_NAME, [THIS_HOST] if owner else []
    if not absent(config):
        loaded = importlib.import_module("actor_budgets_remote").load_optional(config)
        names += [host.name for host in loaded[1].hosts] if loaded is not None else []
    if owner:
        names += [path.stem for path in listed(folder, "*.json") if not path.name.startswith(".")]
    return list(dict.fromkeys(names))


def _elsewhere(ctx: Context) -> Row:
    scope = f"check_platform.cost_scope: {ctx.board.cost_scope}"
    return Row(f"{ROW}/{THIS_HOST}", SECTION, Status.NA, "the whole host: graded on the board that owns it "
               f"(check_platform.cost_scope: {OWNER})", TARGET, (scope,))


def _rows(ctx: Context) -> list[Row]:
    folder = ctx.home / FOLDER
    rows = [] if ctx.board.cost_scope == OWNER else [_elsewhere(ctx)]
    for host in _hosts(ctx, folder):
        rows += guarded(f"{ROW}/{host}", SECTION, TARGET, lambda host=host: host_row(ctx, host, folder))
    return rows


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: _rows(ctx))
