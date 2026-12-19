#!/usr/bin/env python3
"""Local GitHub CLI cache proxy daemon.

Concurrent tooling (codex-own-pr daemon, claude-own-pr daemon, monitors,
agent-review, interactive ``gh`` calls) all share one 5000/hr GitHub
token bucket. Today each tool re-runs the same ``gh pr view 645
--json state,comments`` every poll; with three daemons + a monitor +
CI re-runs the bucket evaporates in 30-40 min and everything stalls
waiting for the reset.

This daemon caches read-only ``gh`` invocations in-memory for a short
TTL (30-60s) keyed by canonicalized argv. A client wrapper (``gh-cached``)
sends a one-line JSON request over a Unix socket and reads the response.
Cache hits avoid the underlying ``gh`` exec and the GitHub HTTPS round
trip entirely. Mutations (``gh pr comment``, ``gh pr merge``, ``gh issue
create`` …) pattern-match into a bypass allowlist and execute directly —
the daemon never caches a write. A budget guard tracks
``gh api rate_limit`` and refuses cache *misses* when the remaining
budget falls below 500, serving stale-but-recent cached values
instead. Mutations always pass through (they're load-bearing).

Wire-in: tools that opt in invoke ``gh-cached <args>`` instead of
``gh <args>``. The wrapper exec's ``gh`` directly when the daemon
socket can't be reached so the cache is purely opportunistic — a
broken daemon never blocks any consumer.

CLI: ``gh_cache_proxy.py --socket /tmp/loseit-gh-cache-<key>.sock``
spins up the listener; ``gh-cache-daemon.sh`` is the start/stop/status
manager that wraps it.

Protocol (newline-delimited JSON on the Unix socket):
    request:  {"op": "exec", "argv": ["gh", "pr", "view", "1"], "ttl_s": 60}
              {"op": "stats"}
              {"op": "flush", "key_glob": "*"}
              {"op": "shutdown"}
    response: {"rc": 0, "stdout": "...", "stderr": "...",
               "cached": true, "age_s": 12, "key": "..."}
              {"rc": 0, "stdout": "", "stderr": "<why>", "degraded": "<why>",
               ...}   # this cache cannot answer; the client runs gh itself

The wire format is one JSON object per line on each direction. Clients
write a single line, then half-close (or just await the response and
close). The daemon closes after writing the response.

Why this script lives under ``templates/scripts/`` (synced to consumers)
instead of under ``src/hstack/`` (the meta CLI): every consumer repo
(hstack, KLLM, QTP, DS) needs to run the daemon locally against its
own ``$<PREFIX>_REPO`` path, and the per-repo socket name keys off that
absolute path. Vendoring the script per consumer keeps the daemon
totally self-contained (zero deps beyond Python 3.12 stdlib) and lets
``hstack sync`` pick up upstream fixes.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from collections.abc import Iterable
from pathlib import Path

# Split across sibling modules (size cap, #1489). Loaded by path (tests, a rendered copy) this directory
# is not on sys.path yet, so put it there before importing them.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from gh_cache_proxy_argv import (  # noqa: E402 -- after the sys.path bootstrap above
    _argv_head_tuple,  # noqa: F401 -- re-exported for tests
    _graphql_body_is_mutation,  # noqa: F401 -- re-exported for tests
)
from gh_cache_proxy_budget import _degraded_response  # noqa: E402,F401 -- re-exported for tests
from gh_cache_proxy_cache import (  # noqa: E402 -- after the sys.path bootstrap above
    BudgetState,  # noqa: F401 -- re-exported for tests
    CacheEntry,  # noqa: F401 -- re-exported for tests
    GhRunner,
    _argv_is_mutation,  # noqa: F401 -- re-exported for tests
    _exit_status,  # noqa: F401 -- re-exported for tests
    _ttl_for_argv,  # noqa: F401 -- re-exported for tests
    cache_key,  # noqa: F401 -- re-exported for tests
    canonicalize_argv,  # noqa: F401 -- re-exported for tests
    redact_gh_argv,  # noqa: F401 -- re-exported for tests
)
from gh_cache_proxy_core import GhCacheProxy  # noqa: E402 -- after the sys.path bootstrap above
from gh_cache_proxy_server import (  # noqa: E402 -- after the sys.path bootstrap above
    GhCacheServer,
    _add_tuning_args,
    _read_hstack_repo_slug,  # noqa: F401 -- re-exported for tests
    default_socket_path,
)

# ---------------------------------------------------------------------------
# Cache key + classification
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Cache state
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Inflight de-dupe
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Subprocess runner injection (test-friendly)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Rate-limit response detection
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Core proxy
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Wire format / asyncio server
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Default socket path
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gh-cache-proxy",
        description="Local GitHub CLI cache proxy daemon (Unix socket).",
    )
    parser.add_argument(
        "--socket",
        type=Path,
        default=None,
        help="Path to the Unix domain socket. Defaults to "
        "$HSTACK_GH_CACHE_SOCK or $TMPDIR/hstack-gh-cache-<repo-key>.sock.",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Repository root path used to derive the default socket key.",
    )
    _add_tuning_args(parser)
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    parser = _build_parser()
    ns = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(
        level=logging.DEBUG if ns.verbose else logging.INFO,
        format="%(asctime)s gh-cache %(levelname)s %(message)s",
    )
    socket_path: Path = ns.socket or default_socket_path(ns.repo)
    try:
        runner = GhRunner()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    proxy = GhCacheProxy(
        runner=runner,
        max_entries=ns.max_entries,
        budget_probe_interval_s=ns.budget_probe_interval_s,
    )
    server = GhCacheServer(proxy, socket_path)
    try:
        asyncio.run(_serve_until_signalled(server))
    except KeyboardInterrupt:
        pass
    return 0


async def _serve_until_signalled(server: GhCacheServer) -> None:
    await server.start()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, lambda: asyncio.create_task(server.stop()))
        except NotImplementedError:  # pragma: no cover - Windows
            pass
    try:
        await server.serve_forever()
    finally:
        await server.stop()


if __name__ == "__main__":
    sys.exit(main())
