"""Whose turn it is to walk the shard proofs: a deploy goes first, and one question is walked once at a time.

Two walks beside each other share one machine and one GitHub quota, and neither knew of the other: a deploy's check
could run out of its budget while a background check read the same runs.

THE RULES. A walk is a DEPLOY's (the default of ``deploy_evidence_gate.py``) or a BACKGROUND one (the proof refresher,
and the gate with ``--background``). They hold between processes that share ``state_dir`` on one machine.

* A deploy never waits for a background walk. It marks itself running (a shared lock) for as long as it walks.
* A background walk pauses before its next ``gh`` call while a deploy walks, and goes on when the deploy ends. All its
  pauses together last about ``walk_wait_share_percent`` of its own read budget at most (the last look may pass it by
  one poll); then it walks beside the deploy, so a day full of deploys never stops it for good.
* A deploy walk whose QUESTION (``deploy_evidence_kept_verdict``: commit, settings, rules, checkout) another deploy
  walk is answering waits for it, at most ``walk_wait_share_percent`` of what is left of its own budget. It then uses
  the green verdict the first one kept, or walks itself.

``walk_wait_share_percent: 0`` turns every wait off. The locks are kernel locks: they end with their process, however
it ends, so no stale marker is left to age. A lock that cannot be opened is named on stderr and the walk goes on
without it: this module orders work and never decides a verdict.
"""

from __future__ import annotations

import fcntl
import hashlib
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import IO

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_config import EvidenceConfig  # noqa: E402
from deploy_evidence_deadline import before_each_call, pause, remaining  # noqa: E402

#: The folder, under the gate's ``state_dir``, that holds the two lock files.
WALKS_DIR_NAME = "deploy-evidence-walks"
#: Every deploy walk holds this file's SHARED lock while it runs; a background walk asks whether anyone does.
DEPLOYS_LOCK = "deploys.lock"
#: One file for every question: each locks its own BYTE of it, so no file per question is left behind.
QUESTIONS_LOCK = "questions.lock"
#: How often a waiting walk looks again.
POLL_SECONDS = 1.0
#: A background walk's probe holds the deploy lock for an instant: a deploy retries this often, then walks unmarked.
MARK_TRIES = 20
MARK_PAUSE_SECONDS = 0.05
#: Two background probes can meet: only a lock found taken this many times in a row is read as a deploy's.
PROBE_TRIES = 3
PROBE_PAUSE_SECONDS = 0.01

_BACKGROUND: ContextVar[bool] = ContextVar("deploy_evidence_background_walk", default=False)


def _say(message: str) -> None:
    print(f"deploy-evidence: walk turn: {message}", file=sys.stderr)


def walks_folder(config: EvidenceConfig) -> Path:
    return config.state_path / WALKS_DIR_NAME


def _try_lock(handle: IO[str], how: int) -> bool:
    try:
        fcntl.flock(handle, how | fcntl.LOCK_NB)
    except BlockingIOError:  # "somebody holds it" is this function's answer, not a failure
        return False
    return True


def deploy_running(folder: Path) -> bool:
    """Whether a deploy's walk holds its mark now; the probe takes the lock for an instant and frees it."""
    if not folder.is_dir():
        return False  # no deploy has walked with this state_dir yet
    with (folder / DEPLOYS_LOCK).open("a") as handle:
        for attempt in range(PROBE_TRIES):
            if attempt:
                time.sleep(PROBE_PAUSE_SECONDS)
            if _try_lock(handle, fcntl.LOCK_EX):
                return False
    return True


def _mark_deploy(handle: IO[str]) -> None:
    for _ in range(MARK_TRIES):
        if _try_lock(handle, fcntl.LOCK_SH):
            return
        time.sleep(MARK_PAUSE_SECONDS)
    _say(f"the deploy mark {handle.name} stayed taken: this deploy walks unmarked, a background walk may run beside it")


def question_byte(question: str) -> int:
    """The offset in :data:`QUESTIONS_LOCK` that stands for ``question`` (56 bits of its hash)."""
    return int(hashlib.sha256(question.encode("utf-8")).hexdigest()[:14], 16)


