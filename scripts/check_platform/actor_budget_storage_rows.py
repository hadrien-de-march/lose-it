"""``host`` section: the storage targets and their writers against reserve and budget, from STORED readings
(actor-budgets-2026-12/9).

The targets are ``actor_budgets.storage`` of the board repository's ``.hstack.yaml`` (Hetzner volumes read over
read-only ssh, Dropbox and Google Drive read with the rclone remote the host already has); the readings are what
``actor_budgets_storage.py record`` stored in ``<history_dir>/<target>.last.json``. The board never reads a target.

* ``host_actor_budget_storage_target/<target>``, one per target: UNMEASURED when access is not configured here (an rclone
  remote this host lacks, naming it) or no attempt was ever recorded; UNKNOWN when the newest attempt failed (naming
  the error: a failed attempt is never graded on its older reading); FAIL when free space is under the decided
  reserve, or the reading is past 24 h; WARN when the reading is older than ``max_age_hours`` or no reserve is
  decided (a target with no reserve is never "within" one); else PASS.
* ``host_actor_budget_storage_writer/<target>/<writer>``, one per declared writer: UNMEASURED ``no budget`` when no budget
  is decided for it (or the target's reserve is not); UNKNOWN when the target has no usable reading; FAIL when its
  decided budget is more than the target can still hold above the reserve (free - reserve), so the budget cannot be
  honoured; else PASS.

A config with no ``actor_budgets.storage`` block, or a checkout without the readers, reads one NA row.
"""

from __future__ import annotations

import functools
import importlib
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Final

from check_platform.actor_budget_rows import STALE_FAIL, VALUE_CHARS, local_time
from check_platform.context import Context, guarded
from check_platform.rows import Row, Status

SECTION = "host"
PLACE: Final = 80
NA_ROW = "host_actor_budget_storage"
TARGET_ROW = "host_actor_budget_storage_target"
WRITER_ROW = "host_actor_budget_storage_writer"
CONFIG_NAME = ".hstack.yaml"
MODULES = ("actor_budgets_storage_config", "actor_budgets_storage_read")
RECORD = "python3 scripts/actor_budgets_storage.py record"
TARGET_GOAL: Final = "the newest attempt answered, the reading is fresh and free space is at or above the reserve"
WRITER_GOAL: Final = "a decided budget that the target can still hold above its reserve"
GIB = 1024 ** 3


def _gib(count: float) -> str:
    return f"{count / GIB:.1f} GiB"


def _na(value: str) -> Row:
    return Row(NA_ROW, SECTION, Status.NA, value[:VALUE_CHARS], "no target: no storage target is declared")


def _age(reading: Mapping[str, object], read: ModuleType, now: datetime) -> timedelta | None:
    return read.age_of(reading, now)  # type: ignore[no-any-return]


def _unusable(stored: Mapping[str, object] | None) -> tuple[Status, str] | None:
    """(grade, why) of a target with no usable newest reading, None when the newest attempt answered."""
    if stored is None:
        return Status.UNMEASURED, "no reading was ever recorded"
    if stored.get("ok") is True:
        return None
    error = str(stored.get("error") or "the attempt recorded no error text")
    return (Status.UNMEASURED if stored.get("unconfigured") else Status.UNKNOWN), error


def _expired_row(rid: str, held: str, state: tuple[timedelta, bool], reserve: float | None,
                 evidence: tuple[str, str]) -> Row:
    """A reading past its bound: its age and a rerun first, never a data-shedding action from an old figure."""
    age, under = state
    note = f"; last read UNDER the reserve {reserve:g} GiB" if under else ""
    status = Status.FAIL if age > STALE_FAIL or under else Status.WARN
    return Row(rid, SECTION, status, f"{held}; reading {age.total_seconds() / 3600:.1f} h old{note}"[:VALUE_CHARS],
               TARGET_GOAL, evidence, f"schedule or rerun `{RECORD}`")


