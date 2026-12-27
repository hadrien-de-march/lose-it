"""Split out of pr_writer_lease to keep both under the size cap (#1489); pr_writer_lease re-exports
these names.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import math
import os
import re
import socket
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass
from types import ModuleType
from typing import Any

DEFAULT_TTL_SECONDS = 6 * 60 * 60


TTL_SECONDS_ENV = "HSTACK_PR_WRITER_LEASE_TTL_SECONDS"


DEFAULT_MUTEX_TIMEOUT_SECONDS = 10.0


_DEFAULT_GIT_PROBE_TIMEOUT_SECONDS = 30.0


def _seam() -> ModuleType:
    """``codex_own_pr.pr_writer_lease``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.pr_writer_lease")


def _parse_git_probe_timeout() -> float:
    """Parse ``HSTACK_GIT_PROBE_TIMEOUT_SECONDS`` at import, tolerating a
    malformed override.

    A bad value (e.g. ``30s``) must NOT raise during import and crash the daemon
    before it can start or emit a contextual error (hstack#1415). Fall back to
    the default with a named, actionable stderr warning naming the env var and
    the bad value, per the fail-loud/actionable-error contract.
    """
    raw = os.environ.get("HSTACK_GIT_PROBE_TIMEOUT_SECONDS")
    if raw is None:
        return _DEFAULT_GIT_PROBE_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = None
    if value is None or not math.isfinite(value) or value <= 0:
        sys.stderr.write(
            "pr_writer_lease: HSTACK_GIT_PROBE_TIMEOUT_SECONDS="
            f"{raw!r} is not a finite positive number of seconds; falling back to "
            f"the {_DEFAULT_GIT_PROBE_TIMEOUT_SECONDS}s default.\n"
        )
        return _DEFAULT_GIT_PROBE_TIMEOUT_SECONDS
    return value


GIT_PROBE_TIMEOUT_SECONDS = _parse_git_probe_timeout()


HEARTBEAT_LOOP_DEFAULT_INTERVAL_SECONDS = 300.0


# Empty digest dirs YOUNGER than this grace window are never pruned: a
# concurrent ``_acquire_mutex`` may have just ``makedirs``-ed the digest dir
# but not yet ``mkdir``-ed the mutex inside it (hstack#1168). One hour is far
# beyond any legitimate makedirs->mkdir gap while still keeping the store
# bounded between daemon startups.
PRUNE_EMPTY_DIGEST_DIR_GRACE_SECONDS = 60 * 60


# Distinct exit codes so callers/logs can tell WHY the loop stopped without
# parsing messages. 0 = lease gone or taken over (clean end of ownership);
# 1/2/75 stay reserved for the existing generic-error/usage/conflict paths.
HEARTBEAT_LOOP_EXIT_OWNER_DEAD = 3


HEARTBEAT_LOOP_EXIT_DEADLINE = 4


LEASE_TOKEN_ENV = "HSTACK_PR_WRITER_LEASE_TOKEN"


LEASE_PR_ENV = "HSTACK_PR_WRITER_LEASE_PR"


LEASE_REPO_ENV = "HSTACK_PR_WRITER_LEASE_REPO"


LEASE_PATH_ENV = "HSTACK_PR_WRITER_LEASE_PATH"


ACQUIRE_FAILED_ENV = "HSTACK_PR_WRITER_LEASE_ACQUIRE_FAILED"


# Handoff protocol fields (hstack#1684, ``pr_writer_lease_handoff``). The
# request id and the reservation are claim secrets on a par with the token.
HANDOFF_REQUEST_KEY = "handoff_request"


RESERVED_FOR_KEY = "reserved_for"


_SUBPROCESS_RUN = subprocess.run


_SCP_LIKE_REMOTE_RE = re.compile(r"^(?:(?P<user>[^@/:]+)@)?(?P<host>[^:/]+):(?P<path>.+)$")


logger = logging.getLogger(__name__)


class LeaseConflict(RuntimeError):
    """Raised when a live writer lease already exists."""

    def __init__(self, metadata: dict[str, Any]) -> None:
        self.metadata = metadata
        super().__init__(format_holder(metadata))


