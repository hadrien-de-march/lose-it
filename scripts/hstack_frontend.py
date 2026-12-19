#!/usr/bin/env python3
"""Local read-only web dashboard for the codex + claude own-pr daemons.

Binds to ``127.0.0.1`` only (loopback boundary; no auth). Serves a
single auto-refreshing HTML page that surfaces the global
``USER DECISION REQUIRED`` queue and per-repo daemon health for every
codex/claude PR daemon state directory the operator has on disk.

Data is read directly from the daemons' on-disk state files; the
dashboard never invokes ``gh`` or any other network call. Falls back to
``None`` (i.e. "unknown" in the UI) whenever a file is missing or
unparseable rather than crashing — a half-written state directory must
not take the whole dashboard down.

Discovery: globs ``~/.codex/*-pr-daemon`` and ``~/.claude/*-pr-daemon``.
For each, the script walks immediate sub-directories that contain a
``last_pulse`` file (codex per-instance state dirs) or, for claude, the
flat layout described in ``scripts/claude-own-pr-daemon.sh``.

Stdlib only. No external dependencies — package as a single script
that runs from any python3.12 interpreter.

Routes:
    GET /             dashboard HTML (auto-refreshes /api/state every 10s)
    GET /api/state    JSON snapshot for the JS renderer
    GET /healthz      plaintext "ok\\n" for smoke tests / external probes

Run:
    python3 -m hstack_frontend                # default port 8765
    HSTACK_FRONTEND_PORT=9999 python3 -m hstack_frontend
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import socket
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence

# The dashboard is split across sibling modules (size cap, #1489). Loaded by path (tests, the dashboard
# package's delegate) this directory is not on sys.path yet, so put it there before importing them.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from hstack_frontend_collect import (  # noqa: E402 -- after the sys.path bootstrap above
    _collect_user_decisions,
    _dedupe_user_decisions,
    _guess_gh_slug,
    _worktree_lock_heartbeat_index,
    _worktree_lock_heartbeat_mtime,
    collect_claude_repo,
    collect_codex_repo,
)
from hstack_frontend_discovery import (  # noqa: E402 -- after the sys.path bootstrap above
    _codex_supervisors,
    discover_claude_state_dirs,
    discover_codex_state_dirs,
)
from hstack_frontend_page_head import _INDEX_HTML_HEAD  # noqa: E402 -- after the sys.path bootstrap above
from hstack_frontend_page_tail import _INDEX_HTML_TAIL  # noqa: E402 -- after the sys.path bootstrap above
from hstack_frontend_readers import (  # noqa: E402 -- after the sys.path bootstrap above
    _BIND_HOST,
    _CLAUDE_BLOCKED_REASON_DEFAULT,  # noqa: F401 -- re-exported for tests
    _CLAUDE_ROOT_ENV,
    _CODEX_ROOT_ENV,
    _JSON,
    _PORT_DEFAULT,
    _REFRESH_MS,
    _WORKTREE_ROOT_ENV,
    _file_mtime,
    _humanize_age,
    _now_utc,
    _pid_running,  # noqa: F401 -- re-exported for tests
    _read_text,  # noqa: F401 -- re-exported for tests
)


def _worktree_pool_status(
    worktree_root: str, *, read_errors: list[_JSON] | None = None
) -> list[_JSON]:
    """Best-effort worktree pool snapshot.

    ``worktree_root`` is expected to contain one subdirectory per repo,
    each with slot directories below it. We don't interrogate
    ``worktree-claim.sh`` because the dashboard must stay read-only and
    never block on a subprocess.
    """

    out: list[_JSON] = []
    home = os.path.expanduser(worktree_root)
    if not os.path.isdir(home):
        return out
    heartbeat_index = _worktree_lock_heartbeat_index(read_errors=read_errors)
    for slot_root in sorted(os.listdir(home)):
        slot_root_abs = os.path.join(home, slot_root)
        if not os.path.isdir(slot_root_abs):
            continue
        for slot in sorted(os.listdir(slot_root_abs)):
            slot_path = os.path.join(slot_root_abs, slot)
            if os.path.isdir(slot_path):
                out.append(_worktree_slot_row(slot_root, slot, slot_path, heartbeat_index))
    return out


def _worktree_slot_row(slot_root: str, slot: str, slot_path: str, heartbeat_index: Mapping[str, float]) -> _JSON:
    heartbeat_age = (
        _worktree_lock_heartbeat_mtime(slot_path, slot, heartbeat_index)
        or _file_mtime(slot_path)
    )
    heartbeat_human = (
        _humanize_age(time.time() - heartbeat_age) if heartbeat_age else "unknown"
    )
    return {
        "pool": slot_root,
        "slot": slot,
        "path": slot_path,
        "heartbeat_age_s": (
            time.time() - heartbeat_age if heartbeat_age else None
        ),
        "heartbeat_human": heartbeat_human,
    }


def build_state_snapshot(
    *,
    codex_root: str,
    claude_root: str,
    worktree_root: str,
) -> _JSON:
    """Public entry point used by the HTTP handler and tests."""

    repos = _collect_repos(codex_root, claude_root)
    raw_decisions = _raw_user_decisions(repos)
    decisions = _dedupe_user_decisions(raw_decisions)
    supervisors = _codex_supervisors(codex_root)
    read_errors = _repo_read_errors(repos)
    worktree_pool = _worktree_pool_status(worktree_root, read_errors=read_errors)
    return {
        "generated_at": _now_utc().isoformat(),
        "host": socket.gethostname(),
        "refresh_ms": _REFRESH_MS,
        "decisions": decisions,
        "decision_raw_count": len(raw_decisions),
        "decision_duplicate_count": max(0, len(raw_decisions) - len(decisions)),
        "repos": repos,
        "supervisors": supervisors,
        "worktree_pool": worktree_pool,
        "read_errors": read_errors,
    }


def _collect_repos(codex_root: str, claude_root: str) -> list[_JSON]:
    """Every codex daemon instance, then every claude daemon directory."""
    repos: list[_JSON] = [
        collect_codex_repo(prefix, state_dir)
        for prefix, state_dir in discover_codex_state_dirs(codex_root)
    ]
    repos.extend(
        collect_claude_repo(prefix, state_dir)
        for prefix, state_dir in discover_claude_state_dirs(claude_root)
    )
    return repos


def _raw_user_decisions(repos: Sequence[Mapping[str, object]]) -> list[_JSON]:
    raw_decisions: list[_JSON] = []
    for repo in repos:
        slug = _guess_gh_slug(str(repo.get("repo_prefix") or ""))
        raw_decisions.extend(_collect_user_decisions([repo], slug))
    return raw_decisions


def _repo_read_errors(repos: Sequence[Mapping[str, object]]) -> list[_JSON]:
    read_errors: list[_JSON] = []
    for repo in repos:
        repo_errors = repo.get("read_errors")
        if isinstance(repo_errors, list):
            read_errors.extend(error for error in repo_errors if isinstance(error, dict))
    return read_errors


# --------------------------------------------------------------------- HTTP


# The page is two raw-string halves in sibling modules (size cap, #1489); joined it is the original literal.
_INDEX_HTML = _INDEX_HTML_HEAD + _INDEX_HTML_TAIL


def _render_index_html() -> bytes:
    return _INDEX_HTML.encode("utf-8")


class _Handler(http.server.BaseHTTPRequestHandler):
    """Single read-only handler. Tests instantiate this directly."""

    server_version = "hstack-frontend/1.0"

    # Mypy strict requires the override signature to match BaseHTTPRequestHandler.log_message.
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — base class API
        # Stdout logging would flood the operator's tail. Drop to stderr
        # only at WARN-equivalent (skip 200s; surface 4xx/5xx).
        if not args or "200" in str(args[0]):
            return
        rendered = format % args
        sys.stderr.write(
            f"{self.address_string()} - - [{self.log_date_time_string()}] {rendered}\n"
        )

    def _write(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 — http.server API
        path = (self.path or "/").split("?", 1)[0]
        if path == "/" or path == "/index.html":
            self._write(200, _render_index_html(), "text/html; charset=utf-8")
            return
        if path == "/api/state":
            try:
                snapshot = build_state_snapshot(
                    codex_root=os.environ.get(
                        _CODEX_ROOT_ENV, os.path.expanduser("~/.codex")
                    ),
                    claude_root=os.environ.get(
                        _CLAUDE_ROOT_ENV, os.path.expanduser("~/.claude")
                    ),
                    worktree_root=os.environ.get(
                        _WORKTREE_ROOT_ENV, os.path.expanduser("~/ClaudeWorktrees")
                    ),
                )
                body = json.dumps(snapshot).encode("utf-8")
            except (OSError, ValueError) as exc:
                body = json.dumps({"error": f"{type(exc).__name__}: {exc}"}).encode("utf-8")
                self._write(500, body, "application/json")
                return
            self._write(200, body, "application/json")
            return
        if path == "/healthz":
            self._write(200, b"ok\n", "text/plain; charset=utf-8")
            return
        self._write(404, b"not found\n", "text/plain; charset=utf-8")


class _ReusableServer(http.server.ThreadingHTTPServer):
    """Adds ``SO_REUSEADDR`` so restart-after-crash doesn't wait 60s."""

    allow_reuse_address = True
    daemon_threads = True


