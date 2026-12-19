"""Argument-parsing helpers for the codex own-pr CLI.

Pure helpers extracted from ``cli.py`` to keep the entrypoint module
focused on subcommand handlers and parser wiring. None of these
helpers shell out, so tests can patch them at the ``cli`` module level
where they are re-exported.
"""

from __future__ import annotations

import argparse
import os
import re
import sys

_PR_URL_RE = re.compile(r"https?://github\.com/[^/]+/[^/]+/pull/(\d+)")
_MAX_CONCURRENT_ENV_VAR = "HSTACK_OWN_PR_MAX_CONCURRENT_CHILDREN"


def normalize_pr_ref(ref: str) -> int:
    """Normalize a PR reference to an integer.

    Accepts: ``123``, ``#123``, or a full GitHub PR URL.
    """
    ref = ref.strip()
    if ref.startswith("#"):
        return int(ref[1:])
    url_match = _PR_URL_RE.search(ref)
    if url_match:
        return int(url_match.group(1))
    return int(ref)


def _positive_int(raw: str) -> int:
    """Argparse type that accepts only strictly positive integers."""
    value = int(raw)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def _default_max_concurrent_children() -> int:
    """Resolve the env-aware daemon concurrency default."""
    raw = os.environ.get(_MAX_CONCURRENT_ENV_VAR)
    if raw is None:
        return 4
    try:
        return _positive_int(raw)
    except (ValueError, argparse.ArgumentTypeError) as exc:
        raise argparse.ArgumentTypeError(
            f"${_MAX_CONCURRENT_ENV_VAR} must be a positive integer; got {raw!r}"
        ) from exc


def _finalize_daemon_start_args(args: argparse.Namespace) -> None:
    """Resolve daemon-start defaults that depend on process env."""
    explicit = args.max_concurrent is not None
    setattr(args, "max_concurrent_explicit", explicit)
    if not explicit:
        try:
            args.max_concurrent = _default_max_concurrent_children()
        except argparse.ArgumentTypeError as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(2)


def _read_stdin_refs() -> list[str]:
    """Return newline-delimited PR refs piped on stdin."""
    if sys.stdin.isatty():
        return []
    return [line.strip() for line in sys.stdin.read().splitlines() if line.strip()]


def _collect_valid_pr_refs(raw_refs: list[str], *, source: str) -> list[int]:
    """Normalize PR refs while preserving the legacy skip-invalid behavior."""
    refs: list[int] = []
    for ref in raw_refs:
        try:
            refs.append(normalize_pr_ref(ref))
        except ValueError:
            print(
                f"Skipping unrecognized PR reference{source}: {ref}",
                file=sys.stderr,
            )
    return refs


def _split_refs_and_extra(
    positional: list[str],
    extra_tokens: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Normalize args coming from either ``main()`` or direct handler tests."""
    if extra_tokens:
        return list(positional), list(extra_tokens)
    if "--" in positional:
        idx = positional.index("--")
        return positional[:idx], positional[idx + 1 :]
    return list(positional), []


#: ``daemon start`` options and how many values each takes (0 = a flag).
_DAEMON_START_OPTION_ARITY: dict[str, int] = {
    "--all": 0,
    "--all-open": 0,
    "--interval": 1,
    "--max-runs": 1,
    "--max-runs-per-pr": 1,
    "--max-workers": 1,
    "--max-concurrent": 1,
    "--max-concurrent-children": 1,
    # ``daemon start --model`` takes one value (the codex model
    # name, e.g. ``gpt-5.5``). Without arity 1 here, the legacy
    # form ``daemon start <pr> --model gpt-5.5`` is rewritten as
    # if ``--model`` were a flag — argparse then consumes the
    # NEXT positional as the model name and treats ``gpt-5.5`` as
    # a PR ref. Surfaced by QTP #1758 review against hstack
    # v0.10.16 (hstack#429).
    "--model": 1,
    # ``daemon start --engine claude|codex`` selects the AI
    # runtime that drives each per-PR ownership run. Same arity-1
    # rewrite reason as ``--model`` (hstack#450).
    "--engine": 1,
    "--multi-agent": 0,
    "-h": 0,
    "--help": 0,
}


def _partition_daemon_start_tokens(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Split ``daemon start`` tokens into options (with their values) and PR refs, keeping order."""
    options: list[str] = []
    refs: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        arity = _DAEMON_START_OPTION_ARITY.get(token)
        if arity is None:
            if token.startswith("-"):
                options.append(token)
            else:
                refs.append(token)
            index += 1
            continue
        options.append(token)
        if arity == 1:
            next_index = index + 1
            if next_index >= len(tokens):
                break
            options.append(tokens[next_index])
            index += 2
            continue
        index += 1

    return options, refs


def _rewrite_daemon_start_argv(argv: list[str]) -> list[str]:
    """Normalize daemon-start aliases and allow flags after PR refs.

    The legacy shell wrapper accepted options in any order before ``--``. The
    thin Python CLI keeps that contract by moving recognized options back in
    front of positional PR refs before ``argparse`` processes the subcommand.
    """
    rewritten = list(argv)
    if (
        len(rewritten) >= 2
        and rewritten[0] == "daemon"
        and rewritten[1] not in {"start", "stop", "status", "watch", "-h", "--help"}
    ):
        rewritten.insert(1, "start")

    if len(rewritten) < 2 or rewritten[:2] != ["daemon", "start"]:
        return rewritten

    tokens = ["--all-open" if token == "--all" else token for token in rewritten[2:]]
    options, refs = _partition_daemon_start_tokens(tokens)
    return ["daemon", "start", *options, *refs]
