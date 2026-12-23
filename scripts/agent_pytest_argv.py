#!/usr/bin/env python3
"""Read a pytest argv without running pytest, for ``gated-pytest.sh --remote`` (loseit-reference-2026-12/b8a).

The caller (``scripts/agent_pytest_remote.py``) sends its argv with every test path made relative to the
repository ROOT, and the runner (``scripts/agent_pytest_run.py``) makes those paths relative to the directory
pytest starts in (``agent_pytest.working_directory``). Both use this module, so the two sides agree on which
tokens are paths: an option's value is never read as one.

The remote lane refuses, before anything is pushed, what only the caller's machine can honour (ported from the
reference consumer's ``pytest_offload.py``):

* an option whose value is a local path (``--basetemp``, ``--junitxml``, ``-c``, ``--rootdir`` ...);
* a selection read from the local pytest cache (``--lf``, ``--ff``, ``--sw`` ...): a fresh runner has none;
* an ``@argfile``: its lines are read on this machine;
* an option this module does not know, followed by a token: that token may be its value, a local path;
* a path outside the repository: the runner checks out the repository and nothing else.

``--deselect`` travels UNCHANGED. pytest matches its value as a prefix of the node ids, which are relative to pytest's
rootdir (the directory of its ini file), never to the caller's directory; both sides find the same rootdir, so the value
that works on the caller's machine is the value that works on the runner (#6006).
"""

from __future__ import annotations

import os
from pathlib import Path

#: Options whose value is a path on the CALLER's machine: the runner cannot honour them.
LOCAL_PATH_OPTIONS = frozenset({"--basetemp", "--junitxml", "--junit-xml", "-c", "--config-file", "--rootdir",
                                "--confcutdir", "--log-file", "--report-log", "--ignore", "--ignore-glob"})
VALUE_OPTIONS = frozenset({"-m", "-k", "-p", "-o", "-W", "-n", "-r", "--numprocesses", "--tb", "--deselect",
                           "--maxfail", "--durations", "--durations-min", "--timeout", "--dist",
                           "--maxprocesses", "--max-worker-restart", "--override-ini", "--log-level",
                           "--log-cli-level", "--log-file-level", "--import-mode", "--capture", "--color",
                           *LOCAL_PATH_OPTIONS})
#: pytest flags that take NO value.
FLAG_OPTIONS = frozenset({"-x", "-q", "-v", "-s", "-l", "-vv", "-qq", "--exitfirst", "--quiet", "--verbose",
                          "--showlocals", "--strict-markers", "--strict-config", "--strict", "--no-header",
                          "--no-summary", "--disable-warnings", "--disable-pytest-warnings", "--setup-show",
                          "--setup-only", "--setup-plan", "--collect-only", "--co", "--runxfail", "--full-trace",
                          "--doctest-modules", "--keep-duplicates", "--noconftest", "--pyargs",
                          "--continue-on-collection-errors", "--no-cov"})
#: Selections read from the caller's pytest cache, and the options that act on that cache itself.
CACHE_OPTIONS = frozenset({"--lf", "--last-failed", "--ff", "--failed-first", "--nf", "--new-first", "--sw",
                           "--stepwise", "--sw-skip", "--stepwise-skip", "--cache-show", "--cache-clear"})


class ArgvRefused(ValueError):
    """The remote lane cannot run this argv; the message names the token and why."""


def option_name(arg: str) -> str:
    """``--name=value`` is ``--name``; a short option ``-kexpr`` is ``-k``."""
    return arg.split("=", 1)[0] if arg.startswith("--") else arg[:2]


def _inline_value(arg: str) -> bool:
    name = option_name(arg)
    return len(arg) > len(name)


def positional_indexes(args: list[str]) -> list[int]:
    """The indexes of the positional arguments (test paths and node ids), never an option's value."""
    found: list[int] = []
    value_next = False
    for index, arg in enumerate(args):
        if value_next:
            value_next = False
        elif not arg.startswith("-"):
            found.append(index)
        elif option_name(arg) in VALUE_OPTIONS and not _inline_value(arg):
            value_next = True
    return found


def refusal(args: list[str]) -> str:
    """Why the remote lane cannot run ``args``; empty when it can."""
    reasons: list[str] = []
    for index, arg in enumerate(args):
        name = option_name(arg)
        if name in LOCAL_PATH_OPTIONS:
            reasons.append(f"{arg} (its value is a path on this machine)")
        elif name in CACHE_OPTIONS:
            reasons.append(f"{arg} (it reads this machine's pytest cache, which a fresh runner does not have)")
        elif arg.startswith("@"):
            reasons.append(f"{arg} (an argument file read on this machine)")
        elif arg.startswith("-") and name not in VALUE_OPTIONS | FLAG_OPTIONS and "=" not in arg:
            after = args[index + 1] if index + 1 < len(args) else ""
            if after and not after.startswith("-"):
                reasons.append(f"{arg} {after} (an option of unknown arity: its value may be a local path)")
    return "; ".join(reasons)


def _relative(arg: str, base: Path, root: Path) -> str:
    """``arg`` (a path, or a node id ``path::name``) resolved from ``base``, as a path relative to ``root``."""
    path, sep, node = arg.partition("::")
    target = (base / path).resolve()
    if target != root and root not in target.parents:
        raise ArgvRefused(f"{arg!r} resolves to {target}, outside the repository {root}: the runner checks out "
                          "the repository at the tested commit and has nothing else")
    return f"{Path(os.path.relpath(target, root)).as_posix()}{sep}{node}"


def to_repo_relative(args: list[str], cwd: Path, repo_root: Path) -> tuple[list[str], list[str]]:
    """``args`` with every positional made repository-relative, and those paths (node ids stripped).

    With no positional, pytest would collect the caller's directory: it is named, unless it is the root."""
    refused = refusal(args)
    if refused:
        raise ArgvRefused(f"the remote lane cannot take this argv: {refused}")
    root = repo_root.resolve()
    out = list(args)
    indexes = positional_indexes(args)
    for index in indexes:
        out[index] = _relative(args[index], cwd, root)
    if not indexes and cwd.resolve() != root:
        out.append(_relative(".", cwd, root))
    paths = [out[index].split("::", 1)[0] for index in positional_indexes(out)]
    return out, paths


def from_repo_relative(args: list[str], repo_root: Path, workdir: Path) -> list[str]:
    """The runner's argv: each repository-relative positional made relative to ``workdir``."""
    out = list(args)
    for index in positional_indexes(args):
        path, sep, node = args[index].partition("::")
        relative = os.path.relpath(repo_root / path, workdir)
        out[index] = f"{Path(relative).as_posix()}{sep}{node}"
    return out
