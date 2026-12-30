"""The reads behind ``scripts/wait_pr_gate.py``: every one fails loud, naming its command and its stderr.

Each read goes through the gate's own code, never a copy of it: the verdict state comes from
``own_pr_review_state.py`` (its ``ALL_STATES`` is imported), and the check rows are read with
``tests_green_predicate`` (twin supersession, review exemption), the rules the merge gate applies.
"""

from __future__ import annotations

import importlib
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

# ``absolute``, never ``resolve``: a symlinked copy must read its OWN directory, which holds the siblings.
SCRIPT_DIR = Path(__file__).absolute().parent
REPO_ROOT = SCRIPT_DIR.parent
CLASSIFIER = SCRIPT_DIR / "own_pr_review_state.py"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REMOTE_RE = re.compile(r"github\.com[:/](?P<owner>[^/\s]+)/(?P<name>[^/\s]+?)(?:\.git)?/?$")

Runner = Callable[[Sequence[str], Path], "subprocess.CompletedProcess[str]"]
#: A runner that also takes the seconds the command may run, and raises ``subprocess.TimeoutExpired`` past them.
TimedRunner = Callable[[Sequence[str], Path, float], "subprocess.CompletedProcess[str]"]


class PollError(Exception):
    """One read failed: a command exited non-zero, could not start or answered something unparsable."""


class DeadlineExceededError(Exception):
    """The wait's deadline passed before, or during, a read: its answer is not used."""


class PrNotOpenError(Exception):
    """GitHub answered that the PR is closed or merged: there is no gate to wait for, and no retry changes that."""


class UnknownStateError(Exception):
    """The classifier answered a state outside its own ``ALL_STATES``."""


class HeadMovedError(Exception):
    """The PR head is no longer the head being waited on."""

    def __init__(self, old: str, new: str) -> None:
        super().__init__(f"HEAD MOVED {old} -> {new}")
        self.old = old
        self.new = new


@dataclass(frozen=True)
class Context:
    """Everything one poll needs."""

    pr: int
    repo: str
    head: str
    runner: Runner
    states: tuple[str, ...]


@dataclass(frozen=True)
class PrReading:
    """One ``gh pr view`` answer for an OPEN PR: the head and the raw check rollup."""

    head: str
    rollup: list[object]


