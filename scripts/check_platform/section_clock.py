"""Each section's wall time and its deadline, for one board run (hstack#6443).

On a loaded host under GitHub throttling the board was killed at 280 s and at 25 min with no output, so nothing said
which section held it. Every section now runs under :meth:`SectionClock.section`:

- its start and end are recorded, and :meth:`SectionClock.summary` is ONE stderr line at the end of the run naming each
  section's wall time, the total and the deadline;
- on SIGTERM or SIGINT (:meth:`SectionClock.on_signals`) the same line names the sections finished and the one still
  running, then the board exits ``128 + signal``: a killed run still names its slow section;
- a section still running past ``section_deadline_seconds`` (the board config, default 900 s) is interrupted by
  ``SIGALRM``: it becomes ONE UNKNOWN row naming the deadline (:func:`deadline_row`), and the next section runs. The
  interruption is a :class:`SectionDeadline`, a ``BaseException``, so no row guard (``except Exception``) swallows it;
  a ``gh`` child running at that instant is killed by :func:`subprocess.run`'s own cleanup.

The alarm can only be armed from the main thread of a platform that has ``SIGALRM``; elsewhere the section runs to its
end and the summary says ``deadline not enforced``, never a silent pass.
"""

from __future__ import annotations

import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import FrameType

from check_platform.rows import BOARD_COMMAND, Row, Status

_HANDLED_SIGNALS = (signal.SIGTERM, signal.SIGINT)


class SectionDeadline(BaseException):  # noqa: N818 - an interruption, not an error a row guard may catch
    """A section ran past its deadline; raised by the ``SIGALRM`` handler inside it."""

    def __init__(self, section: str, seconds: float) -> None:
        super().__init__(f"section {section} ran past its {seconds:g}s deadline (check_platform."
                         f"section_deadline_seconds); its rows were not measured this run")
        self.section = section
        self.seconds = seconds


def deadline_row(section: str, exc: SectionDeadline) -> Row:
    """The ONE UNKNOWN row a section past its deadline becomes, naming the deadline and where to look."""
    return Row(f"{section}_section", section, Status.UNKNOWN, str(exc), "the section finishes within its deadline", (),
               f"rerun `{BOARD_COMMAND} --section {section}` and read the section wall-time line on stderr; a host "
               f"under load or GitHub throttling is the usual cause, raise check_platform.section_deadline_seconds "
               f"only if the section is slow on a quiet host")


def _can_alarm() -> bool:
    return hasattr(signal, "setitimer") and threading.current_thread() is threading.main_thread()


@dataclass
class SectionClock:
    """The run's section timings; ``deadline_seconds`` bounds each section (see the module docstring)."""

    deadline_seconds: float
    clock: Callable[[], float] = time.monotonic
    #: ``(section, wall seconds, outcome)`` of every section that ended, in run order.
    done: list[tuple[str, float, str]] = field(default_factory=list)
    #: The section running now and its start.
    running: tuple[str, float] | None = None
    enforced: bool = True

    def __post_init__(self) -> None:
        self.start = self.clock()

    def summary(self) -> str:
        """``check-platform: section wall times: cost 1.2s, ci 120.0s (past its 120s deadline), ...``."""
        now = self.clock()
        parts = [f"{name} {seconds:.1f}s" + ("" if outcome == "ok" else f" ({outcome})")
                 for name, seconds, outcome in self.done]
        if self.running is not None:
            parts.append(f"{self.running[0]} {now - self.running[1]:.1f}s (running)")
        enforced = "" if self.enforced else ", deadline not enforced (no SIGALRM in this thread)"
        return (f"check-platform: section wall times: {', '.join(parts) or 'none'}; total {now - self.start:.1f}s; "
                f"deadline {self.deadline_seconds:g}s per section{enforced}")

    @contextmanager
    def section(self, name: str) -> Iterator[None]:
        """Time ``name``; past the deadline raise :class:`SectionDeadline` inside it (main thread only)."""
        start = self.clock()
        self.running, outcome = (name, start), "ok"
        armed = _can_alarm()
        self.enforced = self.enforced and armed
        previous = signal.signal(signal.SIGALRM, self._expire(name)) if armed else None
        if armed:
            signal.setitimer(signal.ITIMER_REAL, self.deadline_seconds)
        try:
            yield
        except SectionDeadline:
            outcome = f"past its {self.deadline_seconds:g}s deadline"
            raise
        except BaseException:
            outcome = "raised"
            raise
        finally:
            if armed:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, previous)
            self.running = None
            self.done.append((name, self.clock() - start, outcome))

    def _expire(self, name: str) -> Callable[[int, FrameType | None], None]:
        seconds = self.deadline_seconds

        def expire(_signum: int, _frame: FrameType | None) -> None:
            raise SectionDeadline(name, seconds)

        return expire

    @contextmanager
    def on_signals(self) -> Iterator[None]:
        """While open, SIGTERM and SIGINT print :meth:`summary` (finished sections and the running one) on stderr, then
        exit ``128 + signal``; the previous handlers come back on close. Main thread only, as ``signal`` requires."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return

        def report(signum: int, _frame: FrameType | None) -> None:
            print(f"{self.summary()}; stopped by signal {signal.Signals(signum).name}", file=sys.stderr, flush=True)
            raise SystemExit(128 + signum)

        previous = {sig: signal.signal(sig, report) for sig in _HANDLED_SIGNALS}
        try:
            yield
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
