"""GhCacheProxy's stats, flush, budget-probe and store methods, plus the degraded/error response helpers.

Split out of ``gh_cache_proxy_core`` for the size cap (#1489): ``GhCacheProxy`` subclasses
``_GhCacheProxyBudget``, so these are still ``GhCacheProxy`` methods, unchanged.
"""

from __future__ import annotations

import json
import os
import sys
import time

# Split across sibling modules (size cap, #1489). Loaded by path (tests, a rendered copy) this directory
# is not on sys.path yet, so put it there before importing them.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from gh_cache_proxy_argv import (  # noqa: E402 -- sibling split of gh_cache_proxy (#1489)
    _BUDGET_REMAINING_THRESHOLD,
    LOG,
    JsonObj,
)
from gh_cache_proxy_cache import (  # noqa: E402 -- sibling split of gh_cache_proxy (#1489)
    _RATE_LIMIT_RE,
    BudgetState,
    CacheEntry,
    _undecodable_reason,
    redact_gh_argv,
)

#: What a degraded response reports as its status. It is NOT gh own status,
#: and that is the point: the socket is shared with wrappers from other synced
#: worktrees, and a wrapper predating the `degraded` field ignores it, prints
#: the empty stdout and exits with whatever status it finds here. Passing gh
#: real rc through meant a successful-but-undecodable call reached an old
#: client as blank output AND success -- the exact silent-corruption shape this
#: field was added to prevent, delivered to the clients least able to notice
#: (round-18 review).
#:
#: A non-zero status is what an old client can act on without knowing anything
#: about the protocol: it reports a failure rather than an empty success, and a
#: caller checking the status re-runs or stops. 75 (EX_TEMPFAIL) says
#: "temporary, retry" without colliding with gh own exit codes or with the
#: 126/127 the shell reserves.
DEGRADED_STATUS = 75


def _degraded_response(rc: int, reason: str) -> JsonObj:
    """The response that tells a client to run gh itself, and why.

    Announced rather than approximated: the empty stdout is deliberate, since
    a partial or repaired body is exactly what the client must not act on.

    ``rc`` is gh actual status and is reported as ``gh_rc`` for a client that
    wants it. The ``rc`` FIELD carries ``DEGRADED_STATUS`` instead, so that a
    client which does not understand ``degraded`` still cannot read this as a
    success. A current client never uses either: it sees ``degraded`` and runs
    gh itself.
    """

    return {
        "rc": DEGRADED_STATUS,
        "gh_rc": rc,
        "stdout": "",
        "stderr": reason,
        "degraded": reason,
        "cached": False,
        "bypassed": True,
        "age_s": 0.0,
        "key": "",
    }


def _looks_like_rate_limit(rc: int, stderr: str) -> bool:
    """Heuristic: ``gh`` surfaces rate-limit errors as rc != 0 + stderr text."""
    if rc == 0:
        return False
    return bool(_RATE_LIMIT_RE.search(stderr or ""))


def _internal_error_response(exc: Exception, key: str) -> JsonObj:
    return {
        "rc": 1,
        "stdout": "",
        "stderr": f"gh-cache: internal error: {exc}",
        "cached": False,
        "age_s": 0.0,
        "key": key,
    }


