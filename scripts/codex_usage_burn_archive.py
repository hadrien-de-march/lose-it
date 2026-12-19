"""Content-free archive of a retired runner's Codex usage: the file format, its config and its allowlist (#3406).

The scaler destroys an ephemeral runner together with its Codex homes. Before the delete it reads each configured
home with the canonical reader (``codex_usage_burn_remote.py``) and keeps only that reader's measured counters,
server rate snapshots and session ancestry -- never a prompt, a response or a credential -- as ONE immutable JSON
file per (box, home, attempt). This module owns the format; the writer that runs at the delete boundary is
``hcloud_ci_scaler_usage_archive.py`` and the budget-side reader is ``codex_usage_burn_archive_read.py``.

A record is ``complete`` (the reader finished and skipped nothing), ``partial`` (it finished but skipped malformed
records or an unterminated tail) or ``gap`` (nothing was collected; ``gap`` names why). A gap is a durable named
coverage hole, never an empty archive: the budget reads it as a failed source, so the affected account stays
INCOMPLETE / UNKNOWN.

The block that configures both sides is the ``ephemeral_archive`` object of the Codex sources document::

    "ephemeral_archive": {"dir": "~/.hstack/codex-usage-archive", "ssh_target": "root@{ipv4}",
                          "timeout_seconds": 30, "homes": [{"root": "/home/runner/.codex/sessions", "account": "a"}]}
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from claude_usage_burn_model import BurnError

FORMAT = "codex-usage-archive/1"
SECTION = "ephemeral_archive"
COMPLETE, PARTIAL, GAP = "complete", "partial", "gap"
STATUSES = (COMPLETE, PARTIAL, GAP)
#: The bound on the pre-deletion collection when the config names none: a box that is billed must not wait long.
DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_TIMEOUT_SECONDS = 300.0
#: Every field an archive may hold. Anything else the reader emits is dropped, so a future reader field that
#: carries text can never reach the archive by accident.
ROW_TEXT = ("session", "event_id", "where", "model", "cwd", "origin", "parent", "kind")
SESSION_OPTIONAL = ("review_id", "label", "execution_id")
#: A review session whose ledger carried no usage is ``usage_measured: False``; the report keeps that session's
#: measured rollout rows only while the flag says so, so the archive keeps it as the boolean it is (#3899).
SESSION_OPTIONAL_FLAGS = ("usage_measured",)
ROW_OPTIONAL_TEXT = (*SESSION_OPTIONAL, "partial")
ROW_COUNTS = ("input", "cache_read", "output", "cache_write", "reasoning")
READING_TEXT = ("where", "slot")
SESSION_TEXT = ("cwd", "origin", "parent", "kind")
STAT_COUNTS = ("files", "lines", "malformed", "partial_tail", "duplicates")
_USERINFO = re.compile(r"(?<=://)[^/@\s]*@")
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class ServerIdentity:
    """Who a record is about. The IP is evidence only: a reused address is not the same box."""

    id: int
    name: str
    server_type: str
    location: str
    created: datetime
    ipv4: str = ""


@dataclass(frozen=True)
class ArchiveHome:
    """One configured Codex transcript root on a box, and the account label its usage belongs to."""

    root: str
    account: str


@dataclass(frozen=True)
class ArchiveConfig:
    directory: Path
    ssh_target: str
    homes: tuple[ArchiveHome, ...]
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS


# -- config -----------------------------------------------------------------------------------------------------


def _block(path: str | Path) -> Mapping[str, object] | None:
    file = Path(path).expanduser()
    try:
        document = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BurnError(f"cannot read sources config {file}: {exc}") from exc
    block = document.get(SECTION) if isinstance(document, dict) else None
    if block is not None and not isinstance(block, dict):
        raise BurnError(f"{file}: {SECTION!r} must be an object, got {block!r}")
    return block


def _field(block: Mapping[str, object], key: str, where: str) -> str:
    value = block.get(key)
    if not isinstance(value, str) or not value.strip():
        raise BurnError(f"{where}: {key!r} must be a non-empty string, got {value!r}")
    return value


def _homes(block: Mapping[str, object], path: str | Path) -> tuple[ArchiveHome, ...]:
    raw = block.get("homes")
    if not isinstance(raw, list) or not raw:
        raise BurnError(f"{path}: {SECTION}.homes must be a non-empty list of {{root, account}}, got {raw!r}")
    homes: dict[str, ArchiveHome] = {}
    for index, entry in enumerate(raw):
        where = f"{path}: {SECTION}.homes[{index}]"
        if not isinstance(entry, dict) or not isinstance(entry.get("account"), str):
            raise BurnError(f"{where} needs a string 'account' (empty = unattributed), got {entry!r}")
        root = _field(entry, "root", where)
        if root in homes:  # one Codex home belongs to ONE account; listing it twice leaves the account ambiguous
            raise BurnError(f"{where}: root {root!r} is already listed with account {homes[root].account!r}")
        homes[root] = ArchiveHome(root, entry["account"])
    return tuple(homes.values())


def _timeout(block: Mapping[str, object], path: str | Path) -> float:
    value = block.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 < value <= MAX_TIMEOUT_SECONDS:
        raise BurnError(f"{path}: {SECTION}.timeout_seconds must be in (0, {MAX_TIMEOUT_SECONDS:g}], got {value!r}")
    return float(value)


def archive_directory(path: str | Path) -> Path | None:
    """Where archives are read from, or ``None`` when the sources config declares no ``ephemeral_archive``."""
    block = _block(path)
    return None if block is None else Path(_field(block, "dir", f"{path}: {SECTION}")).expanduser()


def load_archive_config(path: str | Path) -> ArchiveConfig:
    """The whole block the WRITER needs; a missing or malformed one refuses, naming the file and key."""
    block = _block(path)
    where = f"{path}: {SECTION}"
    if block is None:
        raise BurnError(f"{path}: no {SECTION!r} block -- declare dir, ssh_target and homes to archive retired runners")
    target = _field(block, "ssh_target", where)
    try:
        target.format(ipv4="192.0.2.1", name="box", id=1)
    except (KeyError, IndexError, ValueError) as exc:
        raise BurnError(f"{where}.ssh_target {target!r} must be a template over {{ipv4}} {{name}} {{id}}") from exc
    directory = Path(_field(block, "dir", where)).expanduser()
    return ArchiveConfig(directory, target, _homes(block, path), _timeout(block, path))


# -- allowlisted data -------------------------------------------------------------------------------------------


def scrub_origin(url: str) -> str:
    """Drop ``user:password@`` from a scheme URL: a clone URL can carry a token, and the archive never holds one."""
    return _USERINFO.sub("", url)


class ContentFreeError(BurnError):
    """A refusal whose message holds only names, positions and types this code chose, never a collected value or text
    the box printed. The archiver persists it as a gap and logs it, and the archive promises to hold no content."""


def shape(value: object) -> str:
    """What a rejected value IS, never what it says: its type, a number's sign or finiteness, a list's item types."""
    if isinstance(value, list):
        return f"list of {'/'.join(sorted({type(item).__name__ for item in value}))}" if value else "empty list"
    if isinstance(value, bool) or not isinstance(value, int | float):
        return type(value).__name__
    if not math.isfinite(value):
        return f"non-finite {type(value).__name__}"
    return f"negative {type(value).__name__}" if value < 0 else type(value).__name__


def _object(raw: object, where: str) -> Mapping[str, object]:
    if not isinstance(raw, dict):
        raise ContentFreeError(f"{where} must be an object, got {shape(raw)}")
    return raw


def _text(node: Mapping[str, object], key: str, where: str) -> str:
    value = node.get(key)
    if not isinstance(value, str):
        raise ContentFreeError(f"{where}: {key!r} must be a string, got {shape(value)}")
    return value


def _flag(node: Mapping[str, object], key: str, where: str) -> bool:
    value = node.get(key)
    if not isinstance(value, bool):
        raise ContentFreeError(f"{where}: {key!r} must be a boolean, got {shape(value)}")
    return value


def _number(node: Mapping[str, object], key: str, where: str, *, count: bool = False) -> float:
    value = node.get(key)
    finite = not isinstance(value, bool) and isinstance(value, int | float) and math.isfinite(value)
    if not finite or (count and (not isinstance(value, int) or value < 0)):
        kind = "a nonnegative integer" if count else "a finite number"
        raise ContentFreeError(f"{where}: {key!r} must be {kind}, got {shape(value)}")
    return value


def _row(raw: object, where: str) -> dict[str, object]:
    node = _object(raw, where)
    row: dict[str, object] = {key: _text(node, key, where) for key in ROW_TEXT}
    row["origin"] = scrub_origin(str(row["origin"]))
    row.update({key: _text(node, key, where) for key in ROW_OPTIONAL_TEXT if key in node})
    row["at"] = _number(node, "at", where)
    row.update({key: _number(node, key, where, count=True) for key in ROW_COUNTS})
    return row


def _reading(raw: object, where: str) -> dict[str, object]:
    node = _object(raw, where)
    point: dict[str, object] = {key: _text(node, key, where) for key in READING_TEXT}
    point.update(at=_number(node, "at", where), used_percent=_number(node, "used_percent", where))
    point["resets_at"] = _number(node, "resets_at", where, count=True)
    return point


def _session(raw: object, where: str) -> dict[str, object]:
    node = _object(raw, where)
    meta: dict[str, object] = {key: _text(node, key, where) for key in SESSION_TEXT}
    meta["origin"] = scrub_origin(str(meta["origin"]))
    meta.update({key: _text(node, key, where) for key in SESSION_OPTIONAL if key in node})
    meta.update({key: _flag(node, key, where) for key in SESSION_OPTIONAL_FLAGS if key in node})
    return meta


def _stats(node: Mapping[str, object], where: str) -> dict[str, object]:
    stats: dict[str, object] = {key: _number(node, key, where, count=True) for key in STAT_COUNTS}
    stats["review_ledger"] = _text(node, "review_ledger", where)
    for key in ("malformed_at", "pending_review_tail"):
        listed = node.get(key, [])
        if not isinstance(listed, list) or not all(isinstance(item, str) for item in listed):
            raise ContentFreeError(f"{where}: {key!r} must be a list of strings, got {shape(listed)}")
        if listed or key == "malformed_at":
            stats[key] = list(listed)
    return stats


def clean_data(raw: object, where: str) -> dict[str, object]:
    """The reader's output narrowed to the allowlist; a wrong shape refuses, an unknown field is dropped."""
    node = _object(raw, where)
    rows, readings = node.get("rows"), node.get("readings")
    sessions = _object(node.get("sessions"), f"{where}: sessions")
    if not isinstance(rows, list) or not isinstance(readings, list):
        raise ContentFreeError(f"{where}: 'rows' and 'readings' must be lists, got {shape(rows)} and {shape(readings)}")
    return dict(
        rows=[_row(row, f"{where}: rows[{i}]") for i, row in enumerate(rows)],
        readings=[_reading(point, f"{where}: readings[{i}]") for i, point in enumerate(readings)],
        sessions={
            str(name): _session(meta, f"{where}: sessions[#{i}]") for i, (name, meta) in enumerate(sessions.items())
        },
        **_stats(node, where),
    )


