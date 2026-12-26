"""Prove that a guard test goes RED when the bug it guards against is put back (``scripts/swap-proof.sh``).

    scripts/swap-proof.sh --file <path> [--file <path> ...] --test '<test arguments>' -- <mutation command ...>

A guard test that stays green without its fix guards nothing. Changing the source by hand, running the test and undoing
the change loses work: an undo from HEAD deletes an uncommitted fix, and an interrupt leaves the bug in the source.
So this command does the whole cycle outside the checkout it is called from:

1. every tracked file must equal HEAD and each ``--file`` must be tracked, or nothing starts: the proof is about a
   commit, and an uncommitted change would be left out of it;
2. HEAD is checked out in a throwaway worktree, where the test must be GREEN;
3. the mutation command runs at the root of that worktree and must change a ``--file``. An argument that names the real
   checkout is refused, and the real ``--file``s are compared with HEAD again afterwards;
4. the mutated tree becomes a commit in that worktree alone (no branch, no hook), because the default test command
   tests a commit on a CI runner. The test must now fail with the test runner's own "a test failed" status: a crash, a
   collection error or a kill proves nothing;
5. the worktree is removed, also after a failure, an interrupt (INT, TERM, HUP) and a kill of the test.

Paths, the mutation and the test arguments are relative to the repository root. ``swap_proof.test_command`` and
``swap_proof.red_exit`` in ``.hstack.yaml`` (``swap_proof_config.py``) set the test command, by default
``bash scripts/gated-pytest.sh --remote --``, and the status of a failed test, by default 1. That remote route is
started from the calling checkout, which equals HEAD: a mutation that breaks the route's own client must not read as a
red test.

Exit: 0 proven; 1 not proven; 2 refused before the first test run;
3 proven, but the worktree or the remote route's scratch tag was not removed;
75 the test command gave no result (retry later); 128+N stopped by signal N.
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from types import FrameType

sys.path.insert(0, str(Path(__file__).resolve().parent))

from swap_proof_config import (  # noqa: E402
    DEFAULT_TEST_COMMAND,
    NO_RESULT,
    REMOTE_GREEN,
    Settings,
    SwapProofConfigError,
    load,
    red_exit,
)

PROVEN, NOT_PROVEN, REFUSED, CLEANUP_FAILED = 0, 1, 2, 3
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
#: How long an interrupted command may take to end: the remote route deletes its scratch tag.
STOP_SECONDS = 60
#: No hook of the repository runs for the throwaway worktree.
NO_HOOKS = ("-c", "core.hooksPath=/dev/null")
#: Set inside a git hook, they would point every git call here at the real checkout.
GIT_LOCATION = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX")
IDENTITY = {"GIT_AUTHOR_NAME": "swap-proof", "GIT_AUTHOR_EMAIL": "swap-proof@example.invalid",
            "GIT_COMMITTER_NAME": "swap-proof", "GIT_COMMITTER_EMAIL": "swap-proof@example.invalid"}


class Stop(Exception):
    """The proof ends here with ``status``; the message says why."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def say(message: str) -> None:
    print(f"swap-proof: {message}", file=sys.stderr, flush=True)


def _on_signal(number: int, _frame: FrameType | None) -> None:
    """End the proof once: a second signal must not cut the removal of the worktree short."""
    _ignore_signals()
    raise Stop(128 + number, f"stopped by {signal.Signals(number).name}")


def _ignore_signals() -> None:
    for number in SIGNALS:
        signal.signal(number, signal.SIG_IGN)


def _environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in GIT_LOCATION}


def git(where: Path, *args: str) -> str:
    """The output of one git call in ``where``; a failure raises :class:`Stop` with git's own words."""
    try:
        done = subprocess.run(["git", "-C", str(where), *NO_HOOKS, *args], capture_output=True, text=True,
                              check=False, env=_environment() | IDENTITY)
    except OSError as exc:
        raise Stop(REFUSED, f"cannot run git: {exc}") from exc
    if done.returncode != 0:
        raise Stop(REFUSED, f"`git {' '.join(args)}` in {where} exited {done.returncode}: {done.stderr.strip()}")
    return done.stdout


def changed_files(root: Path, *paths: str) -> list[str]:
    """The tracked files (of ``paths``, or all) that differ from HEAD in the checkout at ``root``."""
    status = git(root, "--literal-pathspecs", "status", "--porcelain", "--untracked-files=no", "--", *paths)
    return [line[3:] for line in status.splitlines()]


def require_provable(root: Path, files: Sequence[str], mutation: Sequence[str]) -> None:
    """Refuse what the throwaway copy could not carry, and a mutation that names the real checkout."""
    for name in files:
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise Stop(REFUSED, f"--file must be relative to the repository root, without '..': {name}")
        if not (root / name).is_file():
            raise Stop(REFUSED, f"--file does not exist in {root}: {name}")
        if (root / name).resolve() != root / name:
            raise Stop(REFUSED, f"--file is reached through a link, which may leave the copy; name the target: {name}")
        if not git(root, "--literal-pathspecs", "ls-files", "--", name).strip():
            raise Stop(REFUSED, f"--file is not tracked, so HEAD does not hold it; commit it first: {name}")
    dirty = changed_files(root)
    if dirty:
        raise Stop(REFUSED, f"tracked files differ from HEAD ({', '.join(dirty[:5])}); the proof is about a commit: "
                            "commit them first")
    if any(str(root) in argument for argument in mutation):
        raise Stop(REFUSED, f"the mutation names the real checkout {root}; it runs at the root of a throwaway copy: "
                            "use paths relative to it")


