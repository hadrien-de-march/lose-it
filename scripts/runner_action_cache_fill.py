#!/usr/bin/env python3
"""Fill a self-hosted runner's action archive cache from what its last job downloaded (hstack#4512).

The GitHub runner (>= 2.310.0, actions/runner#2857) reads ``ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE``:
before downloading an action it looks for ``<cache>/<owner>_<repo>/<resolved-sha>.tar.gz`` and copies
that file instead (``ActionManager.DownloadRepositoryActionAsync``). It never WRITES the cache -- the
PR that would have (actions/runner#3551) was closed unmerged -- so an empty directory changes nothing.
This script is the writing half. Three subcommands:

  fill     run by the job-completed hook: read the newest Worker log of this runner, and for every
           archive the job downloaded (``Save archive 'https://codeload.github.com/<o>/<r>/tar.gz/<sha>'``)
           that the cache lacks, download it WITHOUT a token and rename it into place atomically.
           A private action answers 404 and is skipped with one line. Bounded per archive and in
           total; above the total the oldest archives go first.
  prepare  create the cache directory (owned by this user, mode 700) and install the hook beside
           this file into ``<cache>/.hstack-hooks``. The provisioner calls it.
  enable   ``prepare``, then add the two records to an EXISTING runner's ``.env`` (idempotent).
           For runners the provisioner cannot re-provision. The listener reads ``.env`` only at start.

``fill`` never fails a job: the hook wrapper discards its status after logging it.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

CACHE_ENV = "ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE"
HOOK_ENV = "ACTIONS_RUNNER_HOOK_JOB_COMPLETED"
HOOK_DIR = ".hstack-hooks"
HOOK_NAME = "runner-job-completed-hook.sh"
MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
DEADLINE_SECONDS = 60.0
FETCH_TIMEOUT_SECONDS = 20.0
STALE_PART_SECONDS = 3600.0
CHUNK = 1024 * 1024
# The runner starts the hook as an unquoted ``bash -e {path}`` (ProcessStartInfo.Arguments splits on
# whitespace), and the path lands verbatim in ``.env``: the provisioner refuses the same set.
_UNSAFE_PATH = re.compile(r"[\s\"'`$\\]")
GZIP_MAGIC = b"\x1f\x8b"
_OWNER = r"(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)"
_REPO = r"(?P<repo>[A-Za-z0-9_.-]+)"
_SHA = r"(?P<sha>[0-9a-f]{40})"
_SAVE = re.compile(r"Save archive '(?P<url>[^']+)' into ")
_FOUND = re.compile(r"Found action archive '(?P<path>[^']+)' in cache directory")
_URLS = (
    re.compile(rf"https://codeload\.github\.com/{_OWNER}/{_REPO}/tar\.gz/{_SHA}"),
    re.compile(rf"https://api\.github\.com/repos/{_OWNER}/{_REPO}/tarball/{_SHA}"),
)


class _Readable(Protocol):
    def read(self, amt: int, /) -> bytes: ...


class FetchError(Exception):
    """One archive could not be fetched; the fill moves on to the next."""


@dataclass(frozen=True)
class ActionRef:
    owner: str
    repo: str
    sha: str

    @property
    def url(self) -> str:
        return f"https://codeload.github.com/{self.owner}/{self.repo}/tar.gz/{self.sha}"


Fetcher = Callable[[str, int], bytes]


def say(message: str) -> None:
    print(f"hstack action cache: {message}", flush=True)


def archive_path(cache: Path, ref: ActionRef) -> Path:
    """The exact file the runner looks up: ``ResolvedNameWithOwner`` with ``/`` -> ``_``, then ``<sha>.tar.gz``."""
    return cache / f"{ref.owner}_{ref.repo}" / f"{ref.sha}.tar.gz"


def ref_from_url(url: str) -> ActionRef | None:
    for pattern in _URLS:
        match = pattern.fullmatch(url)
        if match and match["repo"] not in {".", ".."}:
            return ActionRef(match["owner"], match["repo"], match["sha"])
    return None


def parse_worker_log(text: str) -> tuple[list[ActionRef], list[str], list[str]]:
    """(archives the job downloaded, archives it found in the cache, download URLs not understood)."""
    refs: list[ActionRef] = []
    unknown: list[str] = []
    for match in _SAVE.finditer(text):
        ref = ref_from_url(match["url"])
        if ref is None:
            unknown.append(match["url"])
        elif ref not in refs:
            refs.append(ref)
    return refs, [m["path"] for m in _FOUND.finditer(text)], unknown


def _mtime_size(path: Path) -> tuple[float, int] | None:
    """A file another runner's hook may delete between listing and reading reads as absent, not as a crash."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_mtime, info.st_size