def completeness(clean: Mapping[str, object]) -> str:
    """``complete`` only when the reader skipped nothing; a skipped record is usage the archive cannot hold."""
    skipped = clean["malformed"] or clean["partial_tail"] or clean.get("pending_review_tail")
    return PARTIAL if skipped else COMPLETE


# -- records ----------------------------------------------------------------------------------------------------


def build_record(
    box: ServerIdentity, home: ArchiveHome, *, ssh: str, since: datetime, until: datetime, timeout: float,
    data: Mapping[str, object] | None = None, gap: str = "",
) -> dict[str, object]:
    """One record: the reader's ``data`` (allowlisted here) or, when nothing was collected, the ``gap`` naming why."""
    if data is None and not gap:
        raise BurnError(f"box {box.name}: nothing collected and no gap named; refusing an empty archive")
    if data is not None and gap:
        raise BurnError(f"box {box.name}: a record holds collected data or a gap, not both (gap={gap!r})")
    clean = None if data is None else clean_data(data, f"box {box.name} home {home.root}")
    return dict(
        format=FORMAT,
        status=GAP if clean is None else completeness(clean),
        gap=gap,
        server=dict(id=box.id, name=box.name, server_type=box.server_type, location=box.location,
                    created=box.created.isoformat(), ipv4=box.ipv4),
        source=dict(ssh=ssh, root=home.root, account=home.account),
        collected=dict(since=since.isoformat(), until=until.isoformat(), timeout_seconds=timeout,
                       reader="codex_usage_burn_remote.py"),
        data=clean,
    )


