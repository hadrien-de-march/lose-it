#!/usr/bin/env python3
"""The merge checks that refuse, run before a push too, so an author learns of a refusal before a review is spent.

    python3 scripts/merge_checks_before_push.py --base <ref> --head HEAD --repo-root .

``pr_push_static_preflight.py`` runs this as its check ``merge_checks``. ``guarded-gh-pr-merge.sh`` runs every hook of
``merge_gate.pre_merge_checks_dir`` right before a merge, and nothing here changes that: the base may move after the
push, and the merge judges again.

WHICH CHECKS. Those of :data:`CHECKS` whose hook the pushed commit holds, so a repository without the hook runs none of
them. Each one is the hook's own judgement, called on the pushed commit and the newest commit of the pull request's
base; no rule is written twice. ``image-manifest``, ``retro-findings-valid`` and ``alembic-union`` REFUSE the push.
``retro-finding-closes`` only WARNS: it also reads the pull request's text, which is repaired without a push.
A hook that cannot be judged before the push is named with the reason (:data:`ONLY_AT_THE_MERGE`).

WHEN. A check whose input the push leaves alone has nothing to judge; when that holds for all of them the cost is a few
local git reads. Otherwise the base's newest commit is fetched and the branch's open pull request is read.

A CHECK THAT CANNOT RUN IS A ``SKIP`` WITH ITS CAUSE, never a refusal and never a silent pass: no network, a missing
script, a crash, no answer in :data:`CHECK_SECONDS`. The preflight shows the ``WARN`` lines when it passes, and shows
the whole run as skipped when a check was skipped and none judged the push. What a check only tells, such as a gap that
the base already has, is a ``WARN`` line under its pass.

Exit: 0 nothing refuses; 1 a check refuses, the first line names it; 5 (:data:`NOT_JUDGED`) no check could judge.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from types import FrameType, ModuleType

HERE = Path(__file__).resolve().parent
CONFIG = ".hstack.yaml"
#: One check, one git read, one fetch of the base. The checks run beside each other, so with the reads of the pull
#: request (60 s each in pr_push_base_ref.py) the whole stays below the 600 s after which the preflight gives up.
CHECK_SECONDS, GIT_SECONDS, FETCH_SECONDS = 120, 30, 110
#: What a stopped check and all it started have to end by themselves, before they are killed.
GRACE_SECONDS = 5
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
#: The checks that run now. Each leads a process group of its own, which no signal sent to this process reaches.
RUNNING: set[int] = set()
#: The exit of ``--judge`` when the check refuses: none that Python or a killed process gives by itself.
REFUSES = 4
#: The exit when a check was skipped and no other one judged the push; ``pr_push_static_preflight.py`` shows a SKIP.
NOT_JUDGED = 5
_CI = "it reads the CI results of the pushed commit, which do not exist yet"
ONLY_AT_THE_MERGE = {"focus-shed-green": _CI, "never-waived-green": _CI,
                     "followup-dismissals": "it reads the review of the pushed commit, which does not exist yet"}


class Said(Enum):
    """What one hook's line says of the push."""

    REFUSED = auto()
    JUDGED = auto()  # it passes, or it only warns
    SKIPPED = auto()  # it could not run
    IDLE = auto()  # the push gives it nothing to judge, or only the merge runs it


class CannotJudge(Exception):
    """Something the checks need could not be read; the message names it and the cause."""


@dataclass(frozen=True)
class Push:
    """What a check judges: full commit ids, and the open pull request (0 and "" when there is none)."""

    root: Path
    tip: str  # the newest commit of the base
    head: str
    fork: str  # where the head left the base
    pr: int = 0
    slug: str = ""


def module(root: Path, name: str) -> ModuleType:
    """A script of the repository, or one beside this file."""
    for folder in (str(HERE), str(root / "scripts")):
        if folder not in sys.path:
            sys.path.insert(0, folder)
    try:
        return importlib.import_module(name)
    except Exception as exc:  # absent, from another version, or broken: each is a named skip, never a refusal
        raise CannotJudge(f"{name} cannot be loaded ({type(exc).__name__}: {exc}); run hstack sync") from exc


