"""After the gh quota floor refuses one REST read, the board run starts no further REST read of that account.

The floor (``gh_quota_floor.py``, exit 75) refuses every bulk REST read until the bucket resets, so each read a board
still sends is one more refusal: on 2026-12-23 one run added five, half of what the host row ``gh_rest_floor`` allows
in 24 h. :class:`FloorStop` keeps the first refusal of a run, per account, because each account has its own bucket.
Every later REST read of that account is answered here, with the reset the refusal named, so its row reads UNKNOWN and
the run ends normally. GraphQL and local commands spend another bucket or none, and are still sent. A quota the floor
could not read (``QUOTA UNKNOWN``) names no reset and may answer again at once: it never stops the run.

A read already under way at the first refusal can still be refused: the ``reviews`` section has up to
``reviews_batch.READERS`` at a time, every other section has one.

Both doors of the board share one :class:`FloorStop` per run: its reader's runner (:func:`stopping_runner`, in
``cli.build_context``) and an owner's runner (``owner_reader``), registered against the reader as in ``gh_throttle``.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Final
from weakref import WeakKeyDictionary

from check_platform.api_budget import cost_of

FLOOR_EXIT: Final = 75
FLOOR_MARKER: Final = "QUOTA FLOOR"
RESET: Final = re.compile(r"The bucket resets at [^.]*?\(in \d+ s\)")
#: The bucket of the board's own login; ``owner_reader.bucket_of`` names the one an owner's runner spends.
BOARD_BUCKET: Final = "board"

Proc = subprocess.CompletedProcess[str]
Runner = Callable[[Sequence[str]], Proc]


@dataclass
class FloorStop:
    """The accounts whose REST reads the floor refused in this board run, each with the reset it named."""

    refused: dict[str, str] = field(default_factory=dict)

    def answer(self, bucket: str, argv: Sequence[str]) -> Proc | None:
        """The answer of a read that must not be sent, else ``None``: send it."""
        resource, units = cost_of(argv)
        if bucket not in self.refused or resource != "core" or not units:
            return None
        return subprocess.CompletedProcess(
            ["gh", *argv], FLOOR_EXIT, "",
            f"not sent: the gh quota floor refused an earlier REST read of this board run. {self.refused[bucket]}")

    def note(self, bucket: str, proc: Proc) -> Proc:
        """``proc`` as it is, remembered when it is the floor's refusal."""
        text = proc.stderr or ""
        if proc.returncode == FLOOR_EXIT and FLOOR_MARKER in text:
            reset = RESET.search(text)
            self.refused.setdefault(bucket, reset[0] if reset else "The refusal named no reset.")
        return proc


_STOPS: WeakKeyDictionary[object, FloorStop] = WeakKeyDictionary()


def share(reader: object, stop: FloorStop) -> None:
    """Register ``stop`` as the run's stop of ``reader`` (the board's ``GhReader``), as ``gh_throttle.share``."""
    _STOPS[reader] = stop


def stop_of(reader: object) -> FloorStop:
    """The run's stop of ``reader``; a reader nobody registered gets its own."""
    return _STOPS.setdefault(reader, FloorStop())


def stopping_runner(inner: Runner, stop: FloorStop, *, on_stop: Callable[[], None]) -> Runner:
    """``inner`` for the board's own login, until the floor refuses it.

    ``on_stop`` runs for each read not sent: the reader counted it before handing it over, and its counter holds sent
    calls only.
    """

    def run(argv: Sequence[str]) -> Proc:
        stopped = stop.answer(BOARD_BUCKET, argv)
        if stopped is not None:
            on_stop()
            return stopped
        return stop.note(BOARD_BUCKET, inner(argv))

    return run
