#!/usr/bin/env python3
"""Short-lived answers for read-only gh PORCELAIN commands (``gh run view``, ``gh run list``), off by default.

Until this module the wrapper cached only ``gh api`` GETs (gh_etag_cache.py). Every porcelain read went to GitHub:
41,000 of them in one day of this Mac's call ledger (``bypass_cause`` ``not-api``, 2026-12-24), of which 4,104
``run view`` and 2,024 ``run list`` on the REST bucket. A porcelain answer carries no ETag gh lets a caller revalidate,
so an answer is kept for a fixed time: ``run list`` 60 s, ``run view`` 30 s (``TTL_SECONDS``, founders' decision
2026-12-24). The GraphQL reads (``pr view``, ``pr list``, ``issue view``, ``issue list``) are planned on this same
code (``PLANNED_TTL_SECONDS``); nothing here enables them.

``HSTACK_GH_PORCELAIN_CACHE`` picks the mode:
- ``off``, the default: nothing is read or stored;
- ``shadow``: every call still asks GitHub; the ledger line says whether the stored answer would have been the same
  bytes (``shadow-same``, ``shadow-differ``), or why none was servable: ``shadow-miss`` (none was kept),
  ``shadow-old`` (past its time), ``shadow-voided`` (a write came after it) or, before these,
  ``shadow-unkept`` (this call's own answer is not kept either, as a write came too close to it). An answer is
  stored only when none was servable, as ``on`` stores it, so it keeps the age ``on`` would have served it at;
- ``on``: an answer younger than its time is served with no request (ledger ``hit-porcelain``).

Never cached, whatever the mode (each refusal is a ``porcelain:<why>`` ``bypass_cause`` in the ledger):
- any other command, ``pr checks`` and ``run watch`` above all (``NEVER``, which wins over any time);
- a call of class ``critical``;
- ``--watch``, ``--web``, ``--log``, ``--log-failed`` (``NEVER_FLAGS``), and any flag outside the command's allowlist;
- a call the merge path starts (``MERGE_PATH``: preflight, the guarded merge, the merge janitor,
  ``own_pr_review_state``, the writer lease, the deferral tools, the review workflows), told by the declared caller
  (``HSTACK_GH_CALLER``), the launchd job, the GitHub workflow, or ANY process among the caller's ancestors;
- a call whose caller cannot be told (no process table, the ledger's ``unattributed``), or whose repository cannot be
  told from ``-R``, ``GH_REPO`` or a checkout with one remote;
- a terminal, gh's debug output or forced colours, which change what gh prints.

The key holds the credential's digest, the host, the repository, the command, the exact arguments and the ``--json``
fields. Only an exit 0 with no rate-limit text (``RATE_LIMITED``) is stored. Entries live in gh_etag_store.py's
private, bounded, checksummed store, one folder per repository; the ETag slot holds the time the call STARTED, so an
answer is aged from before GitHub produced it.

Writes: every call the wrapper meters that is no read (``is_write``) drops the entries of the repository it targets,
or of every repository when that cannot be told: every family of answer, or every family but ``gh run``'s for a write
that moves no workflow run (gh_porcelain_repo.py). ``git push`` drops the repositories it pushes to
(gh_porcelain_push.py); a gh call that skips the floor drops them all. A drop is a marker whose mtime is the write's
time (``Slot.markers``): no answer from a call that started before that time plus ``WRITE_GRACE_SECONDS`` is served or
stored, so a read racing a write in flight, or GitHub's own delay in showing it, is never kept. Nothing is marked
until the store exists.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from gh_etag_response import copy_remaining
from gh_etag_store import MAX_ENTRY_BYTES, CacheEvents, StoredEntry, load, save
from gh_porcelain_repo import (
    ROOT_NAME,
    WRITE_GRACE_SECONDS,
    Command,
    Repo,
    command,
    markers,
    note_write,
    repo_digest,
    resolved_repo,
    split_flag,
)
from gh_quota_argv import _command_words
from gh_quota_caller import script_name
from gh_quota_ledger import TOKEN_SHAPES

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import BinaryIO

MODE_ENV = "HSTACK_GH_PORCELAIN_CACHE"
MODES = ("off", "shadow", "on")
Credential = Callable[[str, Mapping[str, str], str, CacheEvents], str]
ProcessTable = dict[int, tuple[int, list[str]]]
TTL_SECONDS: dict[Command, float] = {("run", "view"): 30.0, ("run", "list"): 60.0}
#: The GraphQL reads a later change serves from this code; listed so their times are decided, never read here.
PLANNED_TTL_SECONDS: dict[Command, float] = {
    ("pr", "view"): 30.0, ("pr", "list"): 60.0, ("issue", "view"): 60.0, ("issue", "list"): 60.0}
NEVER: frozenset[Command] = frozenset({("pr", "checks"), ("run", "watch")})
NEVER_FLAGS = frozenset({"--watch", "--web", "--log", "--log-failed"})
_COMMON = {"-R": "--repo", "--repo": "--repo", "-q": "--jq", "--jq": "--jq", "-t": "--template",
           "--template": "--template", "--json": "--json"}
#: Each command's flags that take a value, then its switches, by spelling, mapped to the long name (gh 2.104).
VALUE_FLAGS: dict[Command, dict[str, str]] = {
    ("run", "view"): {**_COMMON, "-a": "--attempt", "--attempt": "--attempt", "-j": "--job", "--job": "--job"},
    ("run", "list"): {**_COMMON, **{spelling: long for long, short in (
        ("--branch", "-b"), ("--commit", "-c"), ("--created", ""), ("--event", "-e"), ("--limit", "-L"),
        ("--status", "-s"), ("--user", "-u"), ("--workflow", "-w")) for spelling in (long, short) if spelling}},
}
SWITCHES: dict[Command, dict[str, str]] = {
    ("run", "view"): {"-v": "--verbose", "--verbose": "--verbose", "--exit-status": "--exit-status", "-w": "--web",
                      **{flag: flag for flag in NEVER_FLAGS}},
    ("run", "list"): {"-a": "--all", "--all": "--all", **{flag: flag for flag in NEVER_FLAGS}},
}
#: Positional arguments each command takes: a run id is digits, so no URL can name another repository.
_POSITIONALS: dict[Command, re.Pattern[str]] = {("run", "view"): re.compile(r"[0-9]{1,20}")}
_MAX_POSITIONALS = {("run", "view"): 1, ("run", "list"): 0}
#: What gh and GitHub write for a refused or throttled call; a body is searched only for GitHub's own error phrases.
RATE_LIMITED = re.compile(rb"rate limit|HTTP 403|HTTP 429|abuse detection", re.IGNORECASE)
RATE_LIMITED_BODY = re.compile(rb"API rate limit exceeded|secondary rate limit", re.IGNORECASE)
MERGE_PATH = re.compile(
    r"pr-merge-preflight|guarded-gh-pr-merge|merge[-_]janitor|merge_ready_sweep|merge_sweep|own_pr_review_state"
    r"|pr[-_]writer[-_]lease|check_deferral_duplicate|deferral_|pr-finish-deferred-merge|agent[-_]review"
    r"|review[-_]gate|focus[-_]review|focus-aware-merge", re.IGNORECASE)
#: How many words of each ancestor's command line the merge path is looked for in: the program, a switch or two and
#: the script (``python3 -u scripts/x.py``, ``/usr/bin/env bash scripts/x.sh``); a prompt's prose is never read.
ANCESTOR_WORDS = 6
MAX_ANCESTORS = 16


def mode(env: Mapping[str, str]) -> str:
    """``HSTACK_GH_PORCELAIN_CACHE``: ``off`` (the default), ``shadow`` or ``on``; any other value is named, and off."""
    raw = env.get(MODE_ENV, "").strip().lower() or "off"
    if raw in MODES:
        return raw
    print(f"hstack/gh-cache: {MODE_ENV}={raw!r} is not one of off, shadow, on; the porcelain cache stays off",
          file=sys.stderr)
    return "off"


def arguments(argv: Sequence[str], cmd: Command) -> tuple[str, list[str]]:
    """``(refusal, --json fields)``: the ``porcelain:<why>`` that keeps the call out, else ``""``."""
    values, switches = VALUE_FLAGS[cmd], SWITCHES[cmd]
    skip, index = {at for at, _ in _command_words(argv)[:2]}, 0
    fields: list[str] = []
    positionals: list[str] = []
    while index < len(argv):
        arg = argv[index]
        name, value = split_flag(arg, values)
        long = values.get(name) or switches.get(name)
        if index in skip:
            pass
        elif arg == "--" or (arg.startswith("-") and long is None):
            return "porcelain:option", []
        elif long in NEVER_FLAGS:
            return "porcelain:flag", []
        elif not arg.startswith("-"):
            positionals.append(arg)
        elif name in values and value is None:
            index += 1
            if index == len(argv):
                return "porcelain:option", []
            value = argv[index]
        if long == "--json" and value is not None:
            fields.extend(value.split(","))
        index += 1
    pattern = _POSITIONALS.get(cmd)
    if len(positionals) > _MAX_POSITIONALS[cmd] or any(not (pattern and pattern.fullmatch(p)) for p in positionals):
        return "porcelain:arguments", []
    return "", fields


def process_table() -> ProcessTable:
    """Every process's parent and command line from ONE ``ps``: a walk up by ``ps -p`` costs two per ancestor."""
    done = subprocess.run(["ps", "-A", "-ww", "-o", "pid=", "-o", "ppid=", "-o", "command="], capture_output=True,
                          text=True, timeout=5, check=False)
    if done.returncode != 0:
        raise OSError(f"ps -A exited {done.returncode}: {done.stderr.strip()[:120]}")
    table: ProcessTable = {}
    for line in done.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2].split())
    return table