def target_row(target: object, stored: Mapping[str, object] | None, max_age: timedelta, ctx: Context,
               read: ModuleType, path: Path) -> Row:
    """One target at its newest stored attempt."""
    name, reserve = str(getattr(target, "name")), getattr(target, "reserve_gib")  # noqa: B009
    rid, evidence = f"{TARGET_ROW}/{name}", (str(path), str(getattr(target, "source")))  # noqa: B009
    bad = _unusable(stored)
    if bad is not None:
        action = (f"configure the access named, as its owner (nothing here creates a credential), then `{RECORD}`"
                  if bad[0] is Status.UNMEASURED and stored is not None else f"read why it failed and run `{RECORD}`")
        return Row(rid, SECTION, bad[0], f"{name}: {bad[1]}"[:VALUE_CHARS], TARGET_GOAL, evidence, action)
    reading = read.reading_of(stored)
    age = None if reading is None else _age(reading, read, ctx.now)
    if reading is None or age is None:
        return Row(rid, SECTION, Status.UNKNOWN, f"{name}: the stored reading is unreadable", TARGET_GOAL, evidence,
                   f"run `{RECORD}`")
    free, used = int(str(reading["free_bytes"])), int(str(reading["used_bytes"]))
    held = f"{name}: used {_gib(used)}, free {_gib(free)}, read {local_time(ctx, ctx.now - age)}"
    if age > STALE_FAIL or age > max_age:
        return _expired_row(rid, held, (age, reserve is not None and free < reserve * GIB), reserve, evidence)
    if reserve is not None and free < reserve * GIB:
        return Row(rid, SECTION, Status.FAIL, f"{held}; UNDER the reserve {reserve:g} GiB"[:VALUE_CHARS], TARGET_GOAL,
                   evidence, f"free {name}: stop or shed its writers (`actor_budgets.py storage-check` returns 75), "
                   "archive or delete the least valuable data, or revise the reserve with a new DECIDED")
    if reserve is None:
        return Row(rid, SECTION, Status.WARN, f"{held}; no reserve decided"[:VALUE_CHARS], TARGET_GOAL, evidence,
                   "decide the reserve (a new DECIDED, then `reserve_gib` with its basis)")
    return Row(rid, SECTION, Status.PASS, f"{held}; reserve {reserve:g} GiB", TARGET_GOAL, evidence)


def writer_row(target: object, writer: object, stored: Mapping[str, object] | None, read: ModuleType,
               path: Path) -> Row:
    """One writer of a target against what the target can still hold above its reserve."""
    name, wname = str(getattr(target, "name")), str(getattr(writer, "name"))  # noqa: B009
    gib, reserve = getattr(writer, "gib"), getattr(target, "reserve_gib")  # noqa: B009
    rid, evidence = f"{WRITER_ROW}/{name}/{wname}", (path.as_posix(), str(getattr(target, "source")))  # noqa: B009
    if gib is None or reserve is None:
        what = "no budget" if gib is None else "no reserve decided on the target"
        return Row(rid, SECTION, Status.UNMEASURED, f"{wname} on {name}: {what}", WRITER_GOAL, evidence,
                   "a new DECIDED sets the number (`gib` with its basis and ruling under the target's writers)")
    reading = read.reading_of(stored)
    if reading is None:
        return Row(rid, SECTION, Status.UNKNOWN, f"{wname} on {name}: the target has no usable reading",
                   WRITER_GOAL, evidence, f"see {TARGET_ROW}/{name}")
    room = int(str(reading["free_bytes"])) - reserve * GIB
    if gib * GIB > room:
        return Row(rid, SECTION, Status.FAIL, f"{wname} on {name}: budget {gib:g} GiB, room above the reserve "
                   f"{_gib(max(room, 0))}", WRITER_GOAL, evidence,
                   "the budget cannot be honoured: free the target, or revise the budget or reserve with a new DECIDED")
    return Row(rid, SECTION, Status.PASS, f"{wname} on {name}: budget {gib:g} GiB within room {_gib(room)}",
               WRITER_GOAL, evidence)


def _target_rows(target: object, storage: object, ctx: Context, read: ModuleType) -> list[Row]:
    """The target's row, then one row per declared writer, from the target's stored attempt."""
    path = getattr(storage, "last")(getattr(target, "name"), ctx.home)  # noqa: B009
    stored = read.load_last(path)
    max_age = timedelta(hours=getattr(storage, "max_age_hours"))  # noqa: B009
    reading = read.reading_of(stored)
    age = None if reading is None else _age(reading, read, ctx.now)
    usable = stored if age is not None and age <= min(max_age, STALE_FAIL) else None  # an expired reading grades none
    return [target_row(target, stored, max_age, ctx, read, path),
            *(writer_row(target, w, usable, read, path) for w in getattr(target, "writers"))]  # noqa: B009


def _rows(ctx: Context, config: Path) -> list[Row]:
    try:
        mods = {name: importlib.import_module(name) for name in MODULES}
    except ModuleNotFoundError as exc:
        if exc.name not in MODULES:
            raise ImportError(f"the storage budget reader for {config} cannot import `{exc.name}`") from exc
        return [_na(f"this checkout does not ship the storage budget reader (`{exc.name}` is missing)")]
    if not config.is_file():
        return [_na(f"{config} does not exist, so no `actor_budgets.storage` block is declared here")]
    storage = mods["actor_budgets_storage_config"].load_storage(config)
    if storage is None:
        return [_na(f"{config} declares no `actor_budgets.storage` block: no storage target is measured here")]
    read, rows = mods["actor_budgets_storage_read"], []
    for target in storage.targets:
        build = functools.partial(_target_rows, target, storage, ctx, read)
        rows += guarded(f"{TARGET_ROW}/{target.name}", SECTION, TARGET_GOAL, build)
    return rows


def collect(ctx: Context, config: Path | None = None) -> list[Row]:
    """The storage rows of the board repository's config (``config`` replaces it in tests)."""
    path = config if config is not None else ctx.repo_root / CONFIG_NAME
    return guarded(NA_ROW, SECTION, "the storage targets' budgets and their stored readings read",
                   lambda: _rows(ctx, path))
