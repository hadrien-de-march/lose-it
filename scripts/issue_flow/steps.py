"""The guarded steps of a run that writes: one run at a time, and never a write in the shared checkout.

Every command goes through one runner, so a test can hold them all. A step that fails names itself, its exit code and
the masked end of what it printed.
"""

from __future__ import annotations

import fcntl
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from .masking import clip

STATE_DIR_ENV: Final = "HSTACK_ISSUE_FLOW_STATE_DIR"
CLAIM_AGENT: Final = "issue-flow"
#: One step's ceiling. The push is the slow one: it waits for a push slot and runs the repository's own checks.
STEP_TIMEOUT_SECONDS: Final = 1800
_CLAIMED: Final = re.compile(r'^export WORKTREE_PATH="([^"]+)"$', re.MULTILINE)

Run = Callable[[list[str], Path, Mapping[str, str]], subprocess.CompletedProcess[str]]


class StepError(RuntimeError):
    """A step failed or found a reason not to go on; nothing after it ran."""


class StaleEvidenceError(StepError):
    """The live read no longer supports the plan: nothing was written, and the next run plans again."""


def run_command(argv: list[str], cwd: Path, env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    """Run one step; a command that cannot start or overruns reads as a failed exit that says so."""
    try:
        return subprocess.run(argv, cwd=cwd, env=dict(env), capture_output=True, text=True, check=False,
                              timeout=STEP_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        why = f"timed out after {exc.timeout:g} s" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        return subprocess.CompletedProcess(argv, 127, "", f"did not run to its end: {why}")


@dataclass(frozen=True)
class Shell:
    """Where the steps run: the checkout the job was started from, its variable prefix and its environment."""

    shared: Path
    prefix: str = "HSTACK"
    run: Run = run_command
    env: Mapping[str, str] = field(default_factory=lambda: dict(os.environ))

    def ok(self, step: str, argv: list[str], cwd: Path, extra: Mapping[str, str] | None = None) -> str:
        """The command's stdout; a failure raises naming ``step``."""
        env = {**self.env, **(extra or {})}
        done = self.run(argv, cwd, env)
        if done.returncode != 0:
            raise StepError(f"{step}: `{' '.join(argv[:4])} ...` exited {done.returncode} in {cwd}: "
                            f"{clip(done.stderr or done.stdout, 600, env)}")
        return done.stdout


def state_dir(repo: str) -> Path:
    """This host's folder for ``repo``: the lock and the last plan."""
    root = os.environ.get(STATE_DIR_ENV, "").strip()
    return (Path(root) if root else Path.home() / ".hstack" / "issue-flow") / repo.replace("/", "--")


@contextmanager
def single_instance(lock: Path) -> Iterator[bool]:
    """``True`` while this process holds the kernel lock; ``False`` when another run holds it. The kernel frees it with
    its holder, so a killed run never leaves it behind."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def assert_isolated(shell: Shell, worktree: Path) -> None:
    """Refuse a claim that is, holds or sits in the shared checkout, or that is not a linked worktree."""
    claimed, shared = worktree.resolve(), shell.shared.resolve()
    if claimed == shared or shared in claimed.parents or claimed in shared.parents:
        raise StepError(f"claim: {claimed} is or nests with the shared checkout {shared}; refusing to write there")
    if not claimed.is_dir():
        raise StepError(f"claim: {claimed} is not a directory")
    own = shell.ok("claim", ["git", "-C", str(claimed), "rev-parse", "--absolute-git-dir"], claimed).strip()
    common = shell.ok("claim", ["git", "-C", str(claimed), "rev-parse", "--git-common-dir"], claimed).strip()
    if Path(own).resolve() == (claimed / common).resolve():
        raise StepError(f"claim: {claimed} is a main checkout, not a linked worktree; refusing to write there")


@contextmanager
def claimed_worktree(shell: Shell) -> Iterator[Path]:
    """A worktree claimed for this run alone and released on every exit; a refused release fails the run. A claim that
    fails :func:`assert_isolated` is left as it is: releasing it could move the shared checkout away."""
    token = str(uuid.uuid4())
    env = {f"{shell.prefix}_CLAIM_TOKEN": token, "HSTACK_CLAIM_TOKEN": token}
    script = str(shell.shared / "scripts" / "worktree-claim.sh")
    found = _CLAIMED.findall(shell.ok("claim", ["bash", script, "claim", CLAIM_AGENT, "--full"], shell.shared, env))
    if len(found) != 1:
        raise StepError(f"claim: expected one `export WORKTREE_PATH=...` line from {script}, read {len(found)}")
    worktree = Path(found[0])
    assert_isolated(shell, worktree)
    release = ["bash", script, "release", str(worktree), "--quarantine-on-refusal"]
    try:
        yield worktree
    except BaseException:
        try:
            shell.ok("release", release, shell.shared, env)
        except StepError as exc:  # said beside the first failure, which stays the run's own
            print(f"issue_flow: {worktree} is still claimed: {exc}", file=sys.stderr)
        raise
    try:
        shell.ok("release", release, shell.shared, env)
    except StepError as exc:
        raise StepError(f"{worktree} is still claimed, and the ledger pull request is open: {exc}") from exc