def _stop_group(child: subprocess.Popen[bytes]) -> None:
    """Interrupt the command's own process group, wait for it to clean up, then kill what is left of it."""
    say(f"stopping the running command (at most {STOP_SECONDS} s)")
    for number in (signal.SIGINT, signal.SIGKILL):
        try:
            os.killpg(child.pid, number)
        except (ProcessLookupError, PermissionError):  # why: the group is gone (EPERM: macOS, all ended)
            pass
        try:
            child.wait(timeout=STOP_SECONDS)
        except subprocess.TimeoutExpired:  # why: said here; the next, harder signal is the answer
            say(f"process group {child.pid} did not end within {STOP_SECONDS} s of {number.name}")


def run_in(mirror: Path, command: Sequence[str]) -> int:
    """The status of ``command`` at the root of ``mirror``, 128+N when signal N ended it; its output goes to stderr."""
    child: subprocess.Popen[bytes] | None = None
    try:
        child = subprocess.Popen(list(command), cwd=mirror, env=_environment(), stdin=subprocess.DEVNULL,
                                 stdout=sys.stderr, start_new_session=True)
        status = child.wait()
    except OSError as exc:
        raise Stop(NOT_PROVEN, f"cannot run `{shlex.join(command)}`: {exc}") from exc
    except Stop:
        if child is not None:
            _stop_group(child)
        raise
    return status if status >= 0 else 128 - status


def _run_test(settings: Settings, mirror: Path, tests: Sequence[str]) -> int:
    status = run_in(mirror, [*settings.test_command, *tests])
    if status == NO_RESULT:
        raise Stop(NO_RESULT, f"the test command gave no result (exit {status}); nothing is proven, retry later")
    return status


def require_green(settings: Settings, mirror: Path, tests: Sequence[str]) -> bool:
    """The test passes on HEAD and leaves the copy as it was; whether the remote route also cleaned up after itself."""
    status = _run_test(settings, mirror, tests)
    if status == settings.red_exit:
        raise Stop(NOT_PROVEN, "the test is RED before any mutation; fix it first")
    if not settings.is_green(status):
        raise Stop(NOT_PROVEN, f"the test command broke before any mutation (exit {status}); no test verdict")
    say("GREEN on HEAD")
    if status == REMOTE_GREEN:  # said before the copy is judged: what is left on the remote needs a hand either way
        say(f"CLEANUP FAILED: the remote route left its scratch tag or slot behind (exit {status}); see its output")
    left = git(mirror, "status", "--porcelain", "--untracked-files=all").rstrip()
    if left:
        raise Stop(NOT_PROVEN, "the green run left changes in the throwaway copy, which could turn the second run red "
                               f"without the bug; clean them up in the test command:\n{left}")
    git(mirror, "clean", "-ffdXq")  # what git ignores (caches, builds) could do the same: the second run starts without it
    return status != REMOTE_GREEN


def _contents(mirror: Path, files: Sequence[str]) -> list[bytes | None]:
    return [(mirror / name).read_bytes() if (mirror / name).is_file() else None for name in files]


def mutate(root: Path, mirror: Path, files: Sequence[str], mutation: Sequence[str]) -> None:
    """Run the mutation in ``mirror`` and commit its result there; it must change a declared file."""
    before = _contents(mirror, files)
    status = run_in(mirror, mutation)
    written = changed_files(root, *files)
    if written:
        raise Stop(NOT_PROVEN, f"the mutation wrote to the REAL checkout: {', '.join(written)}. They equalled HEAD "
                               f"before it; read `git diff`, then `git restore -- {' '.join(written)}`")
    if status != 0:
        raise Stop(NOT_PROVEN, f"the mutation command exited {status}")
    if _contents(mirror, files) == before:
        raise Stop(NOT_PROVEN, f"the mutation changed none of {', '.join(files)} (a pattern that did not match?)")
    git(mirror, "add", "--all")
    tree = git(mirror, "write-tree").strip()
    commit = git(mirror, "commit-tree", tree, "-p", "HEAD", "-m", "swap-proof: throwaway mutation").strip()
    git(mirror, "update-ref", "--no-deref", "HEAD", commit)
    say(f"mutation applied in the throwaway copy: {git(mirror, 'diff', '--stat', 'HEAD~1', 'HEAD').strip()}")


def require_red(settings: Settings, mirror: Path, tests: Sequence[str]) -> None:
    """The test fails on the mutated commit, with the status of a failed test and no other."""
    status = _run_test(settings, mirror, tests)
    if settings.is_green(status):
        raise Stop(NOT_PROVEN, "the test PASSED with the bug put back: it does not cover this defect; strengthen it")
    if status != settings.red_exit:
        raise Stop(NOT_PROVEN, f"the test command exited {status}, not {settings.red_exit}: the runner broke or was "
                               "killed (a collection, import or compile error?), so the guard did not trip")


