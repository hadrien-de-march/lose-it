"""Start a small macOS service with the priority of a foreground app, so a loaded Mac does not make it wait.

Measured on a 16-CPU Mac at load 250-300 (macOS 27.3, 2026-12-23): 0.3 s of CPU took 8 to 11 s of wall time in an
ordinary process, a launchd job of ``ProcessType Interactive`` included, and 0.3 s in one started through
``/usr/sbin/taskpolicy -a``. What that start gives, and what it does not:

* the program's MAIN thread has the priority. It survives ``exec``: a bash script that execs python hands it on;
* any OTHER thread stays slow (11.3 s) until it calls :func:`foreground_thread` itself (0.3 s). Without the
  foreground start the class changes nothing, so the call does not ask for it: the threads of a service with
  ``foreground: false`` stay ordinary;
* a CHILD process does not inherit it. One the service waits for is started with :func:`child_command` (``top``:
  55 to 67 s became 1.9 s); every other child, an agent's shell or a test run, keeps its ordinary priority.

THE RULE. Only a small service that someone or something waits for: this priority goes ahead of everything else on
the Mac, so a job on it that uses much CPU slows every other one, and with every job on it nothing is first any more.
Never research, tests, agent shells or batch jobs. :data:`DEFAULT_SERVICES` lists hstack's own; a repository adds its
own launchd labels in ``.hstack.yaml``, and no renderer decides by itself::

    launchd_foreground:
      services: [com.example.push-spool, com.example.agent-room-runner.*]   # exact, or three parts and a last `.*`

For a renderer of a plist (nothing here reads or changes launchd)::

    services = DEFAULT_SERVICES + declared_services(repo / ".hstack.yaml")
    plist["ProgramArguments"] = service_command(label, ["/bin/bash", tick], services)
    prefix, program = split_command(plist["ProgramArguments"])   # a reader looks past the prefix

:data:`PREFIX` is the one constant to compare a live job with: any other wrapper is not this module's.

Inside the service: ``ThreadPoolExecutor(8, initializer=foreground_thread)``, ``Thread(target=in_foreground(work))``,
``subprocess.run(child_command(["ssh", ...]))``. Off macOS, and where ``taskpolicy`` is missing, every command comes
back unchanged and every call does nothing, so the service always starts. A call the kernel refuses is said on stderr,
once per call and error code of a process, and the service goes on at its ordinary priority. Standard library only;
PyYAML is imported by :func:`declared_services` alone.
"""

from __future__ import annotations

import contextlib
import ctypes
import fnmatch
import functools
import os
import re
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # ParamSpec is newer than macOS's own python 3.9
    from typing import ParamSpec

    P = ParamSpec("P")

TASKPOLICY = "/usr/sbin/taskpolicy"
PREFIX = (TASKPOLICY, "-a")
CONFIG_KEY = "launchd_foreground"
#: hstack's own services on this priority. Read THE RULE above before adding one.
DEFAULT_SERVICES: tuple[str, ...] = (
    "com.*.hcloud-ci-scaler-launchd",  # a queued CI job waits for its tick
    "com.*.hcloud-ci-review-loop-launchd",  # a queued review waits for it
    "com.hstack.agent-room",  # the room hub, its runners and its Telegram relays: a person waits for the message
    "com.hstack.agent-room-runner.*",
    "com.hstack.agent-room-telegram.*",
    "com.hstack.voice-call",  # a live call
    "com.hstack.mem-governor",  # it must act before the memory is gone, so exactly when the Mac is loaded
)
_LABEL = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+|(?:[A-Za-z0-9_-]+\.){3,}\*")
_PRIO_DARWIN_ROLE = 6  # sys/resource.h
_ROLE_FOREGROUND = 2  # PRIO_DARWIN_ROLE_UI, what `taskpolicy -a` sets
_QOS_USER_INITIATED = 0x19  # sys/qos.h


class ForegroundConfigError(ValueError):
    """``launchd_foreground`` in ``.hstack.yaml`` cannot be read or is not a list of launchd labels."""


def supported() -> bool:
    """Whether this host can start a program with the priority: macOS with an executable ``taskpolicy``."""
    return sys.platform == "darwin" and os.access(TASKPOLICY, os.X_OK)


def split_command(argv: Sequence[str]) -> tuple[tuple[str, ...], list[str]]:
    """``(prefix, program)`` of a command: the prefix is :data:`PREFIX` or empty. No other wrapper is recognised:
    it stays in the program, for the reader to refuse."""
    words = list(argv)
    return (PREFIX, words[len(PREFIX):]) if tuple(words[:len(PREFIX)]) == PREFIX else ((), words)


def foreground_command(argv: Sequence[str]) -> list[str]:
    """``argv`` started with the priority; unchanged where :func:`supported` is false or it has the prefix already."""
    prefix, program = split_command(argv)
    return [*PREFIX, *program] if prefix or supported() else program