def ancestry(pid: int, table: ProcessTable) -> list[list[str]] | None:
    """The command lines from ``pid`` up to init, nearest first; ``None`` when any of them cannot be read."""
    chain: list[list[str]] = []
    while pid > 1 and len(chain) < MAX_ANCESTORS:
        entry = table.get(pid)
        if entry is None or not entry[1]:
            return None
        chain.append(entry[1])
        pid = entry[0]
    return chain if pid <= 1 else None  # past MAX_ANCESTORS, an unread ancestor may be the merge path


def caller_refusal(env: Mapping[str, str], chain: Sequence[Sequence[str]] | None) -> str:
    """The ``porcelain:<why>`` that keeps this caller's call out of the cache, else ``""``."""
    if env.get("HSTACK_GH_CLASS", "").strip().lower() == "critical":
        return "porcelain:critical"
    declared = (env.get("HSTACK_GH_CALLER", ""), env.get("XPC_SERVICE_NAME", ""), env.get("GITHUB_WORKFLOW", ""))
    if any(MERGE_PATH.search(name) for name in declared) or re.search("review", declared[2], re.IGNORECASE):
        return "porcelain:merge-path"
    if not chain or script_name(chain[0]).startswith("unattributed"):
        return "porcelain:caller-unknown"
    if any(MERGE_PATH.search(" ".join(words[:ANCESTOR_WORDS])) for words in chain):
        return "porcelain:merge-path"
    return ""