class LeaseNotOwned(RuntimeError):
    """Raised when a token does not match the active lease."""


class LeaseNotShared(RuntimeError):
    """Raised when a new lease could not be written to GitHub: it was given back, and the caller has none."""


class PRResolutionError(RuntimeError):
    """Raised when ``guard-push`` cannot determine open-PR state."""


@dataclass(frozen=True)
class PRWriterLease:
    pr_number: int
    repo_root: str
    path: str
    token: str
    metadata: dict[str, Any]


#: ``init``/``launchd``. NEVER a legitimate lease owner, and uniquely
#: destructive as one: every liveness probe in this module ultimately asks
#: ``os.kill(pid, 0)``, and for PID 1 that raises ``PermissionError`` — which
#: both :func:`_pid_alive` and :func:`_lease_owner_definitely_dead` read as
#: "process exists, owned by another user, assume alive". A lease recording it
#: was therefore IMMORTAL: it never expired by TTL (``_lease_is_live`` then
#: fell back to ``_pid_alive`` once the TTL lapsed, removed by hstack#1681,
#: and that answer was permanently True), and ``sweep-broken-pid-leases`` — the tool whose entire job is this
#: situation — cannot see it either, for the same reason. The only way out is
#: an operator renaming the lease directory by hand.
#:
#: Observed twice in two days on QTP (#5695 and #5710, both
#: ``--owner-pid 1``), the second still holding a merge-ready PR seven hours
#: past a six-hour TTL. The acquiring caller is always a DESCENDANT of init and
#: so can never legitimately be init, which makes this cheap to refuse at the
#: door rather than diagnose from a stuck PR.
_INIT_PID = 1


def _now() -> float:
    return time.time()


def _hostname() -> str:
    return socket.gethostname()


def _base_dir() -> str:
    override = os.environ.get("HSTACK_PR_WRITER_LEASE_DIR", "").strip()
    if override:
        return os.path.expanduser(override)
    return os.path.join(os.path.expanduser("~"), ".hstack", "pr-writer-leases")


def _detect_repo_root(start: str | None = None) -> str:
    cwd = os.path.realpath(start or os.getcwd())
    try:
        result = _seam()._SUBPROCESS_RUN(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            check=False,
            capture_output=True,
            text=True,
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return cwd
    root = result.stdout.strip()
    if result.returncode == 0 and root:
        return os.path.realpath(root)
    return cwd


def _repo_identity(repo_root: str) -> tuple[str, str, str]:
    real_root = os.path.realpath(repo_root)
    return real_root, _origin_url(real_root), _git_common_dir(real_root)


def _git_probe(real_root: str, args: list[str], what: str) -> subprocess.CompletedProcess[str]:
    """Run ``git -C real_root <args>``; a timeout or launch failure is an OSError naming ``what``."""
    try:
        return _seam()._SUBPROCESS_RUN(
            ["git", "-C", real_root, *args],
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            check=False,
            text=True,
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"timed out resolving {what} for {real_root}") from exc
    except OSError as exc:
        raise OSError(f"failed to resolve {what} for {real_root}: {exc}") from exc


def _origin_url(real_root: str) -> str:
    """The ``origin`` URL; ``""`` only when git proves there is no ``origin`` remote."""
    origin_result = _git_probe(real_root, ["remote", "get-url", "origin"], "git origin")
    if origin_result.returncode == 0:
        return origin_result.stdout.strip()
    origin_stderr = (origin_result.stderr or "").strip()
    remote_result = _seam()._SUBPROCESS_RUN(
        ["git", "-C", real_root, "remote"],
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        check=False,
        text=True,
        timeout=GIT_PROBE_TIMEOUT_SECONDS,
    )
    remotes = set(remote_result.stdout.splitlines()) if remote_result.returncode == 0 else set()
    if "origin" not in remotes and remote_result.returncode == 0:
        return ""
    detail = f": {origin_stderr}" if origin_stderr else ""
    raise OSError(
        f"failed to resolve git origin for {real_root}: "
        f"git remote get-url exited {origin_result.returncode}{detail}"
    )


def _git_common_dir(real_root: str) -> str:
    git_result = _git_probe(real_root, ["rev-parse", "--git-common-dir"], "git common dir")
    if git_result.returncode != 0:
        stderr = (git_result.stderr or "").strip()
        detail = f": {stderr}" if stderr else ""
        raise OSError(
            f"failed to resolve git common dir for {real_root}: "
            f"git rev-parse exited {git_result.returncode}{detail}"
        )
    git_common_dir = git_result.stdout.strip()
    if not git_common_dir:
        raise OSError(f"failed to resolve git common dir for {real_root}: empty output")
    return os.path.realpath(os.path.join(real_root, git_common_dir))


def _canonical_origin_url(origin_url: str) -> str:
    raw = origin_url.strip()
    if not raw:
        return ""
    host = ""
    path = ""
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.hostname or "").lower()
        path = parsed.path.strip("/")
    else:
        match = _SCP_LIKE_REMOTE_RE.match(raw)
        if not match:
            return raw
        host = match.group("host").lower()
        path = match.group("path").strip("/")
    if host == "ssh.github.com":
        host = "github.com"
    if host == "github.com" and path:
        normalized_path = path.removesuffix(".git").strip("/")
        parts = normalized_path.split("/")
        if len(parts) >= 2 and parts[0] and parts[1]:
            return f"github.com/{parts[0].lower()}/{parts[1].lower()}"
    return raw


