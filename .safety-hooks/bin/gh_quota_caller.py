#!/usr/bin/env python3
"""Name the script that made a gh call, past the gh shims between it and the wrapper (hstack#6796).

The call ledger (``gh_quota_ledger.py``, hstack#4183) names a call's caller by its PARENT process. A repository may
put its own ``gh`` shim first on PATH, a script that answers some ``gh`` commands itself and hands the rest to the
next ``gh`` (a consumer's REST shim for ``gh issue view``, 2026-12-15). Every call such a shim passes on then reads
as the shim's: on 2026-12-21, when the account's 5,000/h REST bucket ran dry at about 00:01 and 01:51 Paris, a shim
was the top caller of the hour with about 2,300 counted calls, and nothing said which of the sweeps, deferral tools
and classifiers behind it made them.

:func:`past_gh_layers` walks up the parent chain while a process is a gh LAYER (:func:`is_gh_layer`) and returns the
first process that is not, plus the nearest layer it passed, which the ledger writes as ``via``. A layer is told by
gh's own vocabulary only, never by a repository or script name, so the same rule fits every consumer:

- a program, or an interpreter's script file, whose base name is ``gh`` (a wrapper still running, not exec'd);
- a script run as ``<interpreter> <existing file> api ...`` or ``<interpreter> <existing file> <gh group> <gh verb>
  ...``, with gh's own command words as its first arguments (``issue view``, ``pr list``). One gh word is not enough:
  a script's own subcommand (``run``, ``status``) is often a gh group too.

Only the membership of those words in gh's vocabulary is tested; no argument is ever returned or written.
A walk that cannot go on (the parent is gone, ``ps`` fails, ``MAX_LAYERS`` layers deep) names the nearest layer as
the caller, which is what the ledger wrote before this module existed, so a failure never loses a call.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Collection, Sequence
from pathlib import Path

#: The most gh layers walked past: a shim, a ledger shim and a wrapper are three; more is a loop or a misreading.
MAX_LAYERS = 4
GH_NAME = "gh"
API = "api"

Words = Sequence[str]


def on_path(name: str) -> bool:
    """Whether a bare name is an executable on PATH (``shutil`` is 12 ms of imports for this one question)."""
    return "/" not in name and any(os.path.isfile(path) and os.access(path, os.X_OK)
                                   for path in (os.path.join(folder, name) for folder in os.get_exec_path()))


def is_gh_layer(words: Words, groups: Collection[str], verbs: Collection[str],
                interpreter: Callable[[str], bool]) -> bool:
    """Whether ``words`` (a command line) runs a gh shim: a program or script named ``gh``, or a script run as
    ``<interpreter> <file> api ...`` or ``<interpreter> <file> <gh group> <gh verb> ...``. ``interpreter`` tells
    whether a word runs the next word."""
    if not words:
        return False
    if not interpreter(words[0]):
        return Path(words[0].lstrip("-")).name == GH_NAME
    if len(words) < 2 or words[1].startswith("-") or not Path(words[1]).is_file():
        return False
    if Path(words[1]).name == GH_NAME or list(words[2:3]) == [API]:
        return True
    return len(words) > 3 and words[2] in groups and words[3] in verbs


def _ps(column: str, pid: int) -> subprocess.CompletedProcess[str]:
    """One column of ``pid``, asked once per gh call: the App identity and the ledger both name the caller."""
    from gh_quota_credential import once  # beside this file

    return once(("ps", column, str(pid)),
                lambda: subprocess.run(["ps", "-ww", "-o", column, "-p", str(pid)], capture_output=True, text=True,
                                       timeout=5, check=False))


def parent_words(pid: int) -> list[str]:
    """Process ``pid``'s command line as words (``/proc`` on Linux, ``ps`` elsewhere); OSError names a failed read.
    Moved here from ``gh_quota_ledger`` (hstack#6796), which still imports it under this name."""
    proc = Path(f"/proc/{pid}/cmdline")
    if proc.exists():
        return [word.decode("utf-8", "replace") for word in proc.read_bytes().split(b"\0") if word]
    done = _ps("command=", pid)
    if done.returncode != 0 or not done.stdout.strip():
        raise OSError(f"ps -ww -o command= -p {pid} exited {done.returncode}: "
                      f"{done.stderr.strip()[:120] or 'no output (the process is gone)'}")
    return done.stdout.split()


def ppid_of(pid: int) -> int:
    """The parent pid of ``pid`` (``/proc`` on Linux, ``ps`` elsewhere); OSError names a failed read."""
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        # "<pid> (<comm>) <state> <ppid> ...": the comm may hold spaces and parentheses, so split after the LAST ")".
        return int(stat.read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()[1])
    done = _ps("ppid=", pid)
    if done.returncode != 0 or not done.stdout.strip():
        raise OSError(f"ps -o ppid= -p {pid} exited {done.returncode}: "
                      f"{done.stderr.strip()[:120] or 'no output (the process is gone)'}")
    return int(done.stdout.strip())


def past_gh_layers(pid: int, words_of: Callable[[int], list[str]], is_layer: Callable[[Words], bool],
                   parent_of: Callable[[int], int] = ppid_of) -> tuple[list[str], list[str]]:
    """``(caller words, nearest layer words)`` for the process ``pid``; the layer is ``[]`` when ``pid`` is no gh
    layer. A failed read of ``pid`` itself raises (the ledger says it and records the call as unattributed); a walk
    that cannot go further names the nearest layer as the caller, with no ``via``."""
    words = words_of(pid)
    if not is_layer(words):
        return words, []
    layer = words
    for _ in range(MAX_LAYERS):
        try:
            pid = parent_of(pid)
            words = words_of(pid) if pid > 1 else []
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            return layer, []
        if not words:
            return layer, []
        if not is_layer(words):
            return words, layer
    return layer, []