def serve(host: str, port: int) -> _ReusableServer:
    """Start the server on ``(host, port)`` and return the live instance.

    Callers are expected to either ``server.serve_forever()`` (blocking)
    or spawn a thread that does so. The tests use the thread pattern.
    """

    if host != _BIND_HOST:
        raise ValueError(
            f"hstack-frontend refuses to bind anywhere other than {_BIND_HOST}; "
            f"got host={host!r}. Loopback boundary is the only auth."
        )
    return _ReusableServer((host, port), _Handler)


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="hstack_frontend",
        description="Local read-only dashboard for codex + claude own-pr daemons.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("HSTACK_FRONTEND_PORT", _PORT_DEFAULT)),
        help=f"TCP port (default {_PORT_DEFAULT}; env: HSTACK_FRONTEND_PORT)",
    )
    parser.add_argument(
        "--host",
        type=str,
        default=_BIND_HOST,
        help=f"Bind host; refuses anything other than {_BIND_HOST}.",
    )
    return parser.parse_args(list(argv))


_ORPHAN_GUARD_POLL_SECONDS = 60.0


def _source_dir_vanished(source_dir: str) -> bool:
    """True once ``source_dir`` no longer resolves to a directory.

    The frontend serves code out of the worktree it was launched from.
    When that worktree is wiped or moved to Trash (a git-corruption
    recovery did exactly that on 2026-05-30) the directory disappears while
    the already-in-memory server keeps squatting its loopback port — a
    25-day orphan running out of ``~/.Trash`` was the motivating symptom.
    """

    return not os.path.isdir(source_dir)