class _GhCacheProxyBudget:
    """The half of ``GhCacheProxy`` that reports and maintains state; the exec path is in the subclass."""

    def handle_stats(self) -> JsonObj:
        """Return a JSON-serializable stats dict."""
        now = self._mono()
        wall = time.time()
        return {
            "rc": 0,
            "stdout": "",
            "stderr": "",
            "cached": False,
            "age_s": 0.0,
            "key": "",
            "stats": self._stats_snapshot(now, self._budget_snapshot(wall)),
        }

    def _budget_snapshot(self, wall: float) -> JsonObj:
        return {
            "known": self._budget.is_known(),
            "remaining": self._budget.remaining,
            "limit": self._budget.limit,
            "reset_in_s": max(0, int(self._budget.reset_at - wall)) if self._budget.is_known() else -1,
            "throttled": self._budget.is_throttled(wall),
            "threshold": _BUDGET_REMAINING_THRESHOLD,
        }

    def _stats_snapshot(self, now: float, budget: JsonObj) -> JsonObj:
        return {
            "uptime_s": int(now - self._started_at),
            "entries": len(self._cache),
            "max_entries": self._max_entries,
            "inflight": len(self._inflight),
            "hits": self._stats.hits,
            "misses": self._stats.misses,
            "bypasses": self._stats.bypasses,
            "coalesced": self._stats.coalesced,
            "throttled": self._stats.throttled,
            "negative_hits": self._stats.negative_hits,
            "rate_limit_hits": self._stats.rate_limit_hits,
            "errors": self._stats.errors,
            "budget": budget,
        }

    def handle_flush(self, key_glob: str | None) -> JsonObj:
        """Drop matching entries. ``"*"`` or None flushes everything."""
        if not key_glob or key_glob == "*":
            n = len(self._cache)
            self._cache.clear()
            return {
                "rc": 0,
                "stdout": f"gh-cache: flushed {n} entries\n",
                "stderr": "",
                "cached": False,
                "age_s": 0.0,
                "key": "",
            }
        # Allow a simple prefix-match form ``hexprefix*`` for now; broader
        # glob semantics aren't worth the complexity here.
        if key_glob.endswith("*"):
            prefix = key_glob[:-1]
            to_drop = [k for k in self._cache if k.startswith(prefix)]
        else:
            to_drop = [k for k in self._cache if k == key_glob]
        for k in to_drop:
            del self._cache[k]
        return {
            "rc": 0,
            "stdout": f"gh-cache: flushed {len(to_drop)} entries matching {key_glob!r}\n",
            "stderr": "",
            "cached": False,
            "age_s": 0.0,
            "key": "",
        }

    # ------------------------------------------------------------------
    # Budget probe
    # ------------------------------------------------------------------

    async def probe_budget(self) -> None:
        """One-shot ``gh api rate_limit`` call updating ``_budget``.

        Failures (rc != 0, malformed JSON) are LOGGED at WARNING level
        but do not raise — the daemon must keep serving cached
        responses even when the probe itself can't reach GitHub. The
        log line names the rc/stderr so an operator scanning
        ``gh-cache-<key>.log`` can see why budget went stale instead
        of silently letting the throttle disengage.
        """
        async with self._budget_lock:
            rc, stdout, stderr = await self._runner.run(
                ["api", "rate_limit", "--jq", ".resources.core"]
            )
            if rc != 0:
                LOG.warning(
                    "gh-cache: budget probe failed rc=%d stderr=%s — "
                    "budget guard will not engage until next successful "
                    "probe; cache will continue serving stale entries past "
                    "TTL when the underlying gh call hits rate-limit.",
                    rc,
                    (stderr or "").strip()[:300],
                )
                self._stats.errors += 1
                return
            self._apply_budget_probe(stdout)

    def _apply_budget_probe(self, stdout: str) -> None:
        """Replace ``_budget`` from the probe's JSON; log + count an error when it does not parse."""
        try:
            parsed = json.loads(stdout)
            self._budget = BudgetState(
                remaining=int(parsed.get("remaining", -1)),
                limit=int(parsed.get("limit", -1)),
                reset_at=float(parsed.get("reset", 0)),
                observed_at=time.time(),
            )
        except (ValueError, TypeError, KeyError) as exc:
            LOG.warning(
                "gh-cache: budget probe returned unparseable JSON "
                "(%s: %s); budget guard will not engage until next "
                "successful probe. raw=%r",
                type(exc).__name__,
                exc,
                (stdout or "")[:300],
            )
            self._stats.errors += 1

    def _refusal_for_undecodable(
        self, rc: int, stdout: str, stderr: str, argv: list[str]
    ) -> dict[str, object] | None:
        """The degraded response for bytes that cannot cross this protocol.

        ``None`` when the output decodes and the caller should carry on.

        One definition for all three execution branches. It was copied into
        each of them, stats and logging included, and the copies had already
        started to drift: the cache-miss path is the only one that must also
        publish to the waiters, and when that was found (round-16) the fix
        landed in one branch while the other two went on answering the same
        question separately. What differs between the branches is what they do
        AFTER the refusal, so that is what stays at the call sites.
        """
        reason = _undecodable_reason(stdout, stderr)
        if reason is None:
            return None
        self._stats.errors += 1
        LOG.warning("gh-cache: %s argv=%r", reason, redact_gh_argv(argv))
        return _degraded_response(rc, reason)

    async def _update_budget_from_stderr(self, rc: int, stderr: str) -> None:
        """If a forwarded call signaled rate-limit exhaustion, mark it so."""
        if rc == 0:
            return
        if _looks_like_rate_limit(rc, stderr):
            # Force a fresh probe; usually returns remaining=0 + reset.
            await self.probe_budget()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _store(self, entry: CacheEntry) -> None:
        self._cache[entry.key] = entry
        self._cache.move_to_end(entry.key)
        while len(self._cache) > self._max_entries:
            self._cache.popitem(last=False)

    def _entry_to_response(
        self,
        entry: CacheEntry,
        now: float,
        *,
        cached: bool,
        stale: bool = False,
    ) -> JsonObj:
        return {
            "rc": entry.rc,
            "stdout": entry.stdout,
            "stderr": entry.stderr,
            "cached": cached,
            "stale": stale,
            "age_s": round(entry.age_s(now), 3),
            "key": entry.key,
        }