def _try_question(handle: IO[str], offset: int) -> bool:
    """A POSIX record lock on one byte: EACCES and EAGAIN both mean that another process holds it."""
    try:
        fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, offset)
    except (BlockingIOError, PermissionError):  # "somebody holds it" is the answer, not a failure
        return False
    return True


def _wait_for_first(handle: IO[str], offset: int, bound: float) -> bool:
    """Take the question's lock, waiting at most ``bound`` seconds for its holder; whether this walk waited."""
    if _try_question(handle, offset):
        return False
    started = time.monotonic()
    _say(f"another deploy walk is answering this same question: waiting for it, at most {bound:.0f} s")
    while (waited := time.monotonic() - started) < bound:
        pause(min(POLL_SECONDS, bound - waited))
        if _try_question(handle, offset):
            _say(f"it ended after {time.monotonic() - started:.0f} s")
            return True
    _say(f"it still walks after {bound:.0f} s: this walk goes on by itself")
    return True


def _wait_bound(config: EvidenceConfig) -> float:
    left = remaining()
    return (config.phase0_budget_seconds if left is None else left) * config.walk_wait_share_percent / 100


@contextmanager
def deploy_turn(config: EvidenceConfig, question: str) -> Iterator[bool]:
    """Hold the deploy mark, and the question's lock when it is free in time, while the block walks.

    Yields whether this walk waited for another one on the same question. Inside :func:`background_turn` it holds
    nothing and yields ``False``: a background walk is not a deploy."""
    if _BACKGROUND.get() or config.walk_wait_share_percent == 0:
        yield False
        return
    folder, waited = walks_folder(config), False
    held: list[IO[str]] = []
    try:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            held.append((folder / DEPLOYS_LOCK).open("a"))
            _mark_deploy(held[0])
            held.append((folder / QUESTIONS_LOCK).open("a"))
            waited = _wait_for_first(held[1], question_byte(question), _wait_bound(config))
        except OSError as exc:
            _say(f"no lock under {folder} ({type(exc).__name__}: {exc}): this deploy walks without a mark or a wait")
        yield waited
    finally:
        for handle in held:
            handle.close()


@dataclass
class _Yielding:
    """What a background walk does before each ``gh`` call: pause while a deploy walks, inside its allowance."""

    folder: Path
    allowance: float
    running: Callable[[Path], bool] = deploy_running
    spent: float = 0.0
    done: bool = False

    def __call__(self) -> None:
        if self.done:
            return
        started = time.monotonic()  # a probe that finds the mark taken waits too
        if not self._deploy_walks():
            return
        _say(f"a deploy walks: this background walk pauses, at most {self.allowance - self.spent:.0f} s more")
        deadline = started + self.allowance - self.spent
        try:
            while (left := deadline - time.monotonic()) > 0:
                pause(min(POLL_SECONDS, left))
                if not self._deploy_walks():
                    return
        finally:
            self.spent += time.monotonic() - started
        self.done = True
        _say(f"the deploy still walks after {self.spent:.0f} s of pauses: this background walk goes on beside it")

    def _deploy_walks(self) -> bool:
        try:
            return self.running(self.folder)
        except OSError as exc:
            self.done = True
            _say(f"{self.folder / DEPLOYS_LOCK} cannot be read ({type(exc).__name__}: {exc}): this background walk "
                 "cannot see deploys and goes on")
            return False


@contextmanager
def background_turn(config: EvidenceConfig, budget_seconds: float) -> Iterator[None]:
    """Give way to deploys before every ``gh`` call of the block, for a bounded part of ``budget_seconds``."""
    if config.walk_wait_share_percent == 0:
        yield
        return
    token = _BACKGROUND.set(True)
    try:
        with before_each_call(_Yielding(walks_folder(config), budget_seconds * config.walk_wait_share_percent / 100)):
            yield
    finally:
        _BACKGROUND.reset(token)


def in_turn(config: EvidenceConfig, background: bool, check: Callable[[], tuple[str, Path]]) -> tuple[str, Path]:
    """``check()``, in a background turn of its own when ``background``.

    A check asked again after a refill of GitHub's allowance is a new one with a budget of its own, so its pauses count
    anew, and the wait for the refill stands in no turn.
    """
    with background_turn(config, config.phase0_budget_seconds) if background else nullcontext():
        return check()
