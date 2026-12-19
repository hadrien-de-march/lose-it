"""Split out of ``gh_cache_proxy`` to keep both under the size cap (#1489); ``gh_cache_proxy`` re-
exports these names.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping

# JSON response payload shape used on the wire. We don't enforce a
# stricter schema in-type because individual fields are conditional
# (``throttled``, ``bypassed``, ``stats``); ``object`` keeps mypy
# strict + ``disallow_any_explicit`` happy while still being honest
# about the shape.
type JsonValue = object
type JsonObj = dict[str, JsonValue]


LOG = logging.getLogger("gh_cache_proxy")


# Sentinel argv heads that count as MUTATIONS. The wrapper forwards these
# directly through subprocess.run with no caching whatsoever — caching a
# ``gh pr comment`` would either resurrect a deleted comment from the
# cache or silently drop the side effect. The list is intentionally
# explicit: any ``gh`` verb not in this set is assumed read-only by
# default. Adding a new write verb is a one-line change here.
#
# Each entry is a tuple of argv head terms; the daemon prefix-matches
# argv[1:] against the entry. ``("pr", "comment")`` matches
# ``gh pr comment 1 --body ...``. Sub-verbs of ``api`` that are obviously
# writes (``api ... -X POST``) are filtered by a separate check inside
# ``_argv_is_mutation``.
_MUTATION_ARGV_HEADS: tuple[tuple[str, ...], ...] = (
    # ``gh co`` is the built-in alias for ``gh pr checkout`` — flag as
    # a single-token mutation entry. (Operators can also configure
    # custom aliases via ``gh alias set``; those bypass this list, but
    # caching is opt-in via ``gh-cached`` and operators can use the
    # ``HSTACK_GH_CACHE_DISABLE=1`` escape hatch.)
    ("co",),
    ("pr", "comment"),
    ("pr", "create"),
    ("pr", "merge"),
    ("pr", "edit"),
    ("pr", "review"),
    ("pr", "ready"),
    ("pr", "reopen"),
    ("pr", "close"),
    ("pr", "lock"),
    ("pr", "unlock"),
    # PR verbs that don't write to GitHub but mutate the local
    # working tree / cwd (``checkout``, ``update-branch``, ``revert``).
    # Caching these on the daemon side would either replay the
    # checkout against the daemon's cwd or skip the side effect
    # entirely. Treat as mutations so the wrapper short-circuits to
    # direct ``gh`` exec inheriting the caller's cwd.
    ("pr", "checkout"),
    ("pr", "update-branch"),
    ("pr", "revert"),
    ("issue", "comment"),
    ("issue", "create"),
    ("issue", "edit"),
    ("issue", "close"),
    ("issue", "reopen"),
    ("issue", "delete"),
    ("issue", "lock"),
    ("issue", "unlock"),
    ("issue", "pin"),
    ("issue", "unpin"),
    # ``issue transfer`` writes to GitHub; ``issue develop`` (without
    # ``--list``) creates a development branch. Both got missed in the
    # initial allowlist (#649 round-5 HIGH).
    ("issue", "transfer"),
    ("issue", "develop"),
    ("release", "create"),
    ("release", "edit"),
    ("release", "delete"),
    ("release", "upload"),
    ("repo", "create"),
    ("repo", "delete"),
    ("repo", "edit"),
    ("repo", "fork"),
    ("repo", "rename"),
    ("repo", "deploy-key"),
    ("repo", "set-default"),
    ("workflow", "run"),
    ("workflow", "enable"),
    ("workflow", "disable"),
    ("run", "cancel"),
    ("run", "delete"),
    ("run", "rerun"),
    ("auth", "login"),
    ("auth", "logout"),
    ("auth", "switch"),
    ("auth", "refresh"),
    ("auth", "setup-git"),
    ("label", "create"),
    ("label", "edit"),
    ("label", "delete"),
    ("label", "clone"),
    ("variable", "set"),
    ("variable", "delete"),
    ("secret", "set"),
    ("secret", "delete"),
    ("ruleset", "create"),
    ("ruleset", "delete"),
)


# TTL (seconds) per argv head. Endpoints that change rapidly (CI run
# state, rate-limit probe) carry shorter TTLs; PR/issue snapshots that
# only mutate on comment/push can be held a full minute. Anything not
# matched in this table falls back to ``_DEFAULT_TTL_S``.
#
# Tighter TTLs add headroom against staleness; looser TTLs add cache
# headroom. The 30/60 split below is calibrated for "two daemons polling
# the same PR every 30s see 50% hit rate" — daemon polls land on the
# same fresh entry the other just wrote.
TTL_BY_ARGV_HEAD: Mapping[tuple[str, ...], int] = {
    ("pr", "view"): 60,
    ("pr", "list"): 60,
    ("pr", "checks"): 30,
    ("pr", "status"): 30,
    ("pr", "diff"): 120,
    ("issue", "view"): 60,
    ("issue", "list"): 60,
    ("run", "view"): 30,
    ("run", "list"): 30,
    ("run", "watch"): 5,
    ("workflow", "view"): 60,
    ("workflow", "list"): 60,
    ("release", "view"): 120,
    ("release", "list"): 120,
    ("api",): 30,
    ("repo", "view"): 120,
    ("repo", "list"): 120,
    ("auth", "status"): 300,
}


_DEFAULT_TTL_S: int = 30


_NEGATIVE_TTL_S: int = 5


_MAX_ENTRIES: int = 4096


_BUDGET_PROBE_INTERVAL_S: int = 300


_BUDGET_REMAINING_THRESHOLD: int = 500


# Cap the per-exec wait so a stuck ``gh`` process can't deadlock other
# requests sharing the same coalesced key. 90s is generous — the slowest
# regular call (``gh pr list`` over a 1000-PR repo with many JSON fields)
# normally completes in <10s.
_GH_EXEC_TIMEOUT_S: float = 90.0


# Hard cap on inbound payload size on the Unix socket. Inbound requests
# are tiny (argv lists + small JSON envelope); 256 KiB is ~1000x normal
# and still cheap to allocate. A pathological client sending unbounded
# data without a newline would otherwise pin the daemon on
# ``StreamReader.readline()``.
_MAX_REQUEST_BYTES: int = 256 * 1024


# Known boolean (no-value) flags that ``gh`` accepts before/between
# verb words. The generic flag-skipper consumes the NEXT token as
# the flag's value when it doesn't look like a flag itself; that's
# safe for ``--repo OWNER/REPO`` but EATS the verb when the flag is
# actually boolean (``gh api --paginate graphql -f query=...``
# would silently lose ``graphql`` from the head — round-6 follow-up
# MEDIUM). This list enumerates the common booleans that show up in
# real ``gh`` invocations and tells the parser to skip ONLY the flag
# token. Unknown flags fall back to the conservative
# consume-next-token heuristic.
_GH_BOOLEAN_FLAGS: frozenset[str] = frozenset({
    "--paginate", "--include", "-i", "--silent", "--help", "-h",
    "--version", "--web",
    # ``gh pr`` boolean flags that may precede a sub-verb in odd orderings
    "--draft",
    # ``gh run watch`` boolean
    "--exit-status",
    # api streaming pagination (boolean cursor-mode toggle)
    "--paginate-by-cursor",
    # codespace / repo / workflow common booleans
    "--all", "--no-color", "--quiet", "--verbose",
    # Round-3 follow-up review: ``--cache`` ACTUALLY TAKES A VALUE
    # (``--cache 1h``) and was incorrectly listed here. Removed.
    # ``--cache-control`` likewise takes a header value (``-H``-ish);
    # removed.
})


def _argv_head_tuple(argv: list[str]) -> tuple[str, ...]:
    """Extract the verb path from ``gh`` argv (positional terms only).

    ``["gh", "pr", "view", "1", "--json", "state"]`` → ``("pr", "view", "1")``.
    ``["gh", "-R", "owner/repo", "pr", "comment", "1"]`` → ``("pr", "comment", "1")``.
    ``["gh", "pr", "--repo", "owner/repo", "comment", "1"]`` → ``("pr", "comment", "1")``.
    ``["gh", "api", "--paginate", "graphql", "-f", "query=…"]`` → ``("api", "graphql")``.

    The ``gh`` CLI accepts global flags (``-R`` / ``--repo``,
    ``--hostname``) anywhere in argv — before the verb, between verb
    words, or trailing the positionals. A naive parser that stops at
    the first ``-`` token would either (a) miss the verb entirely
    (``gh -R x/y pr comment``) or (b) split mid-verb
    (``gh pr --repo x/y comment``). The over-consuming variant
    (``--paginate graphql`` losing the verb) is the round-6 follow-up
    MEDIUM.

    Robust approach: walk the whole argv collecting **non-flag**
    tokens up to depth 3. Flag tokens are skipped:
    - ``--name=value`` is a single skip (value attached).
    - ``--flag`` in ``_GH_BOOLEAN_FLAGS`` is a single skip (no value).
    - Other ``--flag`` / ``-x`` consume the next token if it doesn't
      itself start with ``-`` (assume value-flag, the common case).

    Depth cap: every gh verb tree is at most two levels deep
    (``run watch``, ``auth status``, ``api ratelimit``); third
    element is the first positional argument (PR number, etc.).
    """
    if not argv:
        return ()
    # Skip the leading "gh" (case-insensitive). Some callers strip it
    # already; tolerate both.
    i = 1 if argv[0].lower() == "gh" else 0
    n = len(argv)
    parts: list[str] = []
    while i < n and len(parts) < 3:
        tok = argv[i]
        if tok.startswith("-"):
            # ``--name=value`` form — attached value, skip one token.
            if "=" in tok:
                i += 1
            # Known boolean flag — skip one token.
            elif tok in _GH_BOOLEAN_FLAGS:
                i += 1
            # Bare flag: assume value-flag if the next token is a
            # non-flag (the common case). Otherwise treat as boolean
            # / end-of-args.
            elif i + 1 < n and not argv[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
            continue
        parts.append(tok)
        i += 1
    return tuple(parts)


# The body-parameter short/long flags. ``gh api`` flips its
# default HTTP method from GET to POST when any of these is
# present. ``--input`` (stdin body) likewise.
_API_BODY_FLAGS = frozenset({"-f", "--field", "-F", "--raw-field", "--input"})


_API_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _api_token_is_write(tail: list[str], i: int, is_graphql: bool) -> tuple[bool, int]:
    """Whether ``gh api`` token ``tail[i]`` makes the call a write, and how many tokens it spans."""
    tok = tail[i]
    if tok in ("-X", "--method"):
        return i + 1 < len(tail) and _api_method_is_write(tail[i + 1], is_graphql), 1
    if tok.startswith("-X") and len(tok) > 2:
        return _api_method_is_write(tok[2:], is_graphql), 1
    if tok.startswith("--method="):
        return _api_method_is_write(tok.split("=", 1)[1], is_graphql), 1
    if tok in _API_BODY_FLAGS:
        # A graphql body flag also consumes its value token.
        return _api_body_flag_is_write(tail, i, is_graphql), 2 if is_graphql else 1
    if tok.startswith("--field=") or tok.startswith("--raw-field=") or tok.startswith("--input="):
        return _api_attached_body_is_write(tok, is_graphql), 1
    return False, 1


def _api_method_is_write(method: str, is_graphql: bool) -> bool:
    upper = method.upper()
    return upper in _API_WRITE_METHODS and not (is_graphql and upper == "POST")


def _api_body_flag_is_write(tail: list[str], i: int, is_graphql: bool) -> bool:
    if not is_graphql:
        return True
    if tail[i] == "--input":
        # ``--input payload.graphql`` points at a file
        # whose contents are opaque here. Stay
        # conservative: a file-backed GraphQL body could
        # be a mutation, so bypass the cache.
        return True
    # Look at the NEXT token (the body value) to
    # decide read vs write for graphql.
    if i + 1 >= len(tail):
        return False
    raw_body = tail[i + 1]
    # ``-f key=value`` form: the body is the value
    # after the first ``=``.
    graphql_body = raw_body.split("=", 1)[1] if "=" in raw_body else raw_body
    return _graphql_body_is_mutation(graphql_body)


def _api_attached_body_is_write(tok: str, is_graphql: bool) -> bool:
    """Attached-value form: ``--field=query=...``, ``--input=-``, etc."""
    if not is_graphql:
        return True
    if not (tok.startswith("--field=") or tok.startswith("--raw-field=")):
        # ``--input=...`` — body is a file path. Stay
        # conservative.
        return True
    # ``--field=query=...`` is a key=value form; the graphql body
    # lives in the value-after-second-equals. Only the
    # ``-f query=...`` shorthand benefits from this optimization.
    value = tok.split("=", 1)[1] if "=" in tok else ""
    body = value.split("=", 1)[1] if "=" in value else ""
    return _graphql_body_is_mutation(body)


_GRAPHQL_MUTATION_RE = re.compile(r"^\s*(?:#[^\n]*\n\s*)*mutation\b", re.IGNORECASE)


def _graphql_body_is_mutation(body: str) -> bool:
    """Heuristic: is the GraphQL body a mutation (write)?

    GraphQL operations start with ``query``, ``mutation``, or
    ``subscription`` (the latter is unusual for ``gh api``). An
    anonymous operation (just a ``{ ... }`` selection set) is always
    a query.

    File-backed bodies (``-f query=@payload.graphql``) cannot be
    inspected at scan time — the value is a literal ``@<path>``
    string. We CONSERVATIVELY treat any ``@``-prefixed body as a
    write (could be a mutation), losing the cache optimization for
    file-backed read queries but preventing the cache-and-replay of
    a file-backed mutation (#653 round-3 follow-up HIGH).

    The regex tolerates a leading ``#`` comment block before the
    keyword — gh callers occasionally prepend a comment.
    """
    # ``@path`` form: gh reads the file. Body content is opaque to
    # us — treat as mutation to be safe.
    if body.lstrip().startswith("@"):
        return True
    return bool(_GRAPHQL_MUTATION_RE.match(body))
