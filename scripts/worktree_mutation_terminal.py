"""Foreground terminal ownership and job control for mutation supervisors."""
from __future__ import annotations

import errno
import os
import signal

CANCEL_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT)


def set_terminal_group(fd: int, group: int) -> None:
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, (signal.SIGTTOU,))
    try:
        os.tcsetpgrp(fd, group)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def give_terminal(child: int) -> tuple[int, int] | None:
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError as exc:
        if exc.errno in (errno.ENXIO, errno.ENODEV, errno.ENOTTY):
            return None
        raise
    try:
        job_group = os.getpgrp()
        if os.tcgetpgrp(fd) == job_group:
            set_terminal_group(fd, child)
        # Background jobs still need stop/continue state, without taking the shell's terminal.
        return fd, job_group
    except BaseException:
        os.close(fd)
        raise


def reclaim_terminal(terminal: tuple[int, int] | None, child: int) -> None:
    """Take the terminal back from `child`'s group, leaving the fd open.

    A tty Ctrl-C is delivered to whichever group OWNS the terminal. While that
    is still the child's, a supervisor draining the child's survivors cannot
    observe an interrupt at all -- the drain reads exactly like an uninterrupted
    one. Reclaiming before such a drain is what makes the interrupt visible.
    """
    if terminal is None:
        return
    fd, previous_group = terminal
    if os.tcgetpgrp(fd) == child:
        set_terminal_group(fd, previous_group)


def restore_terminal(terminal: tuple[int, int] | None, child: int) -> None:
    if terminal is None:
        return
    try:
        reclaim_terminal(terminal, child)
    finally:
        os.close(terminal[0])


def _suspend_job(child: int, terminal: tuple[int, int]) -> None:
    fd, job_group = terminal
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, (*CANCEL_SIGNALS, signal.SIGALRM))
    handler = signal.signal(signal.SIGTSTP, signal.SIG_DFL)
    try:
        if os.tcgetpgrp(fd) == child:
            set_terminal_group(fd, job_group)
        # The GC caller may share this job group; it must stop too for Bash to regain its prompt.
        os.killpg(job_group, signal.SIGTSTP)
        if os.tcgetpgrp(fd) == job_group:
            set_terminal_group(fd, child)  # fg grants the terminal; bg must leave it with the shell.
        try:
            os.killpg(child, signal.SIGCONT)
        except ProcessLookupError:
            pass  # The stopped child can have been killed while the shell owned the terminal.
    finally:
        signal.signal(signal.SIGTSTP, handler)
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


def wait_child_status(child: int, terminal: tuple[int, int] | None) -> int:
    while True:
        _, status = os.waitpid(child, os.WUNTRACED)
        if not os.WIFSTOPPED(status):
            return status
        if terminal is not None:
            _suspend_job(child, terminal)
