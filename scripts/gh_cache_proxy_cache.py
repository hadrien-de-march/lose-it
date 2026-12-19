"""Split out of ``gh_cache_proxy`` to keep both under the size cap (#1489); ``gh_cache_proxy`` re-
exports these names.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import sys
from dataclasses import dataclass, field

# Split across sibling modules (size cap, #1489). Loaded by path (tests, a rendered copy) this directory
# is not on sys.path yet, so put it there before importing them.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from gh_cache_proxy_argv import (  # noqa: E402 -- sibling split of gh_cache_proxy (#1489)
    _BUDGET_REMAINING_THRESHOLD,
    _DEFAULT_TTL_S,
    _GH_EXEC_TIMEOUT_S,
    _MUTATION_ARGV_HEADS,
    TTL_BY_ARGV_HEAD,
    JsonObj,
    _api_token_is_write,
    _argv_head_tuple,
)


def _argv_is_mutation(argv: list[str]) -> bool:
    """Return True when argv should bypass the cache.

    Two checks:
    - Prefix-match argv head against the explicit ``_MUTATION_ARGV_HEADS``
      table (e.g. ``pr comment``, ``issue create``).
    - For ``gh api`` calls, scan for an HTTP method flag (``-X``/
      ``--method``) whose value is a write verb (POST/PUT/PATCH/DELETE),
      OR for ``gh api``'s body-parameter shorthands ``-f``/``--field``
      / ``-F``/``--raw-field``. The ``gh api`` CLI **silently switches
      its default method from GET to POST** when any body parameter is
      present (https://cli.github.com/manual/gh_api), so any of those
      flags implies a write even without an explicit ``-X POST``.

    Without the body-flag scan, calls like
    ``gh api repos/X/issues -f title=foo`` would be treated as
    read-only and cached; repeated invocations would replay the first
    response without ever creating the issue.
    """
    head = _argv_head_tuple(argv)
    for mut_head in _MUTATION_ARGV_HEADS:
        if head[: len(mut_head)] == mut_head:
            return True
    if not head or head[0] != "api":
        return False
    tail = argv[1:] if argv and argv[0].lower() == "gh" else argv
    # ``gh api graphql`` is an opcode + body shape. The HTTP
    # method is always POST but the body's first token determines
    # whether it's a read (``query``) or a write (``mutation``).
    # Special-case: when ``head == ("api", "graphql")`` AND the
    # body declares ``query`` (or no opcode at all → anonymous
    # query), classify as a READ so high-volume codex snapshot
    # GraphQL queries can be cached.  (#649 follow-up MEDIUM)
    is_graphql = head[:2] == ("api", "graphql")
    # Walk the rest of argv looking for an HTTP method flag or any
    # body-parameter flag.
    i = 0
    while i < len(tail):
        is_write, consumed = _api_token_is_write(tail, i, is_graphql)
        if is_write:
            return True
        i += consumed
    return False


def _ttl_for_argv(argv: list[str]) -> int:
    """Look up TTL for an argv. Falls back to ``_DEFAULT_TTL_S``."""
    head = _argv_head_tuple(argv)
    # Walk from most-specific to least: ``("pr","view")`` then ``("pr",)``.
    for depth in range(len(head), 0, -1):
        candidate = head[:depth]
        if candidate in TTL_BY_ARGV_HEAD:
            return TTL_BY_ARGV_HEAD[candidate]
    return _DEFAULT_TTL_S


def canonicalize_argv(argv: list[str]) -> list[str]:
    """Deterministic argv form for cache-key hashing.

    Two semantically-identical ``gh`` invocations must produce the same
    cache key. We normalize by:

    - Dropping the leading ``gh``.
    - Splitting ``--flag=value`` into ``["--flag", "value"]`` so the
      pairing logic below catches both forms.
    - Walking flag/value pairs and sorting them (lexicographic by flag
      name). Positional terms (the verb path + any positional args like
      PR numbers) stay in original order because they're load-bearing.
    """
    raw = argv[:]
    if raw and raw[0].lower() == "gh":
        raw = raw[1:]
    # Split ``--flag=value`` to separate tokens.
    split: list[str] = []
    for tok in raw:
        if tok.startswith("--") and "=" in tok:
            name, value = tok.split("=", 1)
            split.append(name)
            split.append(value)
        else:
            split.append(tok)
    positionals, flag_pairs = _partition_flag_pairs(split)
    flag_pairs.sort(key=lambda kv: (kv[0], kv[1]))
    out: list[str] = list(positionals)
    for flag, value in flag_pairs:
        if flag:
            out.append(flag)
        if value:
            out.append(value)
    return out


def _partition_flag_pairs(split: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Positionals (the verb path) and flag/value pairs, in input order.

    A flag is a token starting with ``-``; the immediately-following
    token is its value UNLESS it also starts with ``-`` (boolean flag).
    """
    positionals: list[str] = []
    flag_pairs: list[tuple[str, str]] = []
    i = 0
    saw_flag = False
    while i < len(split):
        tok = split[i]
        if tok.startswith("-"):
            saw_flag = True
            if i + 1 < len(split) and not split[i + 1].startswith("-"):
                flag_pairs.append((tok, split[i + 1]))
                i += 2
                continue
            flag_pairs.append((tok, ""))
        elif saw_flag:
            # A bare positional appearing after a flag is rare in gh; keep
            # it as a flag-pair with an empty key to preserve ordering.
            flag_pairs.append(("", tok))
        else:
            positionals.append(tok)
        i += 1
    return positionals, flag_pairs


def cache_key(argv: list[str]) -> str:
    """sha1-hex of canonicalized argv. Used as the LRU key."""
    canon = canonicalize_argv(argv)
    payload = "|".join(canon).encode("utf-8")
    return hashlib.sha1(payload, usedforsecurity=False).hexdigest()


@dataclass
class CacheEntry:
    """A single cached ``gh`` invocation result.

    Two timestamps with **different clocks**:

    - ``stored_at`` is a monotonic-clock value (``time.monotonic()``);
      compared against the same clock in ``age_s`` to compute the TTL.
    - ``rate_limit_reset_at`` is a **wall-clock** epoch-seconds value
      (``time.time() + delta``) because it has to be comparable with
      GitHub's rate-limit ``reset`` field. The ``is_fresh`` method
      MUST receive both clocks separately — passing the monotonic
      clock to the rate-limit comparison would keep rate-limited
      entries fresh long past the real reset (round-2 review HIGH).
    """

    key: str
    argv: list[str]
    rc: int
    stdout: str
    stderr: str
    stored_at: float  # monotonic seconds
    ttl_s: int
    rate_limited: bool = False  # serve past TTL until rate-limit reset
    rate_limit_reset_at: float = 0.0  # wall-clock epoch seconds

    def age_s(self, now_mono: float) -> float:
        return now_mono - self.stored_at

    def is_fresh(self, now_mono: float, now_wall: float) -> bool:
        if self.rate_limited:
            return now_wall < self.rate_limit_reset_at
        return self.age_s(now_mono) < self.ttl_s


@dataclass
class _CacheStats:
    hits: int = 0
    misses: int = 0
    bypasses: int = 0
    coalesced: int = 0
    throttled: int = 0
    negative_hits: int = 0
    rate_limit_hits: int = 0
    errors: int = 0


@dataclass
class BudgetState:
    """Most recently observed rate-limit window for ``core``.

    ``reset_at`` and ``observed_at`` are **wall-clock epoch seconds**
    (``time.time()``) so they can be compared against ``reset`` from
    the GitHub rate-limit JSON. They are NOT monotonic-clock values —
    do not pass the result of ``time.monotonic()`` to ``is_throttled``.
    """

    remaining: int = -1
    limit: int = -1
    reset_at: float = 0.0  # epoch seconds
    observed_at: float = 0.0  # epoch seconds

    def is_known(self) -> bool:
        return self.observed_at > 0.0 and self.limit > 0

    def is_throttled(self, now_wall: float, threshold: int = _BUDGET_REMAINING_THRESHOLD) -> bool:
        """``now_wall`` MUST be wall-clock seconds (``time.time()``)."""
        if not self.is_known():
            return False
        if now_wall >= self.reset_at:
            # Window has rolled over; treat as unknown until next probe.
            return False
        return self.remaining < threshold


@dataclass
class _Inflight:
    event: asyncio.Event = field(default_factory=asyncio.Event)
    response: JsonObj | None = None


class GhRunner:
    """Wraps ``asyncio.create_subprocess_exec`` for ``gh`` invocations.

    Tests replace this with a stub that records argv and returns a
    canned response. Production resolves to whichever ``gh`` is on
    PATH; we explicitly resolve at construction time so the daemon
    fails loudly when ``gh`` is missing rather than mid-request.
    """

    def __init__(self, gh_path: str | None = None) -> None:
        resolved = gh_path or shutil.which("gh")
        if resolved is None:
            raise RuntimeError("gh CLI not found on PATH; refusing to start gh-cache daemon")
        self.gh_path = resolved

    async def run(self, argv: list[str]) -> tuple[int, str, str]:
        """Execute ``gh`` with argv (with or without the leading ``gh``).

        The wrapper sends ``["gh", *args]`` over the wire so callers
        can frame the command exactly as they typed it; we strip the
        prefix here so the actual exec doesn't end up as
        ``gh gh pr view …``.

        Returns (rc, stdout, stderr). Times out at
        ``_GH_EXEC_TIMEOUT_S`` and surfaces rc=124 + diagnostic stderr.
        """
        args = argv[1:] if argv and argv[0].lower() == "gh" else argv
        cmd = [self.gh_path, *args]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            return 127, "", f"gh-cache: failed to exec {self.gh_path!r}: {exc}"
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=_GH_EXEC_TIMEOUT_S)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, "", f"gh-cache: gh timed out after {_GH_EXEC_TIMEOUT_S}s argv={argv!r}"
        # ``surrogateescape``, NOT ``replace``. ``replace`` turns every
        # undecodable byte into U+FFFD, which is itself perfectly valid UTF-8:
        # the corruption becomes indistinguishable from content gh really
        # sent, so the client reproduced mangled bytes under the ORIGINAL
        # success status with nothing anywhere saying the response had been
        # altered (round-15 review). Escaping instead keeps the fact
        # recoverable, and ``_undecodable_reason`` below is what acts on it --
        # the daemon never serves or caches such a response.
        return (
            _exit_status(proc.returncode),
            out_b.decode("utf-8", errors="surrogateescape"),
            err_b.decode("utf-8", errors="surrogateescape"),
        )


