"""Read-only readings of a storage target and their store (actor-budgets-2026-12/9).

* ``ssh_volume``: ONE ssh call, ``df -kP <mount>``, nothing written there. The reading is refused when the last
  field of ``df`` is not the declared mount (an unmounted volume would answer with the root file system's numbers).
* ``rclone``: ``rclone listremotes`` then ``rclone about <remote>: --json`` with the remote this host's rclone
  already has. A remote that is not configured reads as an error naming it; no credential is created, requested,
  read or printed here (rclone uses its own stored token, and its output has no secrets: sizes only).

A reading the target could not give is an error naming the target and the cause, never 0 bytes. The newest attempt is
stored in ``<history_dir>/<target>.last.json`` (``attempted_at``, ``ok``, ``error``, ``reading``); a failed attempt
keeps the previous good reading beside the error, and the board and the check read the failure, never that old one.
"""
from __future__ import annotations

import datetime
import json
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from actor_budgets_storage_config import StorageConfig, Target

KIB = 1024
GIB = 1024 ** 3
SSH_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=10")
Runner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]


class ReadError(Exception):
    """The target gave no usable reading; the message names the target and what failed.

    ``unconfigured`` marks access that nobody has set up here (an rclone remote this host lacks): the target reads
    UNMEASURED naming it, not UNKNOWN as a reading that failed."""

    def __init__(self, message: str, unconfigured: bool = False) -> None:
        super().__init__(message)
        self.unconfigured = unconfigured


def run(argv: Sequence[str], seconds: float) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` with no stdin, bounded by ``seconds`` (TimeoutExpired propagates)."""
    return subprocess.run(list(argv), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=seconds,
                          check=False)


def _call(name: str, argv: Sequence[str], seconds: float, runner: Runner) -> str:
    try:
        done = runner(argv, seconds)
    except subprocess.TimeoutExpired as exc:
        raise ReadError(f"{name}: `{argv[0]}` did not finish within {seconds:g} s") from exc
    except OSError as exc:
        raise ReadError(f"{name}: `{argv[0]}` could not start: {exc}") from exc
    if done.returncode != 0:
        tail = (done.stderr or "").strip().splitlines()[-1:] or ["no stderr"]
        raise ReadError(f"{name}: `{argv[0]}` exited {done.returncode}: {tail[0][:200]}")
    return done.stdout


def parse_df(name: str, mount: str, text: str) -> dict[str, int]:
    """Total, used and free bytes from ``df -kP`` output; refused unless the line is the declared mount's own."""
    lines = [line.split() for line in text.strip().splitlines()]
    if len(lines) < 2 or len(lines[-1]) < 6 or not all(field.isdigit() for field in lines[-1][1:4]):
        raise ReadError(f"{name}: `df -kP {mount}` gave an unreadable answer: {text.strip()[:200]!r}")
    fields = lines[-1]
    if fields[5] != mount:
        raise ReadError(f"{name}: {mount} is not a mount point on the host (df names {fields[5]}), so it is not "
                        "the volume: refusing the root file system's numbers")
    total, used, free = (int(field) * KIB for field in fields[1:4])
    return {"total_bytes": total, "used_bytes": used, "free_bytes": free}


def _size(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_about(name: str, text: str) -> dict[str, int]:
    """Total, used and free bytes from ``rclone about --json``; a remote with no total is refused, never read as 0."""
    try:
        about = json.loads(text)
    except ValueError as exc:
        raise ReadError(f"{name}: `rclone about` printed no JSON: {text.strip()[:200]!r}") from exc
    about = about if isinstance(about, dict) else {}
    total, used, free = (_size(about.get(key)) for key in ("total", "used", "free"))
    if total is None or used is None or total <= 0:
        raise ReadError(f"{name}: the remote reports no total and used size (unlimited, or the API gives none): "
                        "nothing to budget against")
    return {"total_bytes": total, "used_bytes": used, "free_bytes": total - used if free is None else free}


def _ssh_volume(target: Target, seconds: float, runner: Runner) -> dict[str, int]:
    argv = ["ssh", *SSH_OPTIONS, target.ssh, "df", "-kP", target.mount]
    return parse_df(target.name, target.mount, _call(target.name, argv, seconds, runner))


def _rclone(target: Target, seconds: float, runner: Runner) -> dict[str, int]:
    listed = _call(target.name, ["rclone", "listremotes"], seconds, runner).split()
    if f"{target.remote}:" not in listed:
        raise ReadError(f"{target.name}: this host's rclone has no remote {target.remote!r} (it lists: "
                        f"{', '.join(listed) or 'none'}); configure it first, as its owner: nothing here creates, "
                        "requests or reads a credential", unconfigured=True)
    about = _call(target.name, ["rclone", "about", f"{target.remote}:", "--json"], seconds, runner)
    return parse_about(target.name, about)


def read_target(target: Target, config: StorageConfig, runner: Runner | None = None) -> dict[str, int]:
    """One read-only reading of ``target``: bytes total, used and free (``runner`` defaults to :func:`run`)."""
    use = runner or run
    if target.kind == "ssh_volume":
        return _ssh_volume(target, config.ssh_seconds, use)
    return _rclone(target, config.rclone_seconds, use)


def load_last(path: Path) -> dict[str, object] | None:
    """The stored attempt; None when none was recorded; an unreadable file reads as a failed attempt."""
    try:
        found: object = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"{path} is unreadable: {exc}"}
    return found if isinstance(found, dict) else {"ok": False, "error": f"{path} is not a JSON object"}


def _write(path: Path, document: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(document, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def record_target(target: Target, config: StorageConfig, path: Path, now: datetime.datetime,
                  runner: Runner | None = None) -> dict[str, object]:
    """Read ``target`` once and store the attempt at ``path``; the stored document is returned."""
    previous = load_last(path) or {}
    stamp = now.isoformat(timespec="seconds")
    document: dict[str, object] = {"target": target.name, "kind": target.kind, "attempted_at": stamp}
    try:
        document.update({"ok": True, "reading": {**read_target(target, config, runner), "taken_at": stamp}})
    except ReadError as exc:
        document.update({"ok": False, "error": str(exc), "unconfigured": exc.unconfigured,
                         "reading": previous.get("reading")})
    _write(path, document)
    return document


def reading_of(document: Mapping[str, object] | None) -> dict[str, object] | None:
    """The reading of a stored attempt that SUCCEEDED, else None: a failed attempt grades UNKNOWN, not its old one."""
    if document is None or document.get("ok") is not True:
        return None
    reading = document.get("reading")
    return reading if isinstance(reading, dict) else None


def age_of(reading: Mapping[str, object], now: datetime.datetime) -> datetime.timedelta | None:
    """How old a reading is; None when its time is unreadable (graded stale, never fresh)."""
    try:
        return now - datetime.datetime.fromisoformat(str(reading["taken_at"]))
    except (KeyError, ValueError):
        return None