def _safe(text: str, limit: int) -> str:
    return _UNSAFE_NAME.sub("_", text.strip("/"))[:limit] or "_"


def record_name(record: Mapping[str, object], attempt: str) -> str:
    """The file name carries the WHOLE identity: attempt instant, box name and id, a sha256 of the exact home root AND
    its account label, and a unique attempt id. The readable root alone is not an identity -- ``/home/a/b`` and
    ``/home/a_b`` sanitise alike -- and neither is root without account, which a config change can alter."""
    server, source = _object(record["server"], "record.server"), _object(record["source"], "record.source")
    until = datetime.fromisoformat(str(_object(record["collected"], "record.collected")["until"]))
    stamp = until.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    root = str(source["root"])
    digest = hashlib.sha256(f"{root}\0{source['account']}".encode()).hexdigest()[:16]
    return f"{stamp}--{_safe(str(server['name']), 60)}--{server['id']}--{_safe(root, 40)}-{digest}--{attempt}.json"


def write_record(directory: Path, record: Mapping[str, object], *, attempt: str = "") -> Path:
    """Publish one immutable file and NEVER replace an existing one.

    The content goes to a private staging file that is then hard-linked into place: ``link`` refuses a name that
    exists, so a collision is a loud ``FileExistsError`` and the earlier record keeps its bytes. Readers never see a
    half-written file, and a filesystem that cannot link refuses loudly instead of falling back to an overwrite.
    """
    path = directory / record_name(record, attempt or secrets.token_hex(6))
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = path.with_name(f".{path.name}.tmp")
    descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True, indent=2)
            handle.write("\n")
        try:
            os.link(staging, path)
        except FileExistsError as exc:
            raise FileExistsError(f"archive record {path} already exists; refusing to replace it") from exc
    finally:
        os.unlink(staging)
    return path


