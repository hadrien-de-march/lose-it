"""Split out of ``gh_cache_proxy`` to keep both under the size cap (#1489); ``gh_cache_proxy`` re-
exports these names.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

# Split across sibling modules (size cap, #1489). Loaded by path (tests, a rendered copy) this directory
# is not on sys.path yet, so put it there before importing them.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from gh_cache_proxy_argv import (  # noqa: E402 -- sibling split of gh_cache_proxy (#1489)
    _BUDGET_PROBE_INTERVAL_S,
    _MAX_ENTRIES,
    _MAX_REQUEST_BYTES,
    LOG,
    JsonObj,
)
from gh_cache_proxy_core import (  # noqa: E402 -- sibling split of gh_cache_proxy (#1489)
    GhCacheProxy,
)


class GhCacheServer:
    """Owns the Unix-socket listener and dispatches ops to ``GhCacheProxy``."""

    def __init__(
        self,
        proxy: GhCacheProxy,
        socket_path: Path,
        *,
        enable_budget_probe: bool = True,
    ) -> None:
        self._proxy = proxy
        self._socket_path = socket_path
        self._server: asyncio.base_events.Server | None = None
        self._budget_task: asyncio.Task[None] | None = None
        self._shutdown_event = asyncio.Event()
        # Tests disable the background probe via this flag so the
        # ``FakeRunner`` queue is not consumed by an out-of-band
        # ``gh api rate_limit`` call.
        self._enable_budget_probe = enable_budget_probe

    async def start(self) -> None:
        # Best-effort: remove a stale socket file from a prior crash.
        # If a daemon is already listening, ``start_unix_server`` raises
        # OSError, which we surface to the caller.
        if self._socket_path.exists():
            try:
                self._socket_path.unlink()
            except OSError as exc:
                raise RuntimeError(
                    f"gh-cache: could not remove stale socket {self._socket_path}: {exc}"
                ) from exc
        self._socket_path.parent.mkdir(parents=True, exist_ok=True)
        self._server = await asyncio.start_unix_server(self._handle_client, path=str(self._socket_path))
        # Permissive enough for "same user, different shell" but not
        # world-writable. The socket lives in TMPDIR which is per-user
        # on macOS, so 0o600 is appropriate.
        try:
            os.chmod(self._socket_path, 0o600)
        except OSError:
            # Non-fatal: socket exists; chmod is defense-in-depth only.
            pass
        LOG.info("gh-cache: listening on %s", self._socket_path)
        if self._enable_budget_probe:
            # Kick off a one-shot probe at startup so the budget state is
            # populated before the first miss. Then a periodic refresh.
            self._budget_task = asyncio.create_task(self._budget_loop())

    async def serve_forever(self) -> None:
        assert self._server is not None
        async with self._server:
            done, pending = await asyncio.wait(
                [
                    asyncio.create_task(self._server.serve_forever(), name="serve_forever"),
                    asyncio.create_task(self._shutdown_event.wait(), name="shutdown_wait"),
                ],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for ended in await asyncio.gather(*pending, return_exceptions=True):
                if isinstance(ended, Exception):  # a cancelled task ends with CancelledError, which is not one
                    LOG.error("gh-cache: a task failed while the server stopped", exc_info=ended)

    async def stop(self) -> None:
        self._shutdown_event.set()
        if self._budget_task is not None:
            self._budget_task.cancel()
            try:
                await self._budget_task
            except asyncio.CancelledError:
                pass
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        try:
            self._socket_path.unlink()
        except FileNotFoundError:
            pass

    # ------------------------------------------------------------------
    # Client dispatch
    # ------------------------------------------------------------------

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            line = await reader.readline()
            if not line:
                return
            await self._write_response(writer, await self._response_for_request_line(line))
        except Exception as exc:  # pragma: no cover - defensive
            LOG.exception("gh-cache: handler crashed")
            try:
                await self._write_response(writer, self._error_response(f"handler crashed: {exc}"))
            except Exception:  # why: the crash itself is logged above
                LOG.debug("gh-cache: the client did not get the crash answer", exc_info=True)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # why: the client has its answer or has left
                LOG.debug("gh-cache: closing the client connection failed", exc_info=True)

    async def _response_for_request_line(self, line: bytes) -> JsonObj:
        if len(line) > _MAX_REQUEST_BYTES:
            return self._error_response(f"request exceeded {_MAX_REQUEST_BYTES} bytes")
        try:
            req: JsonObj = json.loads(line)
        except json.JSONDecodeError as exc:
            return self._error_response(f"invalid JSON request: {exc}")
        return await self._dispatch(req)

    async def _dispatch(self, req: JsonObj) -> JsonObj:
        op = req.get("op")
        if op == "exec":
            return await self._dispatch_exec(req)
        if op == "stats":
            return self._proxy.handle_stats()
        if op == "flush":
            raw_glob = req.get("key_glob")
            if raw_glob is not None and not isinstance(raw_glob, str):
                return self._error_response("'key_glob' must be a string")
            return self._proxy.handle_flush(raw_glob)
        if op == "shutdown":
            self._shutdown_event.set()
            return {"rc": 0, "stdout": "shutting down\n", "stderr": "", "cached": False, "age_s": 0.0, "key": ""}
        return self._error_response(f"unknown op {op!r}")

    async def _dispatch_exec(self, req: JsonObj) -> JsonObj:
        raw_argv = req.get("argv") or []
        if not isinstance(raw_argv, list) or not all(isinstance(t, str) for t in raw_argv):
            return self._error_response("'argv' must be a list of strings")
        argv: list[str] = list(raw_argv)
        ttl_override: int | None = None
        raw_ttl = req.get("ttl_s")
        if raw_ttl is not None:
            if not isinstance(raw_ttl, (int, str)):
                return self._error_response("'ttl_s' must be an integer")
            try:
                ttl_override = int(raw_ttl)
            except (TypeError, ValueError):
                return self._error_response("'ttl_s' must be an integer")
        bypass = bool(req.get("bypass", False))
        return await self._proxy.handle_exec(argv, ttl_override_s=ttl_override, bypass=bypass)

    @staticmethod
    def _error_response(message: str) -> JsonObj:
        return {
            "rc": 2,
            "stdout": "",
            "stderr": f"gh-cache: {message}",
            "cached": False,
            "age_s": 0.0,
            "key": "",
        }

    async def _write_response(self, writer: asyncio.StreamWriter, payload: JsonObj) -> None:
        line = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
        writer.write(line)
        try:
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError):  # why: nobody waits for this answer any more
            LOG.debug("gh-cache: the client left before its answer", exc_info=True)

    async def _budget_loop(self) -> None:
        # Initial probe.
        try:
            await self._proxy.probe_budget()
        except Exception:  # pragma: no cover - defensive
            LOG.exception("gh-cache: initial budget probe failed")
        while not self._shutdown_event.is_set():
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=self._proxy._budget_probe_interval_s)
                return
            except TimeoutError:
                pass
            try:
                await self._proxy.probe_budget()
            except Exception:  # pragma: no cover - defensive
                LOG.exception("gh-cache: periodic budget probe failed")


def _read_hstack_repo_field(yaml_path: Path, field: str) -> str | None:
    """Extract a ``repo.<field>`` value from a ``.hstack.yaml`` file.

    Returns None when the file is missing or the ``repo:`` block does
    not contain that field. Raises ``RuntimeError`` when the file exists
    but cannot be read so socket-resolution failures stay loud instead
    of silently collapsing into the same path as "missing key".

    Zero-deps regex parser: matches ``  <field>: "value"`` inside the
    ``repo:`` block — the canonical shape every consumer follows.

    ``field`` is the bare yaml key (e.g. ``"slug"``,
    ``"env_var_prefix"``).
    """
    try:
        text = yaml_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError(f"gh-cache: failed to read {yaml_path}: {exc}") from exc
    in_repo = False
    field_re = re.compile(r"^\s+" + re.escape(field) + r":\s*(.+?)\s*$")
    for raw in text.splitlines():
        if not in_repo:
            if raw.strip() == "repo:":
                in_repo = True
            continue
        # First non-indented non-empty line ends the ``repo:`` block.
        if raw and not raw[0].isspace():
            break
        m = field_re.match(raw.rstrip("\n"))
        if m:
            return m.group(1).strip().strip("'\"")
    return None


def _read_hstack_repo_slug(yaml_path: Path) -> str | None:
    """Convenience wrapper preserving the prior name for backwards-
    compat with external callers (and tests)."""
    return _read_hstack_repo_field(yaml_path, "slug")


_REPO_ENV_VAR_NAME = re.compile(r"[A-Z][A-Z0-9_]*_REPO")


def repo_env_vars(env: Mapping[str, str]) -> tuple[str, ...]:
    """Every ``<PREFIX>_REPO`` in ``env`` holding an absolute path, in scan order.

    Enumerated, never a fixed list of names (hstack#1675): a fixed list goes
    stale as peers are added, and ``hstack sync`` rewrites each donor prefix to
    the consumer one, so a TVM render named ``TVM_REPO`` twice and dropped a
    peer. ``HSTACK_REPO`` first, the rest in byte order -- the order
    ``gh-cache-daemon.sh`` and ``gh-cached`` use, so all three pick one socket.
    """
    named = sorted(
        name
        for name, value in env.items()
        if name != "HSTACK_REPO" and _REPO_ENV_VAR_NAME.fullmatch(name) and value.startswith("/")
    )
    head = ("HSTACK_REPO",) if env.get("HSTACK_REPO", "").startswith("/") else ()
    return (*head, *named)


def default_socket_path(
    repo_path: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> Path:
    """Compute the default socket path used by clients + daemon.

    Resolution order:
    1. ``HSTACK_GH_CACHE_SOCK`` (env override; absolute path).
    2. Explicit ``repo_path`` argument.
    3. **PWD-matching ``*_REPO``**: the ``$<PREFIX>_REPO`` env var
       whose value is a prefix of the current working directory.
       When multiple match (nested repos), the LONGEST prefix wins.
    4. Walk up ``cwd`` looking for ``.hstack.yaml`` — when found,
       try to use the canonical ``$<SLUG_UPPER>_REPO`` env var path
       (so worktrees of $HSTACK_REPO share its socket regardless of
       where they live). Falls back to the discovered yaml
       directory when no env var matches the slug (#649 follow-up
       MEDIUM).
    5. First non-empty ``*_REPO`` env var in ``repo_env_vars`` order
       (legacy fallback).
    6. ``cwd`` itself.

    Final socket = ``<TMPDIR>/hstack-gh-cache-<repo-key>.sock`` where
    ``repo-key`` is sha1(repo) first 12 hex chars (matches the
    worktree-claim convention so siblings in the same checkout share
    a daemon).
    """
    env = env if env is not None else os.environ
    override = env.get("HSTACK_GH_CACHE_SOCK")
    if override:
        return Path(override)
    here = cwd if cwd is not None else os.getcwd()
    repo = (
        repo_path
        or _repo_env_matching_pwd(env, here)
        or _repo_from_hstack_yaml(env, here)
        or _first_repo_env(env)
        or here
    )
    digest = hashlib.sha1(repo.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]
    tmpdir = env.get("TMPDIR") or "/tmp"
    return Path(tmpdir) / f"hstack-gh-cache-{digest}.sock"


def _repo_env_matching_pwd(env: Mapping[str, str], here: str) -> str | None:
    """PWD-matching: the ``*_REPO`` value ``here`` is inside; the longest prefix wins."""
    repo: str | None = None
    longest = -1
    for var in repo_env_vars(env):
        val = env.get(var)
        if val and (here == val or here.startswith(val.rstrip("/") + "/")):
            if len(val) > longest:
                repo = val
                longest = len(val)
    return repo


def _repo_from_hstack_yaml(env: Mapping[str, str], here: str) -> str | None:
    """The canonical checkout of the nearest enclosing ``.hstack.yaml``, else that yaml's directory.

    Walk up looking for .hstack.yaml. When found, try to
    promote to the canonical ``$<PREFIX>_REPO`` env var path
    so a worktree of a tracked repo lands on the SAME
    socket as the canonical checkout (sibling worktrees
    share cache). Prefer ``repo.env_var_prefix`` (the
    canonical shell-snapshot prefix), fall back to
    ``repo.slug.upper()`` if the prefix field is absent
    (older yamls). If no env var matches, fall back to the
    discovered yaml directory.
    """
    probe = Path(here).resolve()
    for candidate in (probe, *probe.parents):
        yaml = candidate / ".hstack.yaml"
        if not yaml.is_file():
            continue
        prefix = _read_hstack_repo_field(yaml, "env_var_prefix")
        if not prefix:
            slug = _read_hstack_repo_field(yaml, "slug")
            if slug:
                prefix = slug.upper()
        canonical = env.get(f"{prefix.upper()}_REPO") if prefix else None
        return canonical or str(candidate)
    return None


def _first_repo_env(env: Mapping[str, str]) -> str | None:
    """Legacy first-match fallback: the first non-empty ``*_REPO`` in ``repo_env_vars`` order."""
    for var in repo_env_vars(env):
        val = env.get(var)
        if val:
            return val
    return None


def _add_tuning_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--max-entries",
        type=int,
        default=_MAX_ENTRIES,
        help="Cache capacity (LRU eviction).",
    )
    parser.add_argument(
        "--budget-probe-interval-s",
        type=int,
        default=_BUDGET_PROBE_INTERVAL_S,
        help="Seconds between background rate-limit probes.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Log per-request to stderr.",
    )