def newest_worker_log(runner_dir: Path) -> Path | None:
    stamped = [(st[0], p) for p in (runner_dir / "_diag").glob("Worker_*.log") if (st := _mtime_size(p))]
    return max(stamped)[1] if stamped else None


def runner_dir_from_env() -> Path | None:
    """``RUNNER_TEMP`` is ``<runner>/<work folder>/_temp``; hstack registers with ``--work _work``."""
    temp = os.environ.get("RUNNER_TEMP", "")
    if not temp:
        return None
    candidate = Path(temp).parent.parent
    return candidate if (candidate / "_diag").is_dir() else None


def fetch_public(url: str, max_bytes: int) -> bytes:
    """GET ``url`` with NO credentials; a private repository answers 404 and is skipped."""
    request = urllib.request.Request(url, headers={"User-Agent": "hstack-runner-action-cache"})
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            return _read_bounded(response, max_bytes)
    except urllib.error.HTTPError as exc:
        raise FetchError(f"HTTP {exc.code} (a private action is skipped; no token is ever used)") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise FetchError(f"network error: {exc}") from exc


def _read_bounded(response: _Readable, max_bytes: int) -> bytes:
    data = bytearray()
    while chunk := response.read(CHUNK):
        data.extend(chunk)
        if len(data) > max_bytes:
            raise FetchError(f"archive exceeds the {max_bytes}-byte cap")
    return bytes(data)


def place_archive(cache: Path, ref: ActionRef, fetch: Fetcher, max_bytes: int) -> Path:
    """Download into a temp file in the TARGET directory, then rename: the runner never sees a partial file."""
    data = fetch(ref.url, max_bytes)
    if len(data) > max_bytes:
        raise FetchError(f"archive exceeds the {max_bytes}-byte cap")
    if not data.startswith(GZIP_MAGIC):
        raise FetchError("the response is not a gzip archive")
    final = archive_path(cache, ref)
    final.parent.mkdir(mode=0o700, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=final.parent, prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, final)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return final


def _archives(cache: Path) -> list[Path]:
    return [p for d in cache.iterdir() if d.is_dir() and not d.name.startswith(".") for p in d.glob("*.tar.gz")]


def evict(cache: Path, max_total: int, now: float, fresh: frozenset[Path] = frozenset()) -> list[Path]:
    """Drop stale partial downloads, then the oldest archives until the cache fits ``max_total``.

    ``fresh`` are the archives this fill just placed: they go LAST whatever their mtime, so a fill
    never evicts its own download while an older archive is left (hstack#4541). The cap still holds:
    if the fresh archives alone exceed it, they go too.
    """
    removed: list[Path] = []
    for part in cache.glob("*/.tmp-*.part"):
        stamp = _mtime_size(part)
        if stamp and now - stamp[0] > STALE_PART_SECONDS:
            part.unlink(missing_ok=True)
            removed.append(part)
    entries = sorted((p in fresh, st[0], st[1], p) for p in _archives(cache) if (st := _mtime_size(p)))
    total = sum(size for _, _, size, _ in entries)
    for _, _, size, path in entries:
        if total <= max_total:
            break
        path.unlink(missing_ok=True)
        removed.append(path)
        total -= size
    return removed