def _digest_identity(identity: str) -> str:
    return hashlib.sha1(identity.encode()).hexdigest()[:16]


def _github_legacy_origin_identities(canonical_origin: str) -> list[str]:
    parts = canonical_origin.split("/")
    if len(parts) != 3 or parts[0] != "github.com" or not parts[1] or not parts[2]:
        return []
    owner = parts[1]
    repo = parts[2]
    return [
        f"https://github.com/{owner}/{repo}",
        f"https://github.com/{owner}/{repo}.git",
        f"git@github.com:{owner}/{repo}",
        f"git@github.com:{owner}/{repo}.git",
        f"ssh://git@github.com/{owner}/{repo}",
        f"ssh://git@github.com/{owner}/{repo}.git",
        f"ssh://git@ssh.github.com:443/{owner}/{repo}",
        f"ssh://git@ssh.github.com:443/{owner}/{repo}.git",
    ]


def repo_digests(repo_root: str) -> list[str]:
    real_root, origin_url, git_common_dir = _repo_identity(repo_root)
    identities = [_canonical_origin_url(origin_url)] if origin_url else [git_common_dir or real_root]
    if origin_url:
        identities.extend(_github_legacy_origin_identities(identities[0]))
    raw_origin = origin_url.strip()
    if raw_origin and raw_origin not in identities:
        identities.append(raw_origin)
    digests: list[str] = []
    for identity in identities:
        digest = _digest_identity(identity)
        if digest not in digests:
            digests.append(digest)
    return digests


def repo_digest(repo_root: str) -> str:
    return repo_digests(repo_root)[0]


def _metadata_path(path: str) -> str:
    return os.path.join(path, "lease.json")


def _read_lease_json(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as exc:
        raise OSError(f"failed to parse lease metadata at {path}: {exc}") from exc
    except OSError as exc:
        raise OSError(f"failed to read lease metadata at {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise OSError(f"lease metadata at {path} is not a JSON object")
    return data


def format_holder(metadata: dict[str, Any]) -> str:
    if not metadata:
        return "unknown writer"
    owner = metadata.get("owner") or "unknown"
    engine = metadata.get("engine") or "unknown"
    kind = metadata.get("holder_kind") or "unknown"
    pid = metadata.get("pid") or "?"
    host = metadata.get("host") or "?"
    acquired = metadata.get("acquired_at_iso") or metadata.get("acquired_at") or "?"
    return (
        f"PR #{metadata.get('pr_number', '?')} writer lease is held by "
        f"{owner} ({engine}/{kind}) pid={pid} host={host} since={acquired}"
    )
