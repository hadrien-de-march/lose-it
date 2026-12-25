"""One bounded read of the merge path: a limit that fits a loaded host, a few tries, and a failure that says it is one.

BEFORE: the merge gate read a deferral's tracking issue once, for at most 20 s. On 2026-12-24, with the host at a load
of 540, ``gh issue view`` took longer; the gate refused twice as if the review's MEDIUM were not handled, although its
tracker was filed and cross-linked. NOW every such read goes through :func:`bounded_read`:

* one try may run :data:`READ_LIMIT_SECONDS` (``$HSTACK_GH_READ_LIMIT_SECONDS`` may only lengthen it);
* a try that timed out, lost its transport or was throttled is read again, three more times by default. The waits are
  ``gh_backoff``'s: 22 s in all after time-outs and transport failures; after throttles 20, 60 and 120 s, each up to a
  fifth longer, or what GitHub's ``Retry-After`` asks. All the waits of one read stay within
  ``gh_backoff.MAX_TOTAL_WAIT_SECONDS`` (240 s): a longer one is not waited for, the read fails instead;
* a definite answer comes back at once and untouched, a refusal included: it is never retried into another one;
* a read that never succeeded comes back non-zero, with no stdout, and its stderr says :data:`READ_FAILURE`, which read,
  how many tries, how long. The caller still refuses: it judged nothing.

Kept beside ``gh_backoff.py`` rather than in it (that file is at its size cap). Python 3.8 compatible, stdlib only.
"""

# ruff: noqa: UP006, UP035, UP037, UP045 -- Python 3.8 compatible on purpose, like gh_backoff.

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Callable, Dict, List, Optional, Sequence, Tuple

#: Seconds one try may run, and the longest the environment may ask for.
READ_LIMIT_SECONDS = 60.0
READ_LIMIT_MAX_SECONDS = 300.0
READ_LIMIT_ENV = "HSTACK_GH_READ_LIMIT_SECONDS"
#: How the stderr of a read that never succeeded opens.
READ_FAILURE = "READ FAILURE, not a review finding"
#: The longest failure line, so a refusal that quotes it stays readable.
_LINE_LIMIT = 700


def _sibling(name: str) -> ModuleType:
    """The *name* module beside this file, by its path: the merge gate runs in a checkout whose own files, or an
    unrelated module of the same name on ``sys.path``, must never stand in for it. A loaded one is reused."""
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot build an import spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module


gh_backoff = _sibling("gh_backoff")


def read_limit_seconds() -> float:
    """Seconds one try may run: the default, or a LONGER value from the environment, at most
    :data:`READ_LIMIT_MAX_SECONDS`. A malformed or shorter value keeps the default, said on stderr."""
    raw = os.environ.get(READ_LIMIT_ENV, "").strip()
    if not raw:
        return READ_LIMIT_SECONDS
    try:
        asked = float(raw)
    except ValueError:
        asked = 0.0
    if asked >= READ_LIMIT_SECONDS:  # false for nan too
        return min(asked, READ_LIMIT_MAX_SECONDS)
    print(f"gh-bounded-read: {READ_LIMIT_ENV}={raw!r} is not a number of seconds of at least {READ_LIMIT_SECONDS:g}; "
          "the default stays", file=sys.stderr)
    return READ_LIMIT_SECONDS


def _failed(done: "subprocess.CompletedProcess[str]", label: str, tries: int, limit: float,
            seconds: float) -> "subprocess.CompletedProcess[str]":
    cause = " ".join((done.stderr or "").split())
    line = (f"{READ_FAILURE}: {label} was not answered (tries: {tries}, at most {limit:g} s each, {seconds:.0f} s in "
            f"all). Nothing was judged: run the command again. Cause: {cause}")
    return subprocess.CompletedProcess(done.args, done.returncode or 1, "", line[:_LINE_LIMIT] + "\n")


def bounded_read(argv: Sequence[str], what: Optional[str] = None, *, env: Optional[Dict[str, str]] = None,
                 cwd: Optional[str] = None, raw: bool = False,
                 probe: Optional[Callable[[], Optional[Tuple[int, str]]]] = None,
                 sleep: Optional[Callable[[float], None]] = None) -> "subprocess.CompletedProcess[str]":
    """Run the ``gh`` or ``git`` read *argv* under the rules of this module and return its answer, as text.

    *what* names the read in messages; *raw* keeps its very bytes (``surrogateescape``). A ``gh`` call that is not a
    read raises ``ValueError``: a write GitHub may have committed before its answer was lost is never replayed. A
    program that cannot start raises ``OSError``.
    """
    command, label, limit = list(argv), what or " ".join(argv[:4]), read_limit_seconds()
    if command[0] == "gh" and not gh_backoff.is_read_call(command):
        raise ValueError(f"bounded_read runs reads only, never {label!r}")
    starts: List[float] = []

    def call() -> "subprocess.CompletedProcess[str]":
        starts.append(time.monotonic())
        done = subprocess.run(command, capture_output=True, text=not raw, check=False, timeout=limit, env=env, cwd=cwd)
        if not raw:
            return done
        out, err = (part.decode("utf-8", "surrogateescape") for part in (done.stdout, done.stderr))
        return subprocess.CompletedProcess(done.args, done.returncode, out, err)

    done: subprocess.CompletedProcess[str] = gh_backoff.run_with_backoff(call, label, probe=probe, sleep=sleep)
    if gh_backoff.gave_up_line(done) is None and gh_backoff.refusal_line(done) is None:
        return done
    return _failed(done, label, len(starts), limit, time.monotonic() - starts[0])


def read_failure(proc: "subprocess.CompletedProcess[str]") -> Optional[str]:
    """The line a :func:`bounded_read` that never succeeded left on its stderr, else ``None`` (a definite answer)."""
    first = (proc.stderr or "").split("\n", 1)[0]
    return first if first.startswith(READ_FAILURE) else None