def _guard_against_orphaned_server(
    source_dir: str,
    *,
    poll_seconds: float = _ORPHAN_GUARD_POLL_SECONDS,
    on_vanish: Callable[[], None] = lambda: os._exit(0),
    sleep: Callable[[float], None] = time.sleep,
) -> threading.Thread:
    """Exit the process once its own ``source_dir`` disappears.

    The frontend is started detached (``nohup … &``) and is *meant* to
    outlive its launching shell, so a dead parent PID is not a usable
    staleness signal — it would fire on every normal start. Instead we poll
    the directory the server's code lives in and exit when it vanishes,
    rather than serve stale code from a deleted checkout forever.

    ``on_vanish``/``sleep`` are injectable so the loop is unit-testable
    without terminating the test process. This is the stdlib-only twin of
    ``hstack.dashboard._orphan_guard``; the two are kept in lockstep because
    this single-file script cannot import the ``hstack`` package at runtime.
    """

    def _watch() -> None:
        while True:
            sleep(poll_seconds)
            if _source_dir_vanished(source_dir):
                sys.stderr.write(
                    f"hstack-frontend: source dir {source_dir!r} no longer "
                    "exists (worktree wiped/moved); exiting to avoid orphaning "
                    "a server on a deleted checkout.\n"
                )
                on_vanish()
                return

    thread = threading.Thread(
        target=_watch, name="hstack-frontend-orphan-guard", daemon=True
    )
    thread.start()
    return thread


def main(argv: Sequence[str]) -> int:
    args = _parse_args(argv)
    _guard_against_orphaned_server(os.path.dirname(os.path.abspath(__file__)))
    server = serve(args.host, int(args.port))
    sys.stderr.write(
        f"hstack-frontend listening on http://{args.host}:{args.port}/ (Ctrl-C to stop)\n"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("hstack-frontend: shutdown requested\n")
    finally:
        server.shutdown()
        server.server_close()
    return 0


def run_in_thread(host: str, port: int) -> tuple[_ReusableServer, threading.Thread]:
    """Convenience used by tests."""

    server = serve(host, port)
    thread = threading.Thread(target=server.serve_forever, name="hstack-frontend", daemon=True)
    thread.start()
    return server, thread


if __name__ == "__main__":  # pragma: no cover — exercised via shell wrapper
    sys.exit(main(sys.argv[1:]))
