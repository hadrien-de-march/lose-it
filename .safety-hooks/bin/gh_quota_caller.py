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
:func:`script_behind` names who runs an INLINE program (``python3 -c``, ``python3 -``, ``perl -e``): the nearest
ancestor that runs a script file or a module. On 2026-12-22 inline programs were 30 % of a day's counted calls on the
user's bucket, and most were a ``perl -e`` time limit inside a scheduled script and the merge gate's own ``python3 -``.
A walk that cannot go on (the parent is gone, ``ps`` fails, ``MAX_LAYERS`` layers deep) names the nearest layer as
the caller, which is what the ledger wrote before this module existed, so a failure never loses a call.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable, Collection, Sequence
from pathlib import Path

#: The most gh layers walked past: a shim, a ledger shim and a wrapper are three; more is a loop or a misreading.
MAX_LAYERS = 4
#: The most processes :func:`script_behind` climbs: a subshell or two and a time-limit wrapper stay well under it.
MAX_ANCESTORS = 8
GH_NAME = "gh"
API = "api"
MODULE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
INTERPRETERS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish", "env", "python", "uv", "node", "perl", "ruby"})
#: Interpreters whose inline program is a step INSIDE a script (a heredoc, a time limit), so the script is named. A
#: shell is not one: an agent's ``zsh -c`` is a caller of its own, told apart by its session.
INLINE_PROGRAMS = frozenset({"python", "perl", "node", "ruby"})
#: Python switches that take no value: the word after them is still the script (``-X``, ``-W``, ``-c``, ``-m`` are not).
PYTHON_SWITCHES = re.compile(r"-[bBdEiIOPqRsSuvx]+")
#: Each interpreter's word that announces inline code (``-``: stdin), alone or after its valueless switches (``-uc``,
#: ``-we``), the code in the next word or attached. The letters are its own: ``-E`` runs code in Perl and names an
#: encoding in Ruby.
INLINE_CODE = {
    "python": re.compile(r"-|-[bBdEiIOPqRsSuvx]*c.*", re.DOTALL),
    "perl": re.compile(r"-|-[acnplswW]*[eE].*", re.DOTALL),
    "node": re.compile(r"-|-e|-p|-pe|--(?:eval|print)(?:=.*)?", re.DOTALL),
    "ruby": re.compile(r"-|-[acnplsw]*e.*", re.DOTALL),
}
NO_SCRIPT = "(no script file)"
#: macOS: the ``sysctl`` name of a process's arguments (CTL_KERN, KERN_PROCARGS2) and its ``kern.argmax``, the most
#: they and the environment take together; the ``proc_pidinfo`` flavour whose 136-byte answer holds the parent pid at
#: byte 16.
KERN_PROCARGS2, ARGUMENT_BYTES = (1, 49), 1024 * 1024
PROC_PIDTBSDINFO, BSDINFO_BYTES = 3, 136
PS_PRINTS_AS_IS = re.compile(rb"[ -\[\]-~]+")

Words = Sequence[str]


def on_path(name: str) -> bool:
    """Whether a bare name is an executable on PATH (``shutil`` is 12 ms of imports for this one question)."""
    return "/" not in name and any(os.path.isfile(path) and os.access(path, os.X_OK)
                                   for path in (os.path.join(folder, name) for folder in os.get_exec_path()))


def family(word: str) -> str:
    """``python`` for ``python3.14`` and for the macOS framework's ``Python``."""
    return Path(word).name.lower().rstrip("0123456789.")


def interpreter(word: str) -> bool:
    """``bash``, ``python3.14``, the macOS framework's ``Python``: a program that runs the NEXT word."""
    return family(word) in INTERPRETERS


def _program(word: str) -> str | None:
    """``word`` when it names an executable (a file, or a name on PATH; a login shell's ``-zsh`` counts), else None."""
    name = word.lstrip("-")
    return name if name and (os.path.isfile(name) or on_path(name)) else None


def script_name(words: Sequence[str]) -> str:
    """What the parent runs, NEVER an argument of it (#4186 review: any argument can carry a credential).

    Two exact invocation forms, and no scan of the arguments (operator, 2026-11-11, after round 4 found a scan that
    read past ``bash -c``): ``<interpreter> <existing file>`` names the file, and ``python -m <module>`` the module.
    Python's first form may carry switches from the closed set that takes no value (``python3 -u <file>``), so the
    word named is still the script Python runs. A program that is not an interpreter is named itself. Everything else
    (inline code, stdin, a shell's options, ``env VAR=x ...``) reads ``<interpreter> (no script file)``.
    """
    if not words:
        return "unattributed (empty command line)"
    program = _program(words[0])
    if program is None:
        return "unattributed (argv[0] names no executable)"
    name = Path(program).name
    if not interpreter(program):
        return program
    if len(words) > 1 and not words[1].startswith("-") and os.path.isfile(words[1]):
        return words[1]
    if family(name) == "python":
        if len(words) > 2 and words[1] == "-m" and MODULE_NAME.fullmatch(words[2]):
            return f"{name} -m {words[2]}"
        script = next((word for word in words[1:] if not PYTHON_SWITCHES.fullmatch(word)), "")
        if script and not script.startswith("-") and os.path.isfile(script):
            return script
    return f"{name} {NO_SCRIPT}"


def runs_script(words: Sequence[str]) -> bool:
    """Whether ``script_name`` names a file or a module that an interpreter runs."""
    return bool(words) and interpreter(words[0]) and not script_name(words).endswith(")")


