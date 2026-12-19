"""The open pull requests ``scripts/check_standing_programmes.py`` counts, the marker a PR body carries, and
the trigger of a ``deferred`` plan row (hstack#4942).

A builder writes ONE line in the body of every PR of a ruled plan::

    Programme: <id>              (the plan header's ``programme.id``)
    Programme: <id>/<pr-id>      (also naming the planned row, for readers)

The line is matched whole (anchored, case-sensitive ``Programme:``), so prose that merely
mentions a programme, or an indented or lower-case line, is not a marker. A line that opens
with ``Programme:`` and does not parse is ignored and named (``MALFORMED``), never guessed at.
The listing is what ``gh pr list --json number,body`` prints; ``fetch_open_prs`` reads it and
the check-platform board passes the same JSON in a file.

A ``deferred`` row's ``until`` is an ISO date (``2026-11-14`` or ``20261114``, quoted or not, met from
that UTC day), an ISO date-time with a UTC offset (met once reached), or the trigger in words (never met
here: people judge it, and the grade prints it at every run). Anything else, a date that does
not parse (surrounding blanks ignored), or a UTC offset past ``:59`` is unreadable.

The base ref's readers live here too: its ``.hstack.yaml`` and its plan files (hstack#5218), so a checkout
behind its base, or a branch's own plan edits, never change a verdict about the base.

An ``operational`` row (a running job or a recurring operation, not a PR to build; a consumer retro finding) carries
``evidence``: ONE measured source and its ``max_age_hours``. ``path`` is the newest commit on the graded ref
touching a repo-relative path (a run record the job commits); ``workflow`` is the newest successful run of a
GitHub Actions workflow (a timer's last fire). Only fresh evidence keeps a programme in flight; a stale or
unreadable source never does, so a hand-written stamp cannot hide a stall.
"""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import yaml

MARKER_KEY = "Programme:"
MARKER = re.compile(r"Programme: *(?P<id>[a-z0-9][a-z0-9-]*)(?:/(?P<row>[A-Za-z0-9._-]+))? *")
MALFORMED_SHOWN = 80
DATE_LIKE = re.compile(r"\d{4}(?:-\d{2}-\d{2}|\d{4})")  # 2026-11-14 or 20261114
DATE_PREFIX = re.compile(r"\d{4}(?:-\d|\d{4})")  # starts like a date: parsed as one, or unreadable
UTC_OFFSET = re.compile(r"[+-]\d{1,2}:?(?P<minute>\d{2})(?::?(?P<second>\d{2}))?(?:[.,]\d+)?$")
CONFIG = ".hstack.yaml"
REGULAR_MODES = frozenset({"100644", "100755"})  # a git tree's regular files: no symlink, no submodule
KNOB = "standing_programmes"
KNOB_KEYS = frozenset({"plan_globs", "owner_required", "owners", "hstack_repo", "evidence_readers"})  # read elsewhere
DEFAULT_GLOBS = ("docs/plans/*.md",)
EVIDENCE_SOURCES = ("path", "workflow")
FUTURE_SKEW = timedelta(minutes=5)


class HeaderError(Exception):
    """A plan header parses but a field departs from the format; the message names the field."""


class Unreadable(Exception):
    """An input cannot be read or parsed: a missing PyYAML, bad YAML, an unreadable config or ``gh`` failure."""


class NotFresh(Exception):
    """A source answered and says nothing is moving (a reader's newest job failed): stalled, not a FAIL."""


class InvalidTimestamp:
    """A timestamp-shaped YAML scalar that is no real instant (``2026-13-40``, ``+00:99``): neither text nor a
    date, so every field check refuses it, and its repr names the scalar written (hstack#5234)."""

    def __init__(self, raw: str) -> None:
        self.raw = raw

    def __repr__(self) -> str:
        return f"{self.raw!r} (not a valid YAML timestamp)"


def invalid_utc_offset(text: str) -> bool:
    """Whether ``text`` ends in a UTC offset whose minutes or seconds pass 59, which both parsers would normalise
    (``+00:99`` to ``+01:39``) instead of refusing (hstack#5234)."""
    found = UTC_OFFSET.search(text)
    return found is not None and any(int(part) > 59 for part in found.groups() if part is not None)