def default_runner(cmd: Sequence[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[str]:
    """Run *cmd* from *cwd* for at most *timeout* s, capturing both streams; the caller reads the return code."""
    return subprocess.run(list(cmd), cwd=cwd, capture_output=True, text=True, check=False, timeout=timeout)


def _failure(proc: subprocess.CompletedProcess[str]) -> str:
    """``exited <code>: <stderr>`` of a command that failed."""
    return f"exited {proc.returncode}: {(proc.stderr or '').strip() or '<empty stderr>'}"


def bounded(runner: TimedRunner, deadline: float, clock: Callable[[], float]) -> Runner:
    """*runner* held to *deadline*: each command gets the time left, and an answer that comes late is refused.

    A late command that failed is refused too, and the refusal keeps its exit status and stderr."""

    def run(cmd: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        remaining = deadline - clock()
        if remaining <= 0:
            raise DeadlineExceededError(f"the deadline passed before `{shlex.join(cmd)}`")
        try:
            proc = runner(cmd, cwd, remaining)
        except subprocess.TimeoutExpired as exc:
            raise DeadlineExceededError(f"the deadline passed during `{shlex.join(cmd)}`, which was stopped") from exc
        if clock() >= deadline:
            cause = f", which {_failure(proc)}" if proc.returncode != 0 else ""
            raise DeadlineExceededError(f"the deadline passed during `{shlex.join(cmd)}`{cause}")
        return proc

    return run


def _import_sibling(name: str) -> ModuleType:
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    return importlib.import_module(name)


def predicate() -> ModuleType:
    """The merge gate's ``tests_green_predicate`` module."""
    return _import_sibling("tests_green_predicate")


def classifier_names() -> tuple[tuple[str, ...], str]:
    """The classifier's own ``ALL_STATES`` and its dirty-head state, imported, never copied."""
    module = _import_sibling("_own_pr_review_state_classify")
    return tuple(module.ALL_STATES), str(module.DIRTY_STATE)


def run_checked(runner: Runner, cmd: Sequence[str]) -> str:
    """stdout of *cmd* run from the repo root; a non-zero exit raises naming the command and its stderr."""
    try:
        proc = runner(cmd, REPO_ROOT)
    except OSError as exc:
        raise PollError(f"command `{shlex.join(cmd)}` could not start: {exc}") from exc
    if proc.returncode != 0:
        raise PollError(f"command `{shlex.join(cmd)}` {_failure(proc)}")
    return proc.stdout or ""


def resolve_repo(runner: Runner) -> str:
    """OWNER/NAME of the origin remote of THIS script's repository (never the cwd's)."""
    url = run_checked(runner, ["git", "-C", str(REPO_ROOT), "remote", "get-url", "origin"]).strip()
    match = REMOTE_RE.search(url)
    if match is None:
        raise PollError(f"origin remote of {REPO_ROOT} is not a github.com OWNER/NAME URL (its address is not shown: "
                        "it may hold a login); pass --repo")
    return f"{match['owner']}/{match['name']}"


def _loads(cmd: Sequence[str], out: str) -> dict[str, object]:
    try:
        payload = json.loads(out)
    except json.JSONDecodeError as exc:
        raise PollError(f"`{shlex.join(cmd)}` answered unparsable output ({exc}): {out[:400]!r}") from exc
    if not isinstance(payload, dict):
        raise PollError(f"`{shlex.join(cmd)}` answered {type(payload).__name__}, expected a JSON object")
    return payload


def _open_head(ctx: Context, cmd: Sequence[str], payload: dict[str, object]) -> str:
    """The head SHA of *cmd*'s answer; a PR that is not OPEN raises before its head is looked at, moved or not."""
    state, head = payload.get("state"), payload.get("headRefOid")
    if not isinstance(state, str) or not state:
        raise PollError(f"`{shlex.join(cmd)}` answered state {state!r}, not a PR state")
    if state != "OPEN":
        raise PrNotOpenError(f"PR #{ctx.pr} is {state}, not OPEN: there is no gate to wait for")
    if not isinstance(head, str) or not SHA_RE.match(head):
        raise PollError(f"`{shlex.join(cmd)}` answered head {head!r}, not a 40-hex head SHA")
    return head


def read_pr(ctx: Context) -> PrReading:
    """The open PR's head and check rollup in ONE ``gh pr view`` call."""
    cmd = ["gh", "pr", "view", str(ctx.pr), "-R", ctx.repo, "--json", "headRefOid,state,statusCheckRollup"]
    payload = _loads(cmd, run_checked(ctx.runner, cmd))
    head, rollup = _open_head(ctx, cmd, payload), payload.get("statusCheckRollup")
    if not isinstance(rollup, list):
        raise PollError(f"`{shlex.join(cmd)}` answered a rollup of {type(rollup).__name__}, not a list")
    return PrReading(head, rollup)


def read_head(ctx: Context) -> str:
    """The open PR's current head SHA, by a call that reads no check rollup."""
    cmd = ["gh", "pr", "view", str(ctx.pr), "-R", ctx.repo, "--json", "headRefOid,state"]
    return _open_head(ctx, cmd, _loads(cmd, run_checked(ctx.runner, cmd)))


def read_review_state(ctx: Context) -> str:
    """The classifier's review state for the PR; an unknown tests-green reading is a poll error."""
    cmd = [sys.executable, str(CLASSIFIER), str(ctx.pr), "--repo", ctx.repo, "--json"]
    payload = _loads(cmd, run_checked(ctx.runner, cmd))
    state = payload.get("state")
    if state not in ctx.states:
        raise UnknownStateError(f"classifier state {state!r} is not in ALL_STATES {list(ctx.states)}")
    if payload.get("ci_tests_green") == "unknown":
        cause = payload.get("ci_probe_error", "<the classifier recorded no cause>")
        raise PollError(f"`{shlex.join(cmd)}` could not evaluate tests-green for {ctx.head}: {cause}")
    return str(state)