# -- loading ----------------------------------------------------------------------------------------------------


def _aware(node: Mapping[str, object], key: str, where: str) -> datetime:
    raw = _text(node, key, where)
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise BurnError(f"{where}: {key!r} is not an ISO-8601 instant: {raw!r}") from exc
    if stamp.tzinfo is None:
        raise BurnError(f"{where}: {key!r} has no UTC offset: {raw!r}")
    return stamp


def load_record(path: Path) -> dict[str, object]:
    """A validated record, or a refusal naming the file; never a guess about what a damaged file held."""
    where = f"archive {path}"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BurnError(f"{where}: unreadable ({exc})") from exc
    record = dict(_object(document, where))
    if record.get("format") != FORMAT or record.get("status") not in STATUSES:
        raise BurnError(f"{where}: format {record.get('format')!r} status {record.get('status')!r}, expected {FORMAT}")
    server = _object(record.get("server"), f"{where}: server")
    source = _object(record.get("source"), f"{where}: source")
    _number(server, "id", where, count=True)
    _text(server, "name", where)
    _aware(server, "created", where)
    for key in ("root", "account", "ssh"):
        _text(source, key, where)
    collected = _object(record.get("collected"), f"{where}: collected")
    _aware(collected, "since", where)
    _aware(collected, "until", where)
    if (record["status"] == GAP) != bool(_text(record, "gap", where)):
        raise BurnError(f"{where}: status {record['status']!r} contradicts gap {record['gap']!r}")
    record["data"] = None if record["status"] == GAP else clean_data(record.get("data"), where)
    record["file"] = path.name  # in memory only: the one thing that tells two records of the same home apart
    return record


def until_of(record: Mapping[str, object]) -> datetime:
    """When this record's collection ended: the instant its coverage claim holds up to."""
    return _aware(_object(record["collected"], "collected"), "until", "record")


def since_of(record: Mapping[str, object]) -> datetime:
    """When the window this record covers begins (the box's creation)."""
    return _aware(_object(record["collected"], "collected"), "since", "record")