def touch_hits(cache: Path, found: list[str]) -> int:
    """Refresh the age of every archive the job read from the cache, so eviction drops unused ones first."""
    root = cache.resolve()
    touched = 0
    for raw in found:
        path = Path(raw)
        if path.is_file() and path.resolve().is_relative_to(root):
            os.utime(path)
            touched += 1
    return touched


def fill_cache(cache: Path, log_text: str, fetch: Fetcher, limits: tuple[int, int, float]) -> dict[str, int]:
    max_archive, max_total, deadline = limits
    refs, found, unknown = parse_worker_log(log_text)
    counts = {"cached": 0, "present": 0, "skipped": len(unknown), "evicted": 0}
    for url in unknown:
        say(f"skipped a download URL this script does not map to a cache file: {url}")
    # Hits are touched BEFORE anything is placed, and what is placed is passed to ``evict`` as
    # fresh: touched after, the hits were newer than the download, which a full cache then evicted
    # in this same fill, so every later job downloaded it again (hstack#4541).
    touch_hits(cache, found)
    placed: set[Path] = set()
    for ref in refs:
        if archive_path(cache, ref).is_file():
            counts["present"] += 1
        elif time.monotonic() > deadline:
            say(f"deadline reached; {ref.owner}/{ref.repo}@{ref.sha} is left for a later job")
            counts["skipped"] += 1
        elif _fill_one(cache, ref, fetch, max_archive):
            counts["cached"] += 1
            placed.add(archive_path(cache, ref))
        else:
            counts["skipped"] += 1
    counts["evicted"] = len(evict(cache, max_total, time.time(), frozenset(placed)))
    return counts


def _fill_one(cache: Path, ref: ActionRef, fetch: Fetcher, max_archive: int) -> bool:
    try:
        place_archive(cache, ref, fetch, max_archive)
    except (FetchError, OSError) as exc:
        say(f"skipped {ref.owner}/{ref.repo}@{ref.sha}: {exc}")
        return False
    return True


def ensure_private_dir(path: Path) -> None:
    """Create ``path`` mode 700, then refuse one this user does not own or others may write to.

    Every archive in it is unpacked and EXECUTED by the next job, so a directory another user can
    write to is a way to run code in somebody else's CI.
    """
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.getuid():
        raise SystemExit(f"{path} is owned by uid {info.st_uid}, not this user ({os.getuid()}); refusing to use it")
    if info.st_mode & 0o022:
        raise SystemExit(f"{path} is group- or world-writable (mode {oct(info.st_mode & 0o777)}); refusing to use it")


def _install_file(source: Path, target: Path) -> None:
    data = source.read_bytes()
    if target.is_file() and target.read_bytes() == data:
        target.chmod(0o700)
        return
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(tmp_name, 0o700)
    os.replace(tmp_name, target)


def prepare(cache: Path) -> Path:
    """Create the cache and install the hook pair; return the hook path for ``ACTIONS_RUNNER_HOOK_JOB_COMPLETED``."""
    if not cache.is_absolute():
        raise SystemExit(f"the cache directory must be an absolute path; got {cache}")
    if _UNSAFE_PATH.search(str(cache)):
        raise SystemExit(
            f"the cache directory {str(cache)!r} contains whitespace, a quote, a dollar or a backslash; the runner"
            " starts the hook under it as an unquoted 'bash -e <path>', so a space would fail every job"
        )
    ensure_private_dir(cache)
    hooks = cache / HOOK_DIR
    ensure_private_dir(hooks)
    here = Path(__file__).resolve().parent
    for name in (Path(__file__).name, HOOK_NAME):
        if not (here / name).is_file():
            raise SystemExit(f"{here / name} is missing; it ships beside this script")
        _install_file(here / name, hooks / name)
    return hooks / HOOK_NAME


