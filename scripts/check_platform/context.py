"""What every section shares: the run's inputs, a counted + cached ``gh`` reader, a subprocess runner.

GitHub budget. A default run reads GitHub ONLY through :class:`GhReader` (and
the helpers it wraps), which counts every call and caches every answer in
``<state_dir>/cache.json`` with a per-read TTL, so a second run inside the TTL
costs nothing. Every key is prefixed with a fingerprint of both rendered
policies, so an answer is only ever served to the configuration that measured
it. ``--offline`` answers from that cache alone, whatever its age,
and a read with no cached answer is a named failure (an UNKNOWN row), never a
silent PASS.

Credentials. Every ``gh`` child goes through the deploy-evidence group's one
seam (``deploy_evidence_gh.gh``), which pins it to ``repo.github_login`` when
that is rendered. This module is part of the board's SHARED CONTRACT: a
section added later reads it and never changes it.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeGuard
from zoneinfo import ZoneInfo

from deploy_evidence_config import EvidenceConfig
from deploy_evidence_gh import GhCredentialError, credential_hint, gh

from check_platform.config import BoardConfig
from check_platform.rows import BOARD_COMMAND, MeasureError, OfflineMiss, Row, raise_for_gh_failure, unknown_row

#: A listing that changes with every push or merge.
TTL_LIVE_SECONDS = 300
#: Answers about a finished run or a merged head.
TTL_SETTLED_SECONDS = 3600
#: Cache entries older than this are dropped when the cache is written.
CACHE_RETENTION_SECONDS = 7 * 86400
STDERR_TAIL_CHARS = 300
CACHE_NAME = "cache.json"
#: gh 2.104 refuses to print a text answer that carries terminal escape sequences unless this flag is passed,
#: and a GitHub Actions job log always carries ANSI colour codes (#4434).
ALLOW_ESCAPES_FLAG = "--allow-escape-sequences"
#: CSI (colour, cursor), OSC (title, hyperlink) and any other ESC-led sequence: stripped from a text answer
#: before a needle is matched, so a coloured line still matches and no control byte reaches a printed row.
#: An OSC body stops at a newline, so an unterminated one never swallows the lines after it.
_ESCAPE_SEQUENCE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)?|\x1b.?")

GhRunner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def parse_instant(text: str) -> datetime:
    """An ISO-8601 instant with a zone (GitHub's ``…Z``); a naive one is refused."""
    instant = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError(f"timestamp {text!r} carries no time zone")
    return instant


def readable_epoch(value: object, zone: ZoneInfo) -> TypeGuard[int]:
    """Whether ``value`` is an integer epoch an instant can be built from, in UTC AND in the board's ``zone``: a bool
    is none, ``10**20`` overflows UTC (hstack#5051), and ``253402300799`` (9999-12-31 23:59:59 UTC) overflows Paris."""
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    try:
        datetime.fromtimestamp(value, UTC).astimezone(zone)
    except (OverflowError, OSError, ValueError):
        return False  # the caller names the offending value
    return True


def expand(text: str, home: Path) -> Path:
    """``~/x`` under ``home`` (a temp dir in tests); any other path as written."""
    return home / text[2:] if text.startswith("~/") else Path(text)


def state_dir(board: BoardConfig, home: Path) -> Path:
    """Where the cache lives: the ``state_dir_env`` override, else the rendered ``state_dir``."""
    override = os.environ.get(board.state_dir_env)
    return Path(override) if override else expand(board.state_dir, home)


def config_fingerprint(evidence: EvidenceConfig, board: BoardConfig) -> str:
    """A short digest of BOTH rendered policies: what a cached answer was measured under."""
    material = json.dumps([asdict(evidence), asdict(board)], sort_keys=True, default=str)
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def run_command(argv: Sequence[str], *, cwd: Path | None = None,
                timeout: float = 180.0) -> subprocess.CompletedProcess[str]:
    """Run a reused measurer; a timeout or a missing program is a named :class:`MeasureError`."""
    try:
        return subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MeasureError(" ".join(argv), f"{type(exc).__name__}: {exc}") from exc


def pinned_gh(login: str) -> GhRunner:
    """``gh`` through the group's credential seam; an unusable login is a named failure, never a fallback."""

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        try:
            return gh(argv, login=login)
        except (OSError, GhCredentialError) as exc:
            raise MeasureError(f"gh {' '.join(argv)}", f"{type(exc).__name__}: {exc}") from exc

    return run


def _cache_entries(raw: object, path: Path) -> dict[str, dict[str, object]]:
    if not isinstance(raw, dict):
        raise MeasureError(f"read {path}", "cache must be an object of timestamped entries; delete it")
    entries: dict[str, dict[str, object]] = {}
    for key, entry in raw.items():
        if not isinstance(key, str) or not isinstance(entry, dict) or "data" not in entry:
            raise MeasureError(f"read {path}", f"malformed cache entry {key!r}; delete it")
        at = entry.get("at")
        if isinstance(at, bool) or not isinstance(at, int | float):
            raise MeasureError(f"read {path}", f"cache entry {key!r} has an invalid timestamp; delete it")
        try:
            finite = math.isfinite(at)
        except OverflowError as exc:
            raise MeasureError(f"read {path}", f"cache entry {key!r} timestamp overflows; delete it") from exc
        if not finite:
            raise MeasureError(f"read {path}", f"cache entry {key!r} has an invalid timestamp; delete it")
        entries[key] = entry
    return entries


def _stdout_or_raise(argv: list[str], proc: subprocess.CompletedProcess[str]) -> str:
    """A finished ``gh`` call's stdout, or a :class:`MeasureError` naming the call and its stderr tail."""
    if proc.returncode != 0:
        raise_for_gh_failure(f"gh {' '.join(argv)}", (proc.stderr or proc.stdout).strip()[-STDERR_TAIL_CHARS:])
    return proc.stdout


class GhReader:
    """``gh api`` with a call counter and a TTL cache; the only GitHub door of this board."""

    def __init__(self, cache_path: Path, now: datetime, *, offline: bool, runner: GhRunner,
                 refusal: str = "") -> None:
        #: Prefix of every cache key: the fingerprint of the configuration the answers were measured under.
        self.scope = ""
        #: Why NO live read may run (the account could not be pinned); empty when reads are allowed.
        self.refusal = refusal
        self._path = cache_path
        self._now = now.timestamp()
        self._offline = offline
        self._runner = runner
        self._cache: dict[str, dict[str, object]] | None = None
        #: Calls this reader made itself.
        self.calls = 0
        #: Calls made inside a reused helper that takes no injected reader (an estimate).
        self.helper_calls = 0

    def _load(self) -> dict[str, dict[str, object]]:
        if self._cache is None:
            try:
                loaded = json.loads(self._path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                loaded = {}
            except (OSError, ValueError) as exc:
                raise MeasureError(f"read {self._path}", f"cache unreadable ({exc}); delete it") from exc
            self._cache = _cache_entries(loaded, self._path)
        return self._cache

    def _save(self) -> None:
        cache = self._load()
        floor = self._now - CACHE_RETENTION_SECONDS
        kept = {key: entry for key, entry in cache.items() if float(str(entry.get("at", 0))) >= floor}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(kept), encoding="utf-8")
        os.replace(tmp, self._path)
        self._cache = kept

    def remember(self, key: str, ttl: float, produce: Callable[[], object]) -> object:
        """The cached answer for ``key`` while fresh (or always when offline), else ``produce()``."""
        return self.recall(key, ttl, produce)[0]

    def recall(self, key: str, ttl: float, produce: Callable[[], object]) -> tuple[object, bool]:
        """:meth:`remember`'s answer, and whether the cache served it (``False``: ``produce()`` just ran)."""
        # Scoped HERE, for every key at once: an answer measured for another repository, branch or
        # grading configuration must never be served, even from a shared state directory.
        key = self._scoped(key)
        entry = self._load().get(key)
        if entry is not None and (self._offline or self._now - float(str(entry["at"])) <= ttl):
            return entry["data"], True
        if self._offline:
            raise OfflineMiss(f"{BOARD_COMMAND} --offline", f"no cached answer for {key}; rerun without --offline")
        if self.refusal:
            # Enforced HERE, before any producer runs: a reused helper shells out to gh itself and
            # would otherwise read as the ambient account, behind the refusing runner's back.
            raise MeasureError(f"{BOARD_COMMAND} (resolve the gh account)", self.refusal)
        data = produce()
        self._load()[key] = {"at": self._now, "data": data}
        self._save()
        return data, False

    def peek(self, key: str, ttl: float) -> object | None:
        """The cached answer of ``key`` while fresh (always offline), else ``None``; never a live read."""
        entry = self._load().get(self._scoped(key))
        fresh = entry is not None and (self._offline or self._now - float(str(entry["at"])) <= ttl)
        return entry["data"] if entry is not None and fresh else None

    def discard(self, keys: Iterable[str]) -> None:
        """Drop the cached answers of ``keys`` (this scope), so the next read measures again."""
        for key in keys:
            self._load().pop(self._scoped(key), None)
        self._save()

    def _call(self, argv: list[str]) -> str:
        self.calls += 1
        return _stdout_or_raise(argv, self._runner(argv))

    def _json(self, argv: list[str]) -> object:
        out = self._call(argv)
        try:
            return json.loads(out)
        except ValueError as exc:
            raise MeasureError(f"gh {' '.join(argv)}", f"answer is not JSON ({exc})") from exc

    def json(self, path: str, *, jq: str | None = None, ttl: float = TTL_LIVE_SECONDS,
             legacy_jq: str | None = None, before_live: Callable[[], None] | None = None) -> object:
        """``gh api <path>`` (optionally reduced by ``--jq``, which must print ONE JSON value).

        ``legacy_jq`` is an older projection of the same read. Offline only, with nothing cached under ``jq``, the
        answer cached under it is read instead, so a projection change does not turn a row UNKNOWN until the next
        live read (hstack#5168); the caller still refuses a field the old projection lacks. The substitute is named
        on stderr, and :meth:`serves_legacy` lets the caller name it on its row, by its projection only: another
        row or an earlier release may have written it, and the cache does not say which (hstack#5273).
        """
        if self.serves_legacy(path, jq, legacy_jq):
            print(f"check-platform: offline, nothing is cached for gh api {path} under the projection {jq!r}; the "
                  f"answer cached under the older projection {legacy_jq!r} is read instead", file=sys.stderr)
            jq = legacy_jq
        argv = ["api", path, *(["--jq", jq] if jq else [])]

        def produce() -> object:
            if before_live is not None:
                before_live()  # a caller's budget check: on a cache MISS only, before the call is counted
            return self._json(argv)

        return self.remember(json_key(path, jq), ttl, produce)

    def _scoped(self, key: str) -> str:
        return f"{self.scope}|{key}"

    def serves_legacy(self, path: str, jq: str | None, legacy_jq: str | None) -> bool:
        """Whether :meth:`json` answers this read from ``legacy_jq``: offline, with nothing cached under ``jq``."""
        return self._offline and legacy_jq is not None and not self._holds(path, jq) and self._holds(path, legacy_jq)

    def _holds(self, path: str, jq: str | None) -> bool:
        """Whether the cache holds an answer for ``gh api <path> --jq <jq>`` in this scope, whatever its age."""
        return self._scoped(json_key(path, jq)) in self._load()

    def graphql(self, query: str, variables: Mapping[str, str | bool], *, ttl: float = TTL_LIVE_SECONDS) -> object:
        """``gh api graphql`` through the same counter and cache as :meth:`json`; the parsed answer.

        A string variable goes as ``-f`` (sent verbatim, never type-guessed), a boolean as ``-F``.
        """
        argv = _graphql_argv(query, variables)
        digest = hashlib.sha256(json.dumps([query, sorted(variables.items())]).encode()).hexdigest()[:16]
        return self.remember(f"graphql:{digest}", ttl, lambda: self._json(argv))

    def graphql_uncached(self, query: str, variables: Mapping[str, str | bool]) -> object:
        """:meth:`graphql` through the counter but NOT the cache (hstack#4862).

        For a producer handed to :meth:`remember` that keeps only a REDUCTION of several pages: Agent Review verdict
        bodies run to tens of KB each, and caching them whole would grow ``cache.json`` by megabytes a day. The
        offline and refusal checks of :meth:`remember` are enforced here too, so a call outside a producer is safe.
        """
        self.may_read_uncached("GraphQL")
        return self._json(_graphql_argv(query, variables))

    def json_uncached(self, path: str, *, jq: str | None = None) -> object:
        """:meth:`json` through the counter but NOT the cache, for a producer that keeps only a reduction, as
        :meth:`graphql_uncached` (hstack#5069: the review wait's REST run listing of a head)."""
        self.may_read_uncached("REST")
        return self._json(["api", path, *(["--jq", jq] if jq else [])])

    def may_read_uncached(self, kind: str) -> None:
        """The offline and refusal checks of :meth:`remember`, for a read that bypasses it."""
        if self._offline:
            raise MeasureError(f"{BOARD_COMMAND} --offline", f"an uncached {kind} read cannot run offline")
        if self.refusal:
            raise MeasureError(f"{BOARD_COMMAND} (resolve the gh account)", self.refusal)

    def _text(self, path: str) -> str:
        """``gh api <path>`` for a text answer, with its escape sequences allowed, then stripped (#4434).

        A gh older than :data:`ALLOW_ESCAPES_FLAG` rejects it as an unknown flag. Only that refusal is read again
        without the flag: such a gh never refused escape sequences, so the plain call is the same read. The
        refusal is read from the FULL stderr: gh prints ``unknown flag`` first and then ~1.5 KB of usage, so the
        :data:`STDERR_TAIL_CHARS` tail a :class:`MeasureError` keeps never contains it.
        """
        flagged = ["api", path, ALLOW_ESCAPES_FLAG]
        self.calls += 1
        proc = self._runner(flagged)
        if proc.returncode != 0 and f"unknown flag: {ALLOW_ESCAPES_FLAG}" in (proc.stderr or ""):
            text = self._call(["api", path])
        else:
            text = _stdout_or_raise(flagged, proc)
        return _ESCAPE_SEQUENCE.sub("", text)

    def lines(self, path: str, needle: str, *, ttl: float = TTL_SETTLED_SECONDS) -> list[str]:
        """The lines of a text answer (a job log) that contain ``needle``, matched with escape sequences stripped."""
        found = self.remember(
            f"lines:{path}|{needle}", ttl,
            lambda: [line for line in self._text(path).splitlines() if needle in line],
        )
        return [str(line) for line in found] if isinstance(found, list) else []


@dataclass
class Context:
    """One run's inputs. ``home`` is replaced by a temp dir in tests."""

    repo_root: Path
    now: datetime
    gh: GhReader
    #: The deploy-evidence group's rendered policy: repository, branch, budget, quality workflow.
    evidence: EvidenceConfig
    #: The board's own rendered policy.
    board: BoardConfig
    offline: bool = False
    live: bool = False
    pr_sample: int = 10
    home: Path = field(default_factory=Path.home)

    def __post_init__(self) -> None:
        self.gh.scope = config_fingerprint(self.evidence, self.board)

    @property
    def repo(self) -> str:
        return self.evidence.repo

    @property
    def scripts_dir(self) -> Path:
        return self.repo_root / "scripts"

    @property
    def cost_dir(self) -> Path:
        return expand(self.board.cost_snapshot_dir, self.home)

    @property
    def evidence_dir(self) -> Path:
        """The deploy-evidence state directory (the attestation ledger lives there)."""
        return expand(self.evidence.state_dir, self.home)

    @property
    def credential_hint(self) -> str:
        return credential_hint(self.evidence.github_login)

    def when(self, instant: datetime) -> str:
        """``18:18 Paris 2026-10-13``: the configured zone, never bare UTC."""
        local = instant.astimezone(ZoneInfo(self.board.timezone))
        place = self.board.timezone.rsplit("/", 1)[-1].replace("_", " ")
        return f"{local:%H:%M} {place} {local:%Y-%m-%d}"


def json_key(path: str, jq: str | None) -> str:
    """The cache key of ``gh api <path> --jq <jq>``, before its scope."""
    return f"json:{path}|{jq or ''}"


def _graphql_argv(query: str, variables: Mapping[str, str | bool]) -> list[str]:
    """A string variable goes as ``-f`` (sent verbatim, never type-guessed), a boolean as ``-F``."""
    argv = ["api", "graphql", "-f", f"query={query}"]
    for name, value in sorted(variables.items()):
        argv += ["-F", f"{name}={str(value).lower()}"] if isinstance(value, bool) else ["-f", f"{name}={value}"]
    return argv


def guarded(row_id: str, section: str, target: str, build: Callable[[], Row | list[Row]]) -> list[Row]:
    """Run one row builder; ANY failure becomes that row's UNKNOWN, never a crashed board."""
    try:
        built = build()
    except Exception as exc:  # noqa: BLE001 - reported loudly as an UNKNOWN row, never swallowed
        return [unknown_row(row_id, section, target, exc)]
    return built if isinstance(built, list) else [built]


def as_list(value: object, what: str) -> list[dict[str, object]]:
    """A JSON array of objects, or a named failure: a changed API shape proves nothing."""
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise MeasureError(what, f"expected a JSON array of objects, got {type(value).__name__}")
    return value
