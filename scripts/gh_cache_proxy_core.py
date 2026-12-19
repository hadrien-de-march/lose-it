"""Split out of ``gh_cache_proxy`` to keep both under the size cap (#1489); ``gh_cache_proxy`` re-
exports these names.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections import OrderedDict
from collections.abc import Callable

# Split across sibling modules (size cap, #1489). Loaded by path (tests, a rendered copy) this directory
# is not on sys.path yet, so put it there before importing them.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from gh_cache_proxy_argv import (  # noqa: E402 -- sibling split of gh_cache_proxy (#1489)
    _BUDGET_PROBE_INTERVAL_S,
    _MAX_ENTRIES,
    _NEGATIVE_TTL_S,
    JsonObj,
)
from gh_cache_proxy_budget import (  # noqa: E402 -- sibling split (#1489)
    _GhCacheProxyBudget,
    _internal_error_response,
    _looks_like_rate_limit,
)
from gh_cache_proxy_cache import (  # noqa: E402 -- sibling split of gh_cache_proxy (#1489)
    BudgetState,
    CacheEntry,
    GhRunner,
    _argv_is_mutation,
    _CacheStats,
    _Inflight,
    _ttl_for_argv,
    cache_key,
)


class GhCacheProxy(_GhCacheProxyBudget):
    """In-process LRU + dedupe wrapper around a ``GhRunner``.

    The daemon class is owned by a single asyncio event loop; concurrent
    access to ``_cache`` / ``_inflight`` is therefore implicit (no locks
    needed inside one loop). We keep all I/O methods async to make the
    socket plumbing trivial.
    """

    def __init__(
        self,
        *,
        runner: GhRunner,
        max_entries: int = _MAX_ENTRIES,
        budget_probe_interval_s: int = _BUDGET_PROBE_INTERVAL_S,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        self._runner = runner
        self._max_entries = max_entries
        self._budget_probe_interval_s = budget_probe_interval_s
        self._cache: OrderedDict[str, CacheEntry] = OrderedDict()
        self._inflight: dict[str, _Inflight] = {}
        self._stats = _CacheStats()
        self._budget = BudgetState()
        self._budget_lock = asyncio.Lock()
        # Tests inject a controllable clock by passing a callable returning
        # float seconds. ``None`` defaults to ``time.monotonic`` for the
        # cache freshness math (rate-limit reset uses wall-clock).
        self._mono: Callable[[], float] = time_fn if time_fn is not None else time.monotonic
        self._started_at = self._mono()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def handle_exec(
        self,
        argv: list[str],
        *,
        ttl_override_s: int | None = None,
        bypass: bool = False,
    ) -> JsonObj:
        """Serve a cached value or fetch+cache. Returns a response dict.

        ``bypass=True`` bypasses cache entirely (read-after-write, etc)
        but still enforces the budget guard so a flood of bypassed
        calls under throttle can't drain the quota the guard exists
        to protect. ``ttl_override_s`` overrides the per-endpoint
        default TTL for positive responses.

        Mutations always pass through the cache (allowlisted writes
        can't be cached without correctness regressions) AND are
        exempt from the budget guard — they're load-bearing and a
        refused write is worse than the rate-limit spend.
        """
        wall = time.time()
        # Mutations: always exec, never throttle, never cache.
        if _argv_is_mutation(argv):
            return await self._exec_uncached(argv)

        # Explicit bypass on a read: respect the budget guard before
        # forwarding (docs commit to this) so HSTACK_GH_CACHE_BYPASS=1
        # under throttle refuses the miss rather than burning quota.
        # Cached entries are NOT consulted (the caller explicitly
        # asked for a fresh fetch).
        if bypass:
            if self._budget.is_throttled(wall):
                self._stats.throttled += 1
                return self._throttled_bypass_response(wall)
            return await self._exec_uncached(argv)

        key = cache_key(argv)
        now = self._mono()
        existing = self._cache.get(key)
        served = self._serve_without_fetch(key, existing, now, wall)
        if served is not None:
            return served

        # Coalesce inflight requests sharing the same key.
        inflight = self._inflight.get(key)
        if inflight is not None:
            self._stats.coalesced += 1
            return await self._await_inflight(inflight, key)
        return await self._lead_miss(argv, key, now, existing, ttl_override_s)

    async def _exec_uncached(self, argv: list[str]) -> JsonObj:
        """Run ``argv`` without consulting or filling the cache (mutation or explicit bypass)."""
        self._stats.bypasses += 1
        rc, stdout, stderr = await self._runner.run(argv)
        await self._update_budget_from_stderr(rc, stderr)
        degraded = self._refusal_for_undecodable(rc, stdout, stderr, argv)
        if degraded is not None:
            return degraded
        return {
            "rc": rc,
            "stdout": stdout,
            "stderr": stderr,
            "cached": False,
            "bypassed": True,
            "age_s": 0.0,
            "key": "",
        }

    def _throttled_bypass_response(self, wall: float) -> JsonObj:
        return {
            "rc": 2,
            "stdout": "",
            "stderr": (
                f"gh-cache: throttled — core remaining={self._budget.remaining}, "
                f"reset in {max(0, int(self._budget.reset_at - wall))}s. "
                "Bypass requests still respect the budget guard; "
                "set HSTACK_GH_CACHE_DISABLE=1 to force-pass."
            ),
            "cached": False,
            "throttled": True,
            "bypassed": True,
            "age_s": 0.0,
            "key": "",
        }

    def _serve_without_fetch(
        self, key: str, existing: CacheEntry | None, now: float, wall: float
    ) -> JsonObj | None:
        """A fresh hit, or the throttled answer (stale entry or refusal); ``None`` means fetch."""
        if existing is not None and existing.is_fresh(now, wall):
            self._cache.move_to_end(key)
            self._stats.hits += 1
            if existing.rate_limited:
                self._stats.rate_limit_hits += 1
            return self._entry_to_response(existing, now, cached=True)

        # Budget throttle: if remaining < 500 and we'd MISS, serve stale
        # entry if available, else refuse with rc=2.
        # ``is_throttled`` compares against ``reset_at`` (wall-clock
        # epoch seconds), so pass ``time.time()`` not ``self._mono()``.
        if not self._budget.is_throttled(time.time()):
            return None
        self._stats.throttled += 1
        if existing is not None:
            # Stale-while-throttled: return last known result.
            self._stats.hits += 1
            return self._entry_to_response(existing, now, cached=True, stale=True)
        return {
            "rc": 2,
            "stdout": "",
            "stderr": (
                f"gh-cache: throttled — core remaining={self._budget.remaining}, "
                f"reset in {max(0, int(self._budget.reset_at - time.time()))}s. "
                "Set HSTACK_GH_CACHE_DISABLE=1 to force-pass mutations."
            ),
            "cached": False,
            "throttled": True,
            "age_s": 0.0,
            "key": key,
        }

    async def _await_inflight(self, inflight: _Inflight, key: str) -> JsonObj:
        await inflight.event.wait()
        resp = inflight.response or {
            "rc": 1,
            "stdout": "",
            "stderr": "gh-cache: inflight request finished without a response",
            "cached": False,
            "age_s": 0.0,
            "key": key,
        }
        # Mark as cached=True since the caller got the result without
        # spawning their own subprocess.
        resp = dict(resp)
        resp["cached"] = True
        return resp

    async def _lead_miss(
        self,
        argv: list[str],
        key: str,
        now: float,
        existing: CacheEntry | None,
        ttl_override_s: int | None,
    ) -> JsonObj:
        """Fetch a miss as the inflight leader and publish the answer to every waiter."""
        inflight = _Inflight()
        self._inflight[key] = inflight
        try:
            self._stats.misses += 1
            rc, stdout, stderr = await self._runner.run(argv)
            await self._update_budget_from_stderr(rc, stderr)
            response = self._miss_response(argv, key, now, existing, ttl_override_s, (rc, stdout, stderr))
            inflight.response = response
            return response
        except Exception as exc:  # pragma: no cover - defensive
            self._stats.errors += 1
            err_response = _internal_error_response(exc, key)
            inflight.response = err_response
            return err_response
        finally:
            inflight.event.set()
            # Pop only if it's still our inflight (no race here under a
            # single event loop, but keep the guard for clarity).
            if self._inflight.get(key) is inflight:
                del self._inflight[key]

    def _miss_response(
        self,
        argv: list[str],
        key: str,
        now: float,
        existing: CacheEntry | None,
        ttl_override_s: int | None,
        result: tuple[int, str, str],
    ) -> JsonObj:
        """The answer to a fetched miss; stores it unless it is degraded or a rate-limit keepalive."""
        rc, stdout, stderr = result
        degraded = self._refusal_for_undecodable(rc, stdout, stderr, argv)
        if degraded is not None:
            # Not stored: an entry nobody may be served is not a cache
            # entry, and keeping one would answer every later caller with
            # the same refusal long after the endpoint stopped returning
            # bytes.
            #
            # PUBLISHED to the waiters (the caller assigns it to
            # `inflight.response`), which is what this path has that
            # the other two do not. Callers that arrived while this miss
            # was in flight are parked on `inflight`; returning without
            # assigning it woke them with the synthetic "finished without a
            # response" rc 1, so the leader fell back and ran gh while
            # everybody else got a failure gh never produced (round-16
            # review).
            return degraded
        rate_limited = _looks_like_rate_limit(rc, stderr)
        entry = self._new_entry(argv, key, now, ttl_override_s, result, rate_limited)
        # Don't replace a stale-but-successful entry with a
        # rate-limit-error entry: a fresh rate-limit entry would be
        # served past TTL until reset, masking the last good
        # value. Keep the older success entry and serve it stale
        # under throttle (#649 follow-up MEDIUM).
        if rate_limited and existing is not None and existing.rc == 0:
            # Leaving the old entry intact means future hits get the good
            # response; the rate-limit signal is captured in the
            # ``_budget`` state via the probe. Surface the rate-limit
            # stderr to the caller so they know why they got stale data.
            response = dict(self._entry_to_response(existing, now, cached=False, stale=True))
            response["stderr"] = stderr
            response["rate_limited_keepalive"] = True
            return response
        self._store(entry)
        return self._entry_to_response(entry, now, cached=False)

    def _new_entry(
        self,
        argv: list[str],
        key: str,
        now: float,
        ttl_override_s: int | None,
        result: tuple[int, str, str],
        rate_limited: bool,
    ) -> CacheEntry:
        rc, stdout, stderr = result
        ttl = ttl_override_s if ttl_override_s is not None else _ttl_for_argv(argv)
        if rc != 0 and not rate_limited:
            ttl = min(ttl, _NEGATIVE_TTL_S)
        return CacheEntry(
            key=key,
            argv=argv,
            rc=rc,
            stdout=stdout,
            stderr=stderr,
            stored_at=now,
            ttl_s=ttl,
            rate_limited=rate_limited,
            rate_limit_reset_at=(time.time() + max(self._budget.reset_at - time.time(), 60.0))
            if rate_limited
            else 0.0,
        )