def inline_program(words: Words) -> bool:
    """Whether ``words`` runs code given inline or on stdin (``INLINE_PROGRAMS``), the only caller that is replaced by
    the script it runs in. A module behind a switch (``python3 -u -m tool``) or an option not known here keeps its own
    name. Reads up to the first word that is not a valueless Python switch, never past it."""
    program = family(words[0]) if words else ""
    if program not in INLINE_PROGRAMS:
        return False
    arguments = iter(words)
    next(arguments)  # the program; the rest is read one word at a time, up to the option that decides
    option = next((word for word in arguments if program != "python" or not PYTHON_SWITCHES.fullmatch(word)), "-")
    return INLINE_CODE[program].fullmatch(option) is not None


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


def command_line(raw: bytes) -> str:
    """The line ``ps -ww -o command=`` prints for one ``KERN_PROCARGS2`` answer of macOS (the number of arguments, the
    program's path, NUL padding, the arguments, the environment), or ``""`` when only ``ps`` can say: an answer that is
    cut off or blank, and a line ``ps`` would escape (a control character, a backslash, a byte outside ASCII)."""
    count = int.from_bytes(raw[:4], sys.byteorder)
    words = raw[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0")
    line = b" ".join(words[:count]) if 0 < count < len(words) else b""  # each argument ends with a NUL
    return line.decode("ascii") if line.strip() and PS_PRINTS_AS_IS.fullmatch(line) else ""


def _kernel_answer(column: str, pid: int) -> str:
    """What ``ps`` prints for ``pid``, read from the macOS kernel without starting a process; ``""`` when the kernel
    does not answer (the process is gone, or another user's) or the platform is another, so that ``ps`` is asked."""
    if sys.platform != "darwin":
        return ""
    try:
        import ctypes  # 4 ms, on the one platform without /proc

        system = ctypes.CDLL(None)
    except (ImportError, OSError):
        return ""  # a Python built without it: ps gives the same answer
    buffer = ctypes.create_string_buffer(ARGUMENT_BYTES)
    if column == "ppid=":
        size = system.proc_pidinfo(pid, PROC_PIDTBSDINFO, ctypes.c_uint64(0), buffer, BSDINFO_BYTES)
        return str(int.from_bytes(buffer[16:20], sys.byteorder)) if size == BSDINFO_BYTES else ""
    used = ctypes.c_size_t(ARGUMENT_BYTES)
    failed = system.sysctl((ctypes.c_int * 3)(*KERN_PROCARGS2, pid), 3, buffer, ctypes.byref(used), None,
                           ctypes.c_size_t(0))
    # An answer longer than the buffer keeps its END, the environment, which must never be read as the arguments.
    return "" if failed or used.value >= ARGUMENT_BYTES else command_line(ctypes.string_at(buffer, used.value))


def _ps(column: str, pid: int) -> subprocess.CompletedProcess[str]:
    """One column of ``pid``, asked once per gh call: the App identity and the ledger both name the caller. ``ps`` is
    started only when the kernel's own answer is missing or would read differently (2026-12-24: every gh call on the
    shared Mac started it one to three times, about 25,000 calls an hour)."""
    from gh_quota_credential import once  # beside this file

    def ask() -> subprocess.CompletedProcess[str]:
        argv = ["ps", "-ww", "-o", column, "-p", str(pid)]
        known = _kernel_answer(column, pid)
        if known:
            return subprocess.CompletedProcess(argv, 0, known + "\n", "")
        return subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False)

    return once(("ps", column, str(pid)), ask)


def parent_words(pid: int) -> list[str]:
    """Process ``pid``'s command line as words, never none (``/proc`` on Linux, ``ps`` elsewhere); OSError names a
    failed read, an empty command line included. Moved here from ``gh_quota_ledger`` (hstack#6796), which still
    imports it under this name."""
    proc = Path(f"/proc/{pid}/cmdline")
    if proc.exists():
        words = [word.decode("utf-8", "replace") for word in proc.read_bytes().split(b"\0") if word]
        if not words:
            # No process number here: the ledger writes this text as the caller, one name for all such calls.
            raise OSError("empty command line, an exited process or a kernel thread")
        return words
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
    that cannot go further names the nearest layer as the caller, with no ``via``, and says a failed read on stderr."""
    words = words_of(pid)
    if not is_layer(words):
        return words, []
    layer = words
    for _ in range(MAX_LAYERS):
        try:
            pid = parent_of(pid)
            words = words_of(pid) if pid > 1 else []
        except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
            print(f"hstack/gh: call ledger could not read who runs a gh shim, at process {pid} "
                  f"({type(exc).__name__}: {exc}); recording the nearest shim as the caller", file=sys.stderr)
            return layer, []
        if not words:
            return layer, []
        if not is_layer(words):
            return words, layer
    return layer, []


def script_behind(pid: int, words_of: Callable[[int], list[str]], is_layer: Callable[[Words], bool],
                  parent_of: Callable[[int], int] = ppid_of) -> list[str]:
    """The command line of the nearest ancestor of ``pid`` that runs a script (``runs_script``), else ``[]``.

    gh layers, unnamed shells and inline programs are climbed past. Any other program ends the walk (a terminal, an
    agent's own binary, launchd, a module behind a switch), as does a failed read, said on stderr: the caller then
    keeps the name it had."""
    for _ in range(MAX_ANCESTORS):
        try:
            pid = parent_of(pid)
            words = words_of(pid) if pid > 1 else []
        except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
            print(f"hstack/gh: call ledger could not read the ancestor of an inline caller at process {pid} "
                  f"({type(exc).__name__}: {exc}); the call keeps the inline program's own name", file=sys.stderr)
            return []
        if is_layer(words):
            continue
        if not words or not interpreter(words[0]):
            return []
        if runs_script(words):
            return words
        if family(words[0]) in INLINE_PROGRAMS and not inline_program(words):
            return []
    return []
