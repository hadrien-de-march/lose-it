"""Sources of ``claude_usage_burn.py budget``: the config file, and collecting rows from every machine."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from claude_usage_burn_model import DEFAULT_ROOT, BurnError, JsonObject

DEFAULT_SOURCES_FILE = "~/.config/hstack/claude-usage-sources.json"
SSH_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=6")
DEFAULT_SOURCE_TIMEOUT = 90.0
READER_PATH = Path(__file__).resolve().with_name("claude_usage_burn_remote.py")
STDERR_TAIL = 200


@dataclass(frozen=True)
class Source:
    name: str
    root: str
    ssh: str = ""  # "" = this machine
    account: str = ""  # default account (email) for lines without ownerAccountUuid


@dataclass
class Config:
    sources: list[Source]
    accounts: dict[str, str] = field(default_factory=dict)  # account uuid -> email
    repo_rules: list[tuple[str, str]] = field(default_factory=list)  # (cwd glob, repo)
    from_file: bool = False
    fit_account: str = ""  # the account the calibration was measured on, if the config declares it
    account_names: dict[str, str] = field(default_factory=dict)  # account uuid -> the short name shown and stored
    desktop_org: str = ""  # the desktop app org whose usage history `calibrate --from-desktop-history` reads


@dataclass
class Collected:
    source: Source
    data: JsonObject | None
    failure: str = ""


def _text(entry: JsonObject, key: str, where: str, required: bool = False) -> str:
    value = entry.get(key, "")
    if not isinstance(value, str) or (required and not value):
        raise BurnError(f"{where}: field {key!r} must be {'a non-empty ' if required else 'a '}string")
    return value


def _source_of(entry: object, index: int, path: str) -> Source:
    where = f"{path}: sources[{index}]"
    if not isinstance(entry, dict):
        raise BurnError(f"{where} is not an object")
    return Source(
        _text(entry, "name", where, True),
        _text(entry, "root", where, True),
        _text(entry, "ssh", where),
        _text(entry, "account", where),
    )


def _string_map(raw: object, key: str, path: str) -> dict[str, str]:
    if not isinstance(raw, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        raise BurnError(f"{path}: {key!r} must map strings to strings")
    return dict(raw)


def _rules_of(raw: object, path: str) -> list[tuple[str, str]]:
    if not isinstance(raw, list):
        raise BurnError(f"{path}: 'repo_rules' must be a list")
    rules: list[tuple[str, str]] = []
    for index, rule in enumerate(raw):
        pattern, repo = (rule.get("pattern"), rule.get("repo")) if isinstance(rule, dict) else (None, None)
        if not isinstance(pattern, str) or not isinstance(repo, str):
            raise BurnError(f"{path}: repo_rules[{index}] needs string 'pattern' and 'repo'")
        rules.append((pattern, repo.lower()))
    return rules


def load_config(path: str, local_root: str = DEFAULT_ROOT) -> Config:
    """The sources file; a missing DEFAULT file means "this machine only" (``from_file`` False)."""
    file = Path(path).expanduser()
    if not file.is_file():
        return Config([Source("this machine", local_root)])
    try:
        raw: object = json.loads(file.read_text())
    except (OSError, ValueError) as exc:
        raise BurnError(f"cannot read sources config {file}: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("sources"), list) or not raw["sources"]:
        raise BurnError(f"{file}: expected an object with a non-empty 'sources' list")
    sources = [_source_of(e, i, str(file)) for i, e in enumerate(raw["sources"])]
    names = [s.name for s in sources]
    if len(set(names)) != len(names):
        raise BurnError(f"{file}: duplicate source names in {names}")
    rules = _rules_of(raw.get("repo_rules", []), str(file))
    accounts = _string_map(raw.get("accounts", {}), "accounts", str(file))
    fit = raw.get("fit_account", "")
    if not isinstance(fit, str):
        raise BurnError(f"{file}: 'fit_account' must be a string")
    desktop_org = raw.get("desktop_org", "")
    if not isinstance(desktop_org, str):
        raise BurnError(f"{file}: 'desktop_org' must be a string")
    names_of = _string_map(raw.get("account_names", {}), "account_names", str(file))
    return Config(sources, accounts, rules, True, fit, names_of, desktop_org)


def _tail(text: str) -> str:
    return " ".join(text.strip().split())[-STDERR_TAIL:]


def _reader_argv(source: Source, since: str) -> list[str]:
    """The reader's command line: over SSH for a remote source, a local child process otherwise.

    The local source runs as a child too (not in-process) so ``--timeout`` bounds it like any box: a stalled
    local read is killed and reported instead of blocking every other source (#3373).
    """
    if source.ssh:
        remote = f"python3 - --root {shlex.quote(source.root)} --since {shlex.quote(since)}"
        return ["ssh", *SSH_OPTIONS, source.ssh, remote]
    return [sys.executable, "-", "--root", str(Path(source.root).expanduser()), "--since", since]


def _run_reader(source: Source, since: str, timeout: float, reader_path: Path = READER_PATH) -> JsonObject:
    try:
        proc = subprocess.run(
            _reader_argv(source, since),
            input=reader_path.read_text(),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BurnError(f"timed out after {timeout:g}s") from exc
    if proc.returncode != 0:
        raise BurnError(f"exit code {proc.returncode}, stderr: {_tail(proc.stderr)}")
    try:
        loaded: object = json.loads(proc.stdout)
    except ValueError as exc:
        raise BurnError(f"exit code 0 but stdout is not JSON ({exc}), stderr: {_tail(proc.stderr)}") from exc
    if not isinstance(loaded, dict) or not isinstance(loaded.get("rows"), list):
        raise BurnError("exit code 0 but the reader output has no 'rows' list")
    return loaded


def collect_one(source: Source, since: datetime, timeout: float, reader_path: Path | None = None) -> Collected:
    """Rows of one source; any failure is returned, never raised, so one box cannot hide the others."""
    try:
        return Collected(source, _run_reader(source, since.isoformat(), timeout, reader_path or READER_PATH))
    except (BurnError, SystemExit, OSError) as exc:
        return Collected(source, None, str(exc))


def collect_all(
    sources: list[Source],
    since: datetime,
    timeout: float = DEFAULT_SOURCE_TIMEOUT,
    reader_path: Path | None = None,
) -> list[Collected]:
    """Every source in parallel; each failure prints ONE loud line on stderr."""
    with ThreadPoolExecutor(max_workers=min(16, len(sources))) as pool:
        results = list(pool.map(lambda s: collect_one(s, since, timeout, reader_path), sources))
    for result in results:
        if result.data is None:
            provider = (
                "codex_usage_burn" if reader_path and reader_path.name.startswith("codex_") else "claude_usage_burn"
            )
            sys.stderr.write(f"{provider}: SOURCE FAILED {result.source.name}: {result.failure}\n")
    return results