def yaml_load(text: str, source: str) -> object:
    """``text`` read by PyYAML's safe loader. A timestamp-shaped scalar that is no real instant (``2026-13-40``)
    loads as an ``InvalidTimestamp``, so the field's own check names it rather than the parser aborting or the
    value passing as text (hstack#4942, hstack#5234); a malformed explicit ``!!timestamp`` is unreadable YAML."""
    try:
        import yaml
    except ImportError as exc:
        raise Unreadable(f"{source}: install PyYAML to read it") from exc
    class LenientTimestampLoader(yaml.SafeLoader):
        """The safe loader, with ``_lenient_timestamp`` for timestamps."""

    LenientTimestampLoader.add_constructor("tag:yaml.org,2002:timestamp", _lenient_timestamp)
    try:
        return yaml.load(text, Loader=LenientTimestampLoader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as exc:
        raise Unreadable(f"{source}: invalid YAML: {exc}") from exc


def _lenient_timestamp(loader: yaml.SafeLoader, node: yaml.Node) -> object:
    import yaml  # loaded already by yaml_load; the module-level import is for the type checker only

    if not isinstance(node, yaml.ScalarNode) or not loader.timestamp_regexp.fullmatch(node.value):
        # Only an explicit ``!!timestamp`` gets here unmatched: PyYAML's constructor would crash on it.
        shown = repr(node.value) if isinstance(node, yaml.ScalarNode) else f"a {type(node).__name__}"
        raise yaml.constructor.ConstructorError(None, None, f"expected a YAML timestamp scalar, got {shown}",
                                                node.start_mark)
    if invalid_utc_offset(node.value):
        return InvalidTimestamp(node.value)
    try:
        return loader.construct_yaml_timestamp(node)
    except ValueError:
        return InvalidTimestamp(node.value)


def markers(body: str) -> tuple[list[str], list[str]]:
    """(programme ids named, malformed marker lines) of one PR body."""
    named: list[str] = []
    malformed: list[str] = []
    for line in body.splitlines():
        text = line.rstrip()
        if not text.startswith(MARKER_KEY):
            continue
        found = MARKER.fullmatch(text)
        if found is None:
            malformed.append(text[:MALFORMED_SHOWN])
        else:
            named.append(found["id"])
    return named, malformed


def naming(open_prs: Mapping[int, str], ident: str) -> list[int]:
    """The open PRs whose body carries a ``Programme:`` marker for ``ident``, ascending."""
    return sorted(number for number, body in open_prs.items() if ident in markers(body)[0])


def malformed_lines(open_prs: Mapping[int, str]) -> list[tuple[str, str]]:
    """(``MALFORMED``, reason) for every ``Programme:`` line of an open PR body that is not a marker."""
    return [("MALFORMED", f"PR #{number}: ignored programme marker {line!r}: write 'Programme: <id>' or "
                          "'Programme: <id>/<pr-id>' alone on a line (docs/standing-programmes.md)")
            for number, body in sorted(open_prs.items()) for line in markers(body)[1]]


def parse_listing(text: str, source: str) -> dict[int, str]:
    """``{number: body}`` from ``gh pr list --json number,body`` output; any other shape is ``Unreadable``."""
    try:
        raw: object = json.loads(text)
    except ValueError as exc:
        raise Unreadable(f"{source}: not JSON: {exc}") from exc
    if not isinstance(raw, list):
        raise Unreadable(f"{source}: expected a JSON array of {{number, body}}, got {type(raw).__name__}")
    listing: dict[int, str] = {}
    for item in raw:
        number = item.get("number") if isinstance(item, dict) else None
        body = item.get("body") if isinstance(item, dict) else None
        if isinstance(number, bool) or not isinstance(number, int) or not (body is None or isinstance(body, str)):
            raise Unreadable(f"{source}: expected {{number: int, body: string|null}}, got {item!r}")
        listing[number] = body or ""
    return listing


def load_listing(path: Path) -> dict[int, str]:
    """The listing a caller saved to ``path`` (the board's route)."""
    try:
        return parse_listing(path.read_text(encoding="utf-8"), str(path))
    except (OSError, UnicodeDecodeError) as exc:
        raise Unreadable(f"{path}: cannot read the open-PR listing: {exc}") from exc


def fetch_open_prs(repo_root: Path) -> dict[int, str]:
    """The repository's open PRs and their bodies, from ``gh``; any failure is ``Unreadable``."""
    result = subprocess.run(["gh", "pr", "list", "--state", "open", "--limit", "1000", "--json", "number,body"],
                            cwd=repo_root, capture_output=True, text=True, check=False)
    if result.returncode:
        raise Unreadable(f"gh pr list failed (exit {result.returncode}): {result.stderr.strip()}")
    return parse_listing(result.stdout, "gh pr list")


def deferral_met(until: object, now: datetime) -> bool | None:
    """Whether a ``deferred`` row's ``until`` trigger is met at ``now``; ``None`` when it cannot be read."""
    text = until.strip() if isinstance(until, str) else ""  # the caller still shows the value as written
    if isinstance(until, int) and not isinstance(until, bool) and len(str(until)) == 8:
        text = str(until)  # YAML reads an unquoted 20261114 as an integer: the documented compact date (hstack#5287)
    if DATE_PREFIX.match(text):
        if invalid_utc_offset(text):
            return None
        try:
            until = date.fromisoformat(text) if DATE_LIKE.fullmatch(text) else datetime.fromisoformat(text)
        except ValueError:
            return None
    if isinstance(until, datetime):
        return None if until.tzinfo is None else now >= until
    if isinstance(until, date):
        return now.astimezone(UTC).date() >= until
    return False if isinstance(until, str) else None


def deferral_lines(held: Sequence[tuple[str, object]], now: datetime, found: list[tuple[str, str]]) -> str:
    """The ``; deferred: ...`` note for the (row id, until) pairs still waiting; a met or unreadable one is a FAIL."""
    waiting = []
    for key, until in held:
        met = deferral_met(until, now)
        shown = repr(until.isoformat() if isinstance(until, date) else until)  # a YAML date reads as written
        if met is False:
            waiting.append(f"{key} until {shown}")
        elif met:
            found.append(("FAIL", f"deferred PR {key}: its trigger until={shown} is met: move it to todo, or "
                                  "record a new ruling and a new until"))
        else:
            found.append(("FAIL", f"deferred PR {key}: its trigger until={shown} cannot be read: write an ISO "
                                  "date, an ISO date-time with a UTC offset, or the trigger in words"))
    return f"; deferred: {', '.join(waiting)}" if waiting else ""


def _git(repo_root: Path, argv: Sequence[str], what: str, hint: str = "") -> bytes:
    """``git -C <repo_root> <argv>``'s stdout; a failure is ``Unreadable``, naming ``what`` and git's own error."""
    result = subprocess.run(["git", "-C", str(repo_root), *argv], capture_output=True, check=False)
    if result.returncode:
        raise Unreadable(f"{what}: {result.stderr.decode('utf-8', 'replace').strip()}{hint}")
    return result.stdout


def _utf8(blob: bytes, source: str) -> str:
    try:
        return blob.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Unreadable(f"{source}: cannot read: {exc}") from exc


def base_config_text(repo_root: Path, ref: str) -> str:
    """``<ref>:.hstack.yaml`` (the base branch, never the worktree copy); an absent file is empty text."""
    listing = _git(repo_root, ["ls-tree", "--name-only", ref, CONFIG], f"{ref}: cannot list {CONFIG}",
                   " (fetch it, or pass --config)")
    if not listing.strip():
        return ""
    return _utf8(_git(repo_root, ["show", f"{ref}:{CONFIG}"], f"{ref}:{CONFIG}: cannot read"), f"{ref}:{CONFIG}")


def plan_globs(config_text: str, source: str) -> tuple[str, ...]:
    """``standing_programmes.plan_globs`` of a config text; absent text, block or key is the default."""
    raw = yaml_load(config_text, source) if config_text.strip() else {}
    if not isinstance(raw, dict):
        raise Unreadable(f"{source}: expected a YAML mapping at the top level")
    block = raw.get(KNOB)
    if block is None:
        return DEFAULT_GLOBS
    if not isinstance(block, dict) or set(block) - KNOB_KEYS:
        raise Unreadable(f"{source}: {KNOB} must be a mapping with only {sorted(KNOB_KEYS)}; got {block!r}")
    globs = block.get("plan_globs", list(DEFAULT_GLOBS))
    if not isinstance(globs, list) or not globs or not all(_relative_glob(g) for g in globs):
        raise Unreadable(f"{source}: {KNOB}.plan_globs must be a non-empty list of repo-relative globs; got {globs!r}")
    return tuple(globs)


def _relative_glob(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not value.startswith("/") and ".." not in value.split("/")


def glob_match(path: str, pattern: str) -> bool:
    """Whether the repo-relative ``path`` matches ``pattern`` the way ``Path.glob`` reads it: ``*``, ``?`` and
    ``[...]`` inside one segment, case-sensitive, and a ``**`` segment for any number of segments."""
    return _segments_match(path.split("/"), [part for part in pattern.split("/") if part not in ("", ".")])


def _segments_match(parts: Sequence[str], pattern: Sequence[str]) -> bool:
    if not pattern:
        return not parts
    if pattern[0] == "**":
        return any(_segments_match(parts[skip:], pattern[1:]) for skip in range(len(parts) + 1))
    return bool(parts) and fnmatch.fnmatchcase(parts[0], pattern[0]) and _segments_match(parts[1:], pattern[1:])


def ref_texts(repo_root: Path, ref: str, globs: Sequence[str]) -> list[tuple[str, str]]:
    """(path, text) of every regular file of ``ref``'s tree, never the worktree's, that one of ``globs`` matches,
    sorted (hstack#5218). An unreadable ref or file is ``Unreadable`` naming the ref: never a worktree fallback."""
    tree = _git(repo_root, ["ls-tree", "-r", "-z", "--full-tree", ref], f"{ref}: cannot list the plan files",
                " (fetch the ref, or pass --working-tree to grade the checkout)")
    found: list[tuple[str, str]] = []
    for entry in filter(None, tree.split(b"\0")):
        meta, _, raw = entry.partition(b"\t")
        mode, kind, oid = meta.decode("ascii").split()
        path = raw.decode("utf-8", "surrogateescape")  # a path no glob can name is skipped, never fatal
        if kind == "blob" and mode in REGULAR_MODES and any(glob_match(path, pattern) for pattern in globs):
            found.append((path, oid))
    return [(path, _utf8(_git(repo_root, ["cat-file", "blob", oid], f"{ref}:{path}: cannot read"), f"{ref}:{path}"))
            for path, oid in sorted(found)]


@dataclass(frozen=True)
class Evidence:
    """The measured source an ``operational`` row's freshness is read from, and how old it may be."""

    source: str
    target: str
    max_age: timedelta
    reader: str = ""  # source "reader": the declared reader's name, ``target`` being its ``match`` pattern

    def __str__(self) -> str:
        return f"reader {self.reader!r} match {self.target!r}" if self.reader else f"{self.source} {self.target!r}"


EvidenceReader = Callable[[Evidence], datetime]


def parse_evidence(where: str, state: str, value: object) -> Evidence | None:
    """A row's ``evidence``: required in state ``operational`` and refused in any other (``HeaderError``)."""
    if state != "operational":
        if value is not None:
            raise HeaderError(f"{where}.evidence belongs to state 'operational', not {state!r}")
        return None
    if not isinstance(value, dict):
        raise HeaderError(f"{where} is operational without evidence: give evidence: {{path: <a run record the job "
                          f"commits> | workflow: <a workflow file>, max_age_hours: <h>}}, got {value!r}")
    if "reader" in value:
        from standing_programmes_reader import reader_evidence  # it imports this module: a lazy import
        return reader_evidence(where, value)
    named = [key for key in EVIDENCE_SOURCES if key in value]
    unknown = sorted(set(map(str, value)) - {*EVIDENCE_SOURCES, "max_age_hours"})
    if len(named) != 1 or unknown:
        raise HeaderError(f"{where}.evidence needs exactly one of {list(EVIDENCE_SOURCES)} and max_age_hours, "
                          f"got keys {sorted(map(str, value))}")
    target, hours = value[named[0]], value.get("max_age_hours")
    if not isinstance(target, str) or not target.strip() or target.startswith("/") or ".." in target.split("/"):
        raise HeaderError(f"{where}.evidence.{named[0]} must be a repo-relative path or a workflow file, "
                          f"got {target!r}")
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours < float("inf"):
        raise HeaderError(f"{where}.evidence.max_age_hours must be a positive number of hours, got {hours!r}")
    return Evidence(named[0], target.strip(), timedelta(hours=hours))


def evidence_reader(repo_root: Path, ref: str | None) -> EvidenceReader:
    """Reads an ``Evidence``'s last instant: a path's newest commit on ``ref`` (``HEAD`` for the worktree), or a
    workflow's newest successful run from ``gh``. A source with no reading is ``Unreadable``, never a default."""
    def read(evidence: Evidence) -> datetime:
        if evidence.source == "path":
            out = _git(repo_root, ["log", "-1", "--format=%cI", ref or "HEAD", "--", evidence.target],
                       f"{evidence}: cannot read its last commit").decode("utf-8", "replace").strip()
            return instant(out, f"no commit on {ref or 'HEAD'} touches {evidence.target!r}")
        result = subprocess.run(["gh", "run", "list", "--workflow", evidence.target, "--status", "success",
                                 "--limit", "1", "--json", "createdAt"],
                                cwd=repo_root, capture_output=True, text=True, check=False)
        if result.returncode:
            raise Unreadable(f"gh run list --workflow {evidence.target} failed (exit {result.returncode}): "
                             f"{result.stderr.strip()}")
        try:
            runs: object = json.loads(result.stdout)
        except ValueError as exc:
            raise Unreadable(f"gh run list --workflow {evidence.target}: not JSON: {exc}") from exc
        stamp = runs[0].get("createdAt") if isinstance(runs, list) and runs and isinstance(runs[0], dict) else ""
        return instant(stamp if isinstance(stamp, str) else "", f"workflow {evidence.target!r} has no successful run")
    return read


def instant(text: str, missing: str) -> datetime:
    if not text:
        raise Unreadable(missing)
    try:
        instant = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise Unreadable(f"unreadable instant {text!r}: {exc}") from exc
    if instant.tzinfo is None:
        raise Unreadable(f"unreadable instant {text!r}: no UTC offset")
    return instant


def operational_lines(rows: Sequence[tuple[str, Evidence]], read: EvidenceReader | None, now: datetime,
                      found: list[tuple[str, str]]) -> tuple[list[str], str]:
    """(the in-flight labels of the rows whose evidence is fresh, the ``; operational: ...`` note of the others).
    Unreadable, future or unmeasured (``read`` is ``None``) evidence never counts; the first two also FAIL."""
    running: list[str] = []
    stale: list[str] = []
    for key, evidence in rows:
        try:
            at = read(evidence) if read is not None else None
        except Unreadable as exc:
            found.append(("FAIL", f"operational PR {key}: its evidence {evidence} cannot be read: {exc}"))
            at = None
        except NotFresh as exc:
            stale.append(f"{key} {evidence}: {exc}")
            continue
        if at is not None and at > now + FUTURE_SKEW:
            found.append(("FAIL", f"operational PR {key}: its evidence {evidence} reads {at.isoformat()}, the future"))
        elif at is not None:
            age, limit = (now - at).total_seconds() / 3600, evidence.max_age.total_seconds() / 3600
            if now - at <= evidence.max_age:
                running.append(f"operational {key} ({evidence} {age:.1f} h ago)")
                continue
            stale.append(f"{key} {evidence} last {age:.1f} h ago, older than its {limit:g} h max_age_hours")
            continue
        stale.append(f"{key} {evidence} not measured")
    return running, f"; operational with no fresh evidence: {', '.join(stale)}" if stale else ""