def entry_key(identity: str, repo: Repo, cmd: Command, argv: Sequence[str], fields: Sequence[str]) -> str:
    shape = ["porcelain", identity, repo[0], repo[1], list(cmd), list(argv), sorted(set(fields))]
    return hashlib.sha256(json.dumps(shape).encode()).hexdigest()


def _terminal(env: Mapping[str, str]) -> bool:
    return (sys.stdout.isatty() or bool(env.get("GH_FORCE_TTY")) or bool(env.get("GH_DEBUG"))
            or env.get("CLICOLOR_FORCE", "") not in ("", "0"))


def prepare(real_gh: str, argv: Sequence[str], env: Mapping[str, str], root: Path, events: CacheEvents,
            credential: Credential, table: Callable[[], ProcessTable] | None = None) -> PorcelainRequest | None:
    """The cached request for a porcelain read the mode admits, else ``None`` with ``events.bypass`` naming why;
    a write first drops what it makes stale."""
    note_write(argv, env, root, events)
    cmd, chosen = command(argv), mode(env)
    if chosen != "off" and cmd in NEVER:
        events.bypass = "porcelain:never"
    if chosen == "off" or cmd in NEVER or cmd not in TTL_SECONDS:
        return None
    refusal, fields = ("porcelain:terminal", []) if _terminal(env) else arguments(argv, cmd)
    if not refusal:
        try:
            chain = ancestry(os.getppid(), (table or process_table)())
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            print(f"hstack/gh-cache: no process table ({type(exc).__name__}: {exc}); this call is not cached",
                  file=sys.stderr)
            chain = None
        refusal = caller_refusal(env, chain)
    repo = None if refusal else resolved_repo(argv, env)
    if refusal or repo is None:
        events.bypass = refusal or "porcelain:repo"
        return None
    token = credential(real_gh, env, repo[0], events)
    if not token:
        return None
    pinned = dict(env)
    pinned["GH_TOKEN" if repo[0] == "github.com" or repo[0].endswith(".ghe.com") else "GH_ENTERPRISE_TOKEN"] = token
    key = entry_key(hashlib.sha256(token.encode()).hexdigest(), repo, cmd, argv, fields)
    slot = Slot(root / ROOT_NAME, repo, key, TTL_SECONDS[cmd], cmd)
    return PorcelainRequest(argv, pinned, slot, chosen, events, token)