_RATE_LIMIT_RE = re.compile(
    r"(API rate limit exceeded|rate limit exceeded|x-ratelimit-remaining:\s*0)",
    re.IGNORECASE,
)


def _exit_status(returncode: int | None) -> int:
    """A subprocess returncode as the SHELL STATUS a caller can reproduce.

    ``returncode`` is NEGATIVE when the child died on a signal: gh killed by
    SIGTERM reports -15. That is a Python convention, not a process exit
    status, and putting it on the wire made the client refuse the whole
    response as malformed and re-run gh uncached -- so a cacheable call ran
    twice and the signal death was reported as a client-side protocol fault
    (round-13 review). A shell reports the same death as 128+signal, which is
    what every caller of this wrapper already knows how to read, so the
    translation happens once, here, where the signal number is still known.
    """

    if returncode is None:
        return 0
    if returncode < 0:
        return min(128 + -returncode, 255)
    return returncode


_SECRET_VALUE_FLAGS = frozenset({
    "-H", "--header", "-f", "-F", "--field", "--raw-field", "--input",
})


_SECRET_TOKEN_RE = re.compile(
    r"(?i)authorization|bearer|token|secret|password|ghp_|gho_|ghs_|ghu_|github_pat_",
)


def redact_gh_argv(argv: list[str]) -> list[str]:
    """The gh argv with every credential-bearing VALUE masked, context kept.

    The refusal path logs the whole argument list so an operator can see WHICH
    call came back undecodable. Logging it verbatim wrote
    ``-H 'Authorization: Bearer …'`` -- and anything passed through
    ``-f``/``-F``/``--input`` -- into the daemon log (round-19 review HIGH). The
    VALUE after a header/field/input flag is masked, in both the split
    (``-H value``) and attached (``-Hvalue`` / ``--header=value``) spellings,
    and so is any free-standing token that looks like a credential. The
    subcommand, the endpoint path and the ordinary flags stay, because they
    are the diagnostic.
    """
    out: list[str] = []
    mask_next = False
    for token in argv:
        if mask_next:
            out.append("<redacted>")
            mask_next = False
            continue
        if token in _SECRET_VALUE_FLAGS:
            out.append(token)
            mask_next = True
            continue
        attached = next(
            (flag for flag in _SECRET_VALUE_FLAGS if token.startswith(flag + "=") or
             (not flag.startswith("--") and token.startswith(flag) and len(token) > len(flag))),
            None,
        )
        if attached is not None:
            sep = "=" if token.startswith(attached + "=") else ""
            out.append(f"{attached}{sep}<redacted>")
            continue
        out.append("<redacted>" if _SECRET_TOKEN_RE.search(token) else token)
    return out


def _undecodable_reason(stdout: str, stderr: str) -> str | None:
    """Why this gh output cannot travel on the wire, or ``None`` if it can.

    The protocol carries TEXT. gh mostly emits text, but ``gh api`` returns
    whatever the endpoint does -- a tarball, an image, a signature -- and a
    cache that answers such a call has two honest options: reproduce the bytes
    exactly, or say it cannot. It has no third option of quietly substituting
    replacement characters, which is what it used to do, under gh's own exit
    status, with no diagnostic (round-15 review).

    Detection is the encode that the client would otherwise perform: a stream
    the runner had to escape carries lone surrogates, and no UTF-8 encoder
    accepts one.
    """

    for name, stream in (("stdout", stdout), ("stderr", stderr)):
        try:
            stream.encode("utf-8")
        except UnicodeEncodeError as exc:
            return (
                f"gh wrote bytes to {name} that are not UTF-8 ({exc.reason} at "
                f"byte {exc.start}). This cache carries text, so it will not "
                f"answer for that response: run gh directly for this call."
            )
    return None