def git(root: Path, *args: str) -> str:
    argv = ["git", "-C", str(root), *args]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=GIT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CannotJudge(f"git {args[0]} did not run: {exc}") from exc
    if done.returncode != 0:
        raise CannotJudge(f"git {args[0]} exited {done.returncode}: {done.stderr.strip()[-300:]}")
    return done.stdout


def config_text(root: Path, head: str) -> str:
    listed = git(root, "ls-tree", "--name-only", head, "--", CONFIG)
    return git(root, "show", f"{head}:{CONFIG}") if listed else ""


def versions_dir(root: Path, head: str) -> str:
    """``alembic.versions_dir``, which the rendered hook of the group carries too."""
    config = module(root, "check_runner_targets").config_mapping(config_text(root, head), CONFIG)
    block = config.get("alembic")
    folder = block.get("versions_dir") if isinstance(block, dict) else None
    if not isinstance(folder, str) or not folder:
        raise CannotJudge(f"{CONFIG} names no alembic.versions_dir")
    return folder.rstrip("/")


def tell(name: str, notes: list[str]) -> None:
    """Print what a check says beside its pass; :func:`answer` keeps these lines."""
    for note in notes:
        print(f"WARN {name}: {note.strip()}")


def _image_manifest(push: Push) -> list[str]:
    check = module(push.root, "image_manifest_check")
    verdict = check.evaluate_union(push.root, push.tip, push.head)
    lines: list[str] = check.render(verdict, "this push").splitlines()
    if verdict.introduced:
        return lines
    tell("image-manifest", lines[1:])  # the first line says that it passes
    return []


def _alembic_union(push: Push) -> list[str]:
    verdicts = module(push.root, "alembic_union_verdict")
    verdict = verdicts.evaluate_union(module(push.root, "alembic_union_git").Git(push.root), base_sha=push.tip,
                                      versions_dir=versions_dir(push.root, push.head), head_sha=push.head,
                                      pr_number=None)
    lines: list[str] = verdicts.render_verdict(verdict, pr_label="this push").splitlines()
    if verdict.refuses:
        return lines
    tell("alembic-union", [f"the push repairs a defect of the base: {note}" for note in verdict.repaired])
    tell("alembic-union", [f"already on the base, it does not block the merge: {note}" for note in verdict.inherited])
    return []


def _findings_valid(push: Push) -> list[str]:
    gate, config = module(push.root, "retro.merge_gate"), module(push.root, "retro.config")
    problems: list[str] = gate.judge(gate.Git(push.root), config.load(), push.tip, push.head, push.fork)
    return problems


def _finding_closes(push: Push) -> list[str]:
    gate, config = module(push.root, "retro.closes_gate"), module(push.root, "retro.config")
    problems: list[str] = gate.problems_of(gate.Git(push.root), config.load(), gate.pr_text(push.slug, push.pr),
                                           push.head, push.fork, push.tip)
    return problems


def _no_images(root: Path, head: str, _paths: list[str]) -> str:
    return "" if "image_manifests" in config_text(root, head) else f"{CONFIG} declares no image"


def _no_migration(root: Path, head: str, paths: list[str]) -> str:
    folder = versions_dir(root, head)
    return "" if any(path.startswith(f"{folder}/") for path in paths) else f"the push changes nothing in {folder}"


def _no_finding(root: Path, _head: str, paths: list[str]) -> str:
    folder = module(root, "retro.config").load().ledger_dir
    return "" if any(path.startswith(f"{folder}/") for path in paths) else f"the push changes nothing in {folder}"


@dataclass(frozen=True)
class MergeCheck:
    judge: Callable[[Push], list[str]]
    #: Why the push gives it nothing to judge; empty when it has to run.
    idle: Callable[[Path, str, list[str]], str]
    #: It judges the pull request's text too: it needs an open one, and only warns.
    reads_text: bool = False


CHECKS = {
    "image-manifest": MergeCheck(_image_manifest, _no_images),
    "alembic-union": MergeCheck(_alembic_union, _no_migration),
    "retro-findings-valid": MergeCheck(_findings_valid, _no_finding),
    "retro-finding-closes": MergeCheck(_finding_closes, lambda *_: "", reads_text=True),
}