class Slot:
    """Where one key's answer lives, how long it is good for, and the markers of the writes that void it."""

    def __init__(self, base: Path, repo: Repo, key: str, ttl: float, cmd: Command) -> None:
        self.folder, self.key, self.ttl = base / repo_digest(repo), key, ttl
        self.markers = markers(base, repo, cmd)
        base.mkdir(parents=True, exist_ok=True, mode=0o700)

    def voided_before(self) -> float:
        """Calls started before this time may hold an answer a write changed."""
        stamps = [0.0]
        for marker in self.markers:
            try:
                stamps.append(marker.stat().st_mtime + WRITE_GRACE_SECONDS)
            except FileNotFoundError:
                pass
        return max(stamps)

    def servable(self, entry: StoredEntry | None, now: float) -> StoredEntry | None:
        """``entry`` when its call started under ``ttl`` ago and after every write that voids it, else ``None``."""
        return entry if entry is not None and not self.missed(entry, now) else None

    def missed(self, entry: StoredEntry | None, now: float) -> str:
        """The ``shadow-miss`` word that says why ``entry`` is not servable at ``now``, else ``""``."""
        try:
            started = float(entry.etag.strip('"')) if entry is not None else None
        except ValueError:
            started = None
        if started is None:
            return "shadow-miss"
        if not 0 <= now - started < self.ttl:
            return "shadow-old"
        return "shadow-voided" if started <= self.voided_before() else ""


class PorcelainRequest:
    """A porcelain read with gh_etag_cache.CachedRequest's interface, so the quota floor supervises it unchanged."""

    trailer = b""  # no 304 trailer to withhold: a porcelain call is never conditional

    def __init__(self, argv: Sequence[str], env: dict[str, str], slot: Slot, chosen: str, events: CacheEvents,
                 token: str) -> None:
        self.argv, self.env, self.slot, self.mode = list(argv), env, slot, chosen
        self.events, self.token = events, token
        self.started = time.time()
        self.events.outcome = "miss"
        entry = load(slot.folder, slot.key, events)
        self.missed = slot.missed(entry, self.started)
        self.cached = None if self.missed else entry
        import tempfile

        self.stdout = tempfile.TemporaryFile(mode="w+b")

    @property
    def outcome(self) -> str:
        return self.events.outcome

    def floor_hit(self, klass: str, env: Mapping[str, str], now: float | None = None) -> int | None:
        """In ``on`` mode, exit 0 after writing a servable answer; ``None`` sends the call."""
        if self.mode != "on" or self.cached is None or self.events.cause or klass == "critical":
            return None
        if self.slot.servable(self.cached, time.time() if now is None else now) is None:
            return None  # a write or the clock voided it since it was loaded
        self.events.outcome = "hit-porcelain"
        sys.stdout.buffer.write(self.cached.body)
        sys.stdout.buffer.flush()
        return 0

    def storable(self, code: int, body: bytes, stderr: bytes) -> bool:
        """Only a whole, successful, unthrottled answer with no credential in it."""
        stderr = self.events.stderr_seen + stderr  # the quota floor streams gh's stderr as it comes
        if code != 0 or len(body) > MAX_ENTRY_BYTES or RATE_LIMITED.search(stderr) or RATE_LIMITED_BODY.search(body):
            return False
        return self.token.encode() not in body and not TOKEN_SHAPES.search(body.decode("utf-8", "replace"))

    def finish(self, code: int, stdout: BinaryIO, stderr: bytes, *, refused: bool = False) -> int:
        """Relay gh's answer unchanged; store it when ``storable`` and no write voided the call; in shadow mode, compare
        it with the stored one."""
        if refused:
            self.events.write_stderr(stderr)
            return code
        stdout.seek(0)
        body = stdout.read(MAX_ENTRY_BYTES + 1)
        # Shadow stores only what ``on`` would have: a servable answer is never replaced, so it keeps its first time.
        wanted = (self.mode != "shadow" or self.cached is None) and self.storable(code, body, stderr)
        # Read once, and last: a write that lands meanwhile stops the store and gives the ledger its word.
        unkept = code == 0 and self.started <= self.slot.voided_before()
        if self.mode == "shadow" and not self.events.cause:
            same = "shadow-same" if self.cached is not None and self.cached.body == body else "shadow-differ"
            self.events.outcome = ("shadow-unkept" if unkept else self.missed) if self.missed else same
        if wanted and not unkept:
            save(self.slot.folder, self.slot.key, f'"{self.started:.6f}"', body, self.events)
        sys.stdout.buffer.write(body)
        copy_remaining(stdout, sys.stdout.buffer)
        self.events.write_stderr(stderr)
        return code if code >= 0 else 128 - code
