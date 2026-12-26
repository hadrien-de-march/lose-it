"""One monotonic deadline shared by the deploy gate's reads and retry pauses."""
from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TypeVar

_END: ContextVar[float | None] = ContextVar('deploy_evidence_deadline', default=None)
_CALL_CAP: ContextVar[float | None] = ContextVar('deploy_evidence_call_cap', default=None)
_BEFORE_CALL: ContextVar[Callable[[], None] | None] = ContextVar('deploy_evidence_before_call', default=None)
# gh flags whose NEXT argument is a payload or header value, never part of naming the request.
_VALUE_FLAGS = frozenset({'-f', '-F', '--field', '--raw-field', '-H', '--header', '--input'})
_STDERR_TAIL = 400
#: Seconds ONE read may take before it is killed and asked once more (hstack#6569: a stalled jobs page ate the whole
#: 480 s budget). The largest reads, a 3 MB compare or tree, take under 10 s even on a slow link.
READ_CALL_SECONDS = 60.0
_T = TypeVar('_T')


class DeadlineExpired(RuntimeError):
    """The check ran out of time; unread evidence cannot be accepted."""


class CallStalled(RuntimeError):
    """One ``gh`` child outlasted its own cap while the shared budget still had time (hstack#6569)."""


@contextmanager
def before_each_call(hook: Callable[[], None]) -> Iterator[None]:
    """Run ``hook`` before every child :func:`run` starts in this block (``deploy_evidence_turn``: give way there)."""
    token = _BEFORE_CALL.set(hook)
    try:
        yield
    finally:
        _BEFORE_CALL.reset(token)


@contextmanager
def call_cap(seconds: float) -> Iterator[None]:
    """Cap EACH child started here, so one stalled read cannot eat the whole budget; the budget still wins."""
    token = _CALL_CAP.set(seconds)
    try:
        yield
    finally:
        _CALL_CAP.reset(token)


def ask_twice(ask: Callable[[], _T], seconds: float | None = None) -> _T:  # noqa: UP047 (3.12-only syntax)
    """``ask()`` (one read) under :func:`call_cap`; a stalled one is asked once more, then :class:`CallStalled`."""
    try:
        with call_cap(READ_CALL_SECONDS if seconds is None else seconds):
            return ask()
    except CallStalled as exc:
        print(f'deploy-evidence: {exc}; asking once more', file=sys.stderr)
    try:
        with call_cap(READ_CALL_SECONDS if seconds is None else seconds):
            return ask()
    except CallStalled as exc:
        raise CallStalled(f'{exc}, twice: nothing was read') from exc


@contextmanager
def budget(seconds: float) -> Iterator[None]:
    """Install a budget without extending an enclosing check's deadline."""
    end = time.monotonic() + seconds
    parent = _END.get()
    token = _END.set(end if parent is None else min(parent, end))
    try:
        remaining()
        yield
    finally:
        _END.reset(token)


def remaining() -> float | None:
    """Seconds available, or None outside a bounded deploy check."""
    end = _END.get()
    if end is None:
        return None
    left = end - time.monotonic()
    if left <= 0:
        raise DeadlineExpired('Phase 0 deadline exhausted; remaining evidence was not read')
    return left


def pause(seconds: float, sleep: Callable[[float], None] = time.sleep) -> None:
    """Limit a poll/retry pause to the shared budget, then refuse an expired read."""
    left = remaining()
    sleep(seconds if left is None else min(seconds, left))
    remaining()


def run(argv: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Bound only this check's gh child; no live workflow is cancelled."""
    if (hook := _BEFORE_CALL.get()) is not None:
        hook()
    left, cap = remaining(), _CALL_CAP.get()
    if left is None and cap is None:
        return subprocess.run(argv, capture_output=True, text=True, check=False, env=env)
    if cap is not None and (left is None or cap < left):
        return _bounded_child(argv, env, cap, capped=True)
    assert left is not None
    return _bounded_child(argv, env, left)


def _bounded_child(argv: list[str], env: dict[str, str] | None, left: float, *,
                   capped: bool = False) -> subprocess.CompletedProcess[str]:
    import os
    import signal

    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          env=env, start_new_session=True) as proc:
        try:
            out, err = proc.communicate(timeout=left)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # The child may have exited at the deadline; its descendants still need draining.
            _, err = proc.communicate()
            if capped:
                raise CallStalled(f'`{_request(argv)}` gave no answer within {left:g} s') from exc
            raise DeadlineExpired(_expiry_message(argv, left, err)) from exc
        remaining()
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _request(argv: list[str]) -> str:
    """The command naming the read (subcommand, method, endpoint) with field and header values dropped."""
    shown: list[str] = []
    hide = False
    for arg in argv:
        flag, joined, _ = arg.partition('=')
        if hide:
            shown.append('<redacted>')
        elif joined and flag in _VALUE_FLAGS:
            shown.append(f'{flag}=<redacted>')
        else:
            shown.append(arg)
        hide = arg in _VALUE_FLAGS
    return ' '.join(shown)


def _expiry_message(argv: list[str], left: float, stderr: str) -> str:
    """Name WHICH read exhausted the budget; stdout is never quoted (it can be a credential)."""
    tail = stderr.strip()[-_STDERR_TAIL:]
    return (f'Phase 0 deadline exhausted while running `{_request(argv)}` '
            f'(killed after the {left:.1f}s that remained); stderr: {tail or '<empty>'}')