def env_records(cache: Path) -> dict[str, str]:
    return {CACHE_ENV: str(cache), HOOK_ENV: str(cache / HOOK_DIR / HOOK_NAME)}


def merge_env_records(text: str, records: dict[str, str]) -> str | None:
    """``text`` with each missing record appended; None when nothing changes. Refuses a conflicting value."""
    present: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            present[key.strip()] = value
    missing = []
    for key, value in records.items():
        if key in present and present[key] != value:
            raise SystemExit(f".env already sets {key} to a different value; refusing to override it")
        if key not in present:
            missing.append(f"{key}={value}\n")
    if not missing:
        return None
    prefix = text if not text or text.endswith("\n") else text + "\n"
    return prefix + "".join(missing)


def enable(runner_dir: Path, cache: Path) -> bool:
    """Prepare the cache and add its records to ``<runner>/.env``; True when ``.env`` changed."""
    if not (runner_dir / ".runner").is_file():
        raise SystemExit(f"{runner_dir} has no .runner file, so it is not a configured runner directory")
    env_file = runner_dir / ".env"
    if env_file.is_symlink() or (env_file.exists() and not env_file.is_file()):
        raise SystemExit(f"{env_file} is not a regular file; refusing to write through it")
    prepare(cache)
    text = env_file.read_text(encoding="utf-8") if env_file.exists() else ""
    merged = merge_env_records(text, env_records(cache))
    if merged is None:
        return False
    mode = env_file.stat().st_mode & 0o777 if env_file.exists() else 0o600
    fd, tmp_name = tempfile.mkstemp(dir=runner_dir, prefix=".env.hstack-")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(merged)
    os.chmod(tmp_name, mode)
    os.replace(tmp_name, env_file)
    return True


def run_fill(args: argparse.Namespace, fetch: Fetcher = fetch_public) -> int:
    cache_raw = args.cache_dir or os.environ.get(CACHE_ENV, "")
    runner_dir = Path(args.runner_dir) if args.runner_dir else runner_dir_from_env()
    if not cache_raw or not Path(cache_raw).is_dir():
        say(f"no cache directory ({CACHE_ENV}={cache_raw or '<unset>'}); nothing filled")
        return 1
    log = newest_worker_log(runner_dir) if runner_dir else None
    if log is None:
        say(f"no Worker log found (runner directory: {runner_dir or 'unknown; RUNNER_TEMP unset'}); nothing filled")
        return 1
    deadline = time.monotonic() + args.deadline_seconds
    limits = (args.max_archive_bytes, args.max_total_bytes, deadline)
    counts = fill_cache(Path(cache_raw), log.read_text(encoding="utf-8", errors="replace"), fetch, limits)
    say(", ".join(f"{k} {v}" for k, v in counts.items()))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    fill = sub.add_parser("fill", help="cache the archives the runner's last job downloaded")
    fill.add_argument("--cache-dir", help=f"default: ${CACHE_ENV}")
    fill.add_argument("--runner-dir", help="default: derived from $RUNNER_TEMP")
    fill.add_argument("--max-archive-bytes", type=int, default=MAX_ARCHIVE_BYTES)
    fill.add_argument("--max-total-bytes", type=int, default=MAX_TOTAL_BYTES)
    fill.add_argument("--deadline-seconds", type=float, default=DEADLINE_SECONDS)
    prep = sub.add_parser("prepare", help="create the cache directory and install the hook")
    prep.add_argument("--cache-dir", required=True)
    en = sub.add_parser("enable", help="prepare, then add the records to an existing runner's .env")
    en.add_argument("--runner-dir", required=True)
    en.add_argument("--cache-dir", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "fill":
        return run_fill(args)
    if args.command == "prepare":
        print(prepare(Path(args.cache_dir)))
        return 0
    changed = enable(Path(args.runner_dir), Path(args.cache_dir))
    outcome = "updated; restart its listener when idle" if changed else "already carries both records"
    say(f"{args.runner_dir}/.env {outcome}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