def hooks_of(root: Path, head: str) -> list[str]:
    """The names of the hooks the merge runs, as the pushed commit holds them."""
    knobs = module(root, "merge_gate_knobs")
    try:
        folder = knobs.checks_dir(knobs.merge_gate_block(config_text(root, head), CONFIG), CONFIG)
    except knobs.KnobError as exc:
        raise CannotJudge(str(exc)) from exc
    listed = git(root, "ls-tree", "--name-only", "-z", head, "--", f"{folder}/").split("\0")
    return [Path(path).stem for path in listed if path.endswith(".sh")]


def read_push(root: Path, head: str) -> Push:
    """The newest commit of the pull request's base, fetched into a ref of this run, and the open pull request."""
    bases, fetches = module(root, "pr_push_base_ref"), module(root, "git_fetch_locked")
    try:
        branch = bases.current_branch(root)
        rows, base = bases.open_pulls(root, branch), bases.base_branch(root, branch)
        ref = fetches.fetch_private_base(root, base, f"hstack-merge-checks-{os.getpid()}", timeout=FETCH_SECONDS)
    except subprocess.CalledProcessError as exc:
        raise CannotJudge(f"the base could not be fetched: {str(exc.stderr).strip()[-300:]}") from exc
    except (bases.BaseUnreadable, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise CannotJudge(f"the pull request's base could not be read: {exc}") from exc
    tip = git(root, "rev-parse", ref).strip()
    git(root, "update-ref", "-d", ref)
    fork = git(root, "merge-base", tip, head).strip()
    if not rows:
        return Push(root, tip, head, fork)
    try:
        return Push(root, tip, head, fork, int(rows[0]["number"]), str(rows[0]["base"]["repo"]["full_name"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise CannotJudge(f"the open pull request came back without its number or repository: {exc!r}") from exc


def alive(group: int, signum: int = 0) -> bool:
    """Send ``signum`` to a process group (0 only asks); False when nothing of it is left to signal."""
    try:
        os.killpg(group, signum)
    except (ProcessLookupError, PermissionError):  # why: it has ended; macOS says "not permitted" then
        return False
    return True


def stop_running() -> None:
    """End every running check with all it started: SIGTERM, one :data:`GRACE_SECONDS` for all, then SIGKILL."""
    left = [group for group in sorted(RUNNING) if alive(group, signal.SIGTERM)]
    deadline = time.monotonic() + GRACE_SECONDS
    while (left := [group for group in left if alive(group)]) and time.monotonic() < deadline:
        time.sleep(0.05)
    for group in left:
        alive(group, signal.SIGKILL)


@contextlib.contextmanager
def checks_end_with_this_process() -> Iterator[None]:
    """While the checks run, a signal that ends this process ends them first. An ignored one (nohup) stays ignored."""
    def stop(signum: int, _frame: FrameType | None) -> None:
        stop_running()
        raise SystemExit(128 + signum)

    before = {signum: signal.getsignal(signum) for signum in STOP_SIGNALS}
    for signum, handler in before.items():
        if handler != signal.SIG_IGN:
            signal.signal(signum, stop)
    try:
        yield
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)


def bounded(argv: list[str], root: Path) -> tuple[int, str, str]:
    """Exit code, stdout and stderr of ``argv``; past :data:`CHECK_SECONDS` it is stopped with all it started."""
    with subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, errors="replace", start_new_session=True) as proc:
        RUNNING.add(proc.pid)
        try:
            out, err = proc.communicate(timeout=CHECK_SECONDS)
        except subprocess.TimeoutExpired:
            alive(proc.pid, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):  # it ends once nothing of the group holds the pipes
                proc.communicate(timeout=GRACE_SECONDS)
            alive(proc.pid, signal.SIGKILL)
            raise CannotJudge(f"no answer in {CHECK_SECONDS} s") from None
        finally:
            RUNNING.discard(proc.pid)
    return proc.returncode, out, err


def skipped(name: str, why: object) -> str:
    cause = " ".join(str(why).split())  # one line: the preflight shows only those that start with WARN
    return f"WARN SKIP {name}: {cause}; not judged before the push, the merge judges it"


def answer(name: str, push: Push) -> tuple[Said, str]:
    """What the check says of the push, and what to print. The judgement runs in a process of its own."""
    reads_text = CHECKS[name].reads_text
    if reads_text and not push.pr:
        return Said.IDLE, f"{name}: nothing to judge: the branch has no open pull request"
    argv = [sys.executable, str(Path(__file__).resolve()), "--judge", name, "--repo-root", str(push.root), "--base",
            push.tip, "--head", push.head, "--fork", push.fork, "--pr", str(push.pr), "--slug", push.slug]
    try:
        code, out, err = bounded(argv, push.root)
    except (CannotJudge, OSError) as exc:
        return Said.SKIPPED, skipped(name, exc)
    if code == 0:
        told = [line for line in out.splitlines() if line.startswith("WARN ")]
        return Said.JUDGED, "\n".join([f"{name}: passes", *told])
    if code != REFUSES:
        cause = (err.strip() or out.strip() or "it printed nothing").splitlines()[-1]
        return Said.SKIPPED, skipped(name, f"it broke (exit {code}): {cause}")
    if reads_text:
        said = [f"{name}: the merge would refuse the pull request as it stands:", *out.splitlines()]
        return Said.JUDGED, "\n".join(f"WARN {line}" for line in said)
    return Said.REFUSED, f"REFUSED {name}: the merge would refuse this push:\n{out.rstrip()}"


def sort_out(root: Path, head: str, changed: list[str]) -> tuple[list[str], list[tuple[Said, str]]]:
    """(the checks that have to run, one line for each other hook of the merge)."""
    due: list[str] = []
    said: list[tuple[Said, str]] = []
    for name in hooks_of(root, head):
        if name not in CHECKS:
            why = ONLY_AT_THE_MERGE.get(name, "it is this repository's own; pr_push.preflight_checks can run it here")
            said.append((Said.IDLE, f"{name}: runs at the merge only: {why}"))
            continue
        try:
            idle = CHECKS[name].idle(root, head, changed)
        except Exception as exc:  # the repository's own config or script: whatever breaks is named, the push goes on
            said.append((Said.SKIPPED, skipped(name, f"{type(exc).__name__}: {exc}")))
            continue
        if idle:
            said.append((Said.IDLE, f"{name}: nothing to judge: {idle}"))
        else:
            due.append(name)
    return due, said


def exit_code(kinds: set[Said]) -> int:
    if Said.REFUSED in kinds:
        return 1
    return NOT_JUDGED if Said.SKIPPED in kinds and Said.JUDGED not in kinds else 0


def run(root: Path, base: str, head_ref: str) -> int:
    said: list[tuple[Said, str]] = []
    due = ["every merge check"]
    try:
        head = git(root, "rev-parse", "--verify", f"{head_ref}^{{commit}}").strip()
        changed = git(root, "diff", "--name-only", "--no-renames", "-z", f"{base}...{head}").split("\0")
        due, said = sort_out(root, head, changed)
        if due:
            push = read_push(root, head)
            with checks_end_with_this_process(), ThreadPoolExecutor(max_workers=len(due)) as pool:
                said += pool.map(lambda name: answer(name, push), due)
    except CannotJudge as exc:
        said += [(Said.SKIPPED, skipped(name, exc)) for name in due]
    said.sort(key=lambda one: one[0] is not Said.REFUSED)  # refusals first: the preflight shows twelve lines
    print("\n".join(text for _, text in said))
    return exit_code({kind for kind, _ in said})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--base", required=True, help="where the head left its base")
    parser.add_argument("--head", required=True)
    for name in ("--judge", "--fork", "--pr", "--slug"):  # one check in a process of its own, called from answer()
        parser.add_argument(name, default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = args.repo_root.resolve()
    if not args.judge:
        return run(root, args.base, args.head)
    problems = CHECKS[args.judge].judge(Push(root, args.base, args.head, args.fork, int(args.pr), args.slug))
    print("\n".join(problems))
    return REFUSES if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