def remove_mirror(root: Path, mirror: Path) -> bool:
    """Whether the throwaway worktree is gone, both from git and from the disk; a failure is said with its remedy."""
    problems = []
    if mirror.exists():
        try:
            # Forced twice: a worktree whose creation was cut short is still locked by git itself.
            git(root, "worktree", "remove", "--force", "--force", str(mirror))
        except Stop as exc:
            problems.append(f"{exc}; its directory is deleted now, so git lists a worktree that is gone until "
                            f"`git worktree unlock {mirror}` (if it is locked) and `git worktree prune`")
    try:
        shutil.rmtree(mirror.parent)
    except OSError as exc:
        problems.append(f"cannot delete {mirror.parent}: {exc}")
    for problem in problems:
        say(f"CLEANUP FAILED: {problem}")
    return not problems


def _cycle(root: Path, mirror: Path, settings: Settings, args: argparse.Namespace, mutation: Sequence[str]) -> int:
    """Green, mutate, red in ``mirror``; the status, with its reason said."""
    try:
        remote_clean = require_green(settings, mirror, args.test)
        mutate(root, mirror, args.file, mutation)
        require_red(settings, mirror, args.test)
    except Stop as exc:
        say(f"NOT PROVEN: {exc}")
        # The tests may have run by now: a git call that failed here is no refusal.
        return NOT_PROVEN if exc.status == REFUSED else exc.status
    return PROVEN if remote_clean else CLEANUP_FAILED


def prove(root: Path, args: argparse.Namespace, mutation: Sequence[str]) -> int:
    """The whole proof; the throwaway worktree is removed whatever ends it."""
    settings = settings_of(root, args)
    require_provable(root, args.file, mutation)
    try:
        mirror = Path(tempfile.mkdtemp(prefix="swap-proof-")).resolve() / "wt"
    except OSError as exc:
        raise Stop(REFUSED, f"cannot create the folder of the throwaway copy: {exc}") from exc
    try:
        git(root, "worktree", "add", "--quiet", "--detach", str(mirror), "HEAD")
        say(f"HEAD is checked out in {mirror}")
        status = _cycle(root, mirror, settings, args, mutation)
    finally:
        _ignore_signals()
        removed = remove_mirror(root, mirror)
    if status not in (PROVEN, CLEANUP_FAILED):
        return status
    print("swap-proof: PROVEN: green on HEAD, red with the bug put back", flush=True)
    return status if removed else CLEANUP_FAILED


def settings_of(root: Path, args: argparse.Namespace) -> Settings:
    """The repository's settings, with the command line's own values over them."""
    try:
        declared = load(root)
        status = declared.red_exit if args.red_exit is None else red_exit(args.red_exit, "--red-exit")
    except SwapProofConfigError as exc:
        raise Stop(REFUSED, str(exc)) from exc
    command = declared.test_command if args.test_command is None else args.test_command
    route = DEFAULT_TEST_COMMAND[:3]
    if command[:3] == route:
        command = (route[0], str(root / route[1]), *command[2:])
    return Settings(command, status)


def words(text: str) -> tuple[str, ...]:
    """``text`` split as a shell splits it; an empty or unbalanced one is a usage error, before anything runs."""
    try:
        split = tuple(shlex.split(text))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"cannot split {text!r}: {exc}") from exc
    if not split:
        raise argparse.ArgumentTypeError("is empty")
    return split


def parse_args(argv: Sequence[str]) -> tuple[argparse.Namespace, list[str]]:
    """The options before the first ``--`` and the mutation command after it."""
    split = argv.index("--") if "--" in argv else len(argv)
    parser = argparse.ArgumentParser(prog="swap-proof.sh", description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     usage="swap-proof.sh --file PATH [--file PATH ...] --test 'ARGS' -- COMMAND ...")
    parser.add_argument("--file", action="append", required=True, help="a source file the mutation changes")
    parser.add_argument("--test", type=words, required=True, help="the arguments of the test command, as one string")
    parser.add_argument("--test-command", type=words, help="run this instead of swap_proof.test_command")
    parser.add_argument("--red-exit", type=int, help="its status when a test failed, instead of swap_proof.red_exit")
    args = parser.parse_args(argv[:split])
    mutation = list(argv[split + 1:])
    if not mutation:
        parser.error("a mutation command is required after --")
    return args, mutation


def main(argv: Sequence[str]) -> int:
    args, mutation = parse_args(argv)
    for number in SIGNALS:
        # Under nohup SIGHUP arrives ignored, and stays so: the proof must outlive its terminal.
        if number != signal.SIGHUP or signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, _on_signal)
    try:
        root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip()).resolve()
        return prove(root, args, mutation)
    except Stop as exc:
        say(f"REFUSED: {exc}" if exc.status == REFUSED else str(exc))
        return exc.status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