def is_service(label: str, services: Sequence[str] = DEFAULT_SERVICES) -> bool:
    return any(fnmatch.fnmatchcase(label, pattern) for pattern in services)


def service_command(label: str, argv: Sequence[str], services: Sequence[str] = DEFAULT_SERVICES) -> list[str]:
    """The ``ProgramArguments`` of the launchd job ``label``: with the priority only when ``services`` names it."""
    return foreground_command(argv) if is_service(label, services) else list(argv)


def declared_services(config: Path) -> tuple[str, ...]:
    """The labels a repository's ``.hstack.yaml`` adds; ``()`` without the block, an error naming the file for a
    wrong one."""
    import yaml  # noqa: PLC0415 -- only a renderer that reads the config needs PyYAML

    try:
        loaded = yaml.safe_load(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ForegroundConfigError(f"{config}: could not be read: {type(exc).__name__}: {exc}") from exc
    block = loaded.get(CONFIG_KEY) if isinstance(loaded, dict) else None
    if block is None:
        return ()
    if not isinstance(block, dict) or set(block) != {"services"} or not isinstance(block["services"], list):
        raise ForegroundConfigError(f"{config}: `{CONFIG_KEY}` must hold exactly `services`, a list; got {block!r}")
    wrong = [name for name in block["services"] if not isinstance(name, str) or not _LABEL.fullmatch(name)]
    if wrong:
        raise ForegroundConfigError(f"{config}: `{CONFIG_KEY}.services` takes launchd labels, exact or with three "
                                    f"parts and a last `.*`; got {wrong!r}")
    return tuple(str(name) for name in block["services"])


@functools.cache
def _libc() -> ctypes.CDLL:
    return ctypes.CDLL(None, use_errno=True)


#: ``(call, error code)`` already said by this process: a hub starts one thread per request.
_SAID: set[tuple[str, int]] = set()
_SAID_LOCK = threading.Lock()


def _say_once(call: str, code: int, line: str) -> None:
    # A pool whose initializer raises runs nothing: a log on a full disk must not stop the worker. The line counts as
    # said only once it is written, so the next refusal tries again.
    with _SAID_LOCK, contextlib.suppress(OSError):
        if (call, code) not in _SAID:
            print(f"launchd_foreground: WARNING: {line} (said once per error code)", file=sys.stderr, flush=True)
            _SAID.add((call, code))


def is_foreground() -> bool:
    """Whether this process was started with the priority (the kernel's answer, so an unwrapped start reads false).
    Raises ``OSError`` when the kernel does not answer: -1 is then a failure, not an ordinary process."""
    if sys.platform != "darwin":
        return False
    libc = _libc()
    ctypes.set_errno(0)  # -1 may be an answer, and an earlier call may have left an errno
    role = int(libc.getpriority(_PRIO_DARWIN_ROLE, 0))
    error = ctypes.get_errno()
    if role == -1 and error:
        raise OSError(error, f"getpriority(PRIO_DARWIN_ROLE) of process {os.getpid()}: {os.strerror(error)}")
    return role == _ROLE_FOREGROUND


def _foreground_or_said(who: str) -> bool:
    """:func:`is_foreground`; a role the kernel does not tell is said and counts as the ordinary priority."""
    try:
        return is_foreground()
    except OSError as exc:
        _say_once("getpriority", exc.errno or 0, f"{exc}; {who} the ordinary priority")
        return False


def child_command(argv: Sequence[str]) -> list[str]:
    """The command of a short child this process waits for: with the priority exactly when this process has it. A role
    the kernel does not tell is said, and the child starts at the ordinary priority: slower on a loaded Mac, but the
    memory governor's ``top`` and the scaler's ssh still run."""
    who = argv[0] if argv else "an empty command"
    return foreground_command(argv) if _foreground_or_said(f"{who} starts at") else list(argv)


def foreground_thread() -> bool:
    """Give the CALLING thread the priority its process was started with; whether the kernel took it. In a process that
    was not started with it (:func:`is_foreground`) nothing is asked. A refusal is said and leaves the thread as it was:
    slower on a loaded Mac, never wrong."""
    if not _foreground_or_said(f"thread {threading.current_thread().name!r} keeps"):
        return False
    code = int(_libc().pthread_set_qos_class_self_np(ctypes.c_uint(_QOS_USER_INITIATED), ctypes.c_int(0)))
    if code:  # a pthread call returns its error, it does not set errno
        _say_once("pthread_set_qos_class_self_np", code, f"thread {threading.current_thread().name!r} keeps its "
                  f"priority: QoS class {_QOS_USER_INITIATED:#x} was refused with error {code} ({os.strerror(code)})")
    return code == 0


def in_foreground(work: Callable[P, object]) -> Callable[P, None]:  # noqa: UP047 - python 3.9 has no such syntax
    """``work`` as a thread's target that calls :func:`foreground_thread` first."""

    @functools.wraps(work)
    def run(*args: P.args, **kwargs: P.kwargs) -> None:
        foreground_thread()
        work(*args, **kwargs)

    return run
