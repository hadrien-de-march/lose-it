#!/usr/bin/env python3
"""The static rules a push is judged by FIRST, on the pushing host and without pytest (loseit-reference-2026-12/n7).

WHY. A test that scans every test file is run by nobody for a change that does not name it, so a push that breaks one
turned main red hours later. Ported from the reference consumer's ``prepush_static.py``: its static files run before
every other pre-push test, alone, and a red that is not inherited refuses the push at once. Two things differ. The list
is declared (``pr_push.prepush_static_rules`` in ``.hstack.yaml``, none by default), and a rule is a COMMAND that reads
the changed files as text here, where the donor runs its static tests on a CI runner: scoped to the changed files a
scan is under a second of processor time, less than the wait for a runner.

WHAT IS SCANNED. The pushed COMMIT, never the working tree: for each rule, the files matching its ``files`` that differ
between the merge base with ``origin/main`` and the commit, laid out in a temporary directory with its ``reads``. The
list itself is read from the checked-out commit too: an edit nobody committed neither hides a rule nor runs. The command
runs there with those paths appended (a deleted file's path too, so a leftover waiver can be named). It exits 0
when clean, or prints one finding per line, ``<file>: <what>; fix: <how>``, and exits 1. Anything else it does (another
status, no finding, a command that cannot start) is one finding naming the status. What the command writes on stderr is
shown in every case, a timeout too: a scanner that says it could not read everything never reads as a plain pass.

WHOSE CODE RUNS. The command and its ``reads`` come from the pushed commit, so only the CHECKED-OUT commit is judged:
its scripts already run on this host at every push. A push of another commit (``git push origin topic``) runs none of
its code: it goes on with a WARN. The commits come from the git hook's stdin, or from the `git push` arguments
``pr-push.sh`` hands over after ``--``; where those name none (a bare ``git push``), HEAD is judged.

A FINDING REFUSES THE PUSH (exit 4) unless one of these holds, each a WARN line:
* it is INHERITED: the same command, in the tree of the merge base with the PR's own base, prints it too (line numbers
  aside). Only a red reads the PR's base, so a clean push makes no network call. A command that fails there compares
  nothing: the findings here still refuse, and the failure is told beside them;
* the rule is skipped by an approved waiver, ``<PREFIX>_PREPUSH_GUARDS=skip:<reason>`` (``prepush_route.py``);
* there is NO ANSWER within ``pr_push.prepush_static_timeout_seconds``, here or at the merge base (one limit for each
  of the two passes; the second one covers the network read of the PR's base and the waiver): a slow host never
  blocks a push, and the full test still judges the tree on a runner.

Exit status: 0 the push may go on; 4 refused; 2 a usage, configuration or git error, named.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

sys.path.insert(0, str(Path(__file__).resolve().parent))

if TYPE_CHECKING:
    from pr_push_config import StaticRule

PREFIX: Final = "prepush-static:"
#: The exits of the guard set (``prepush_route``). The module's siblings are imported only once a rule is declared: the
#: git hook runs this file in every repository, some of which hold other files under those names.
EXIT_RED: Final = 4
EXIT_USAGE: Final = 2
#: The key's name anywhere but on a comment line, so a quoted key or a flow mapping reaches the real parser too.
#: ``pr-push.sh`` and the git hook use the same pattern when this file is missing.
_DECLARED = re.compile(r"^[ \t]*(?:[^#\s].*)?prepush_static_rules", re.MULTILINE)
_LINE_NUMBER = re.compile(r":\d+")
_ZERO_SHA = re.compile(r"0+")
_CONFIG_SECONDS: Final = 60  # for the git call that reads the committed config, before the declared limit is known


class GitError(RuntimeError):
    """A git command failed; the message names it, its status and its stderr."""


def say(line: str) -> None:
    print(f"{PREFIX} {line}\n", end="", file=sys.stderr, flush=True)  # one write: the scans run side by side


class Deadline:
    """The time limit of one pass; ``left`` raises ``TimeoutExpired`` once it is spent."""

    def __init__(self, seconds: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.seconds, self._clock, self._end = seconds, clock, clock() + seconds

    def left(self) -> float:
        remaining = self._end - self._clock()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("the static rules", self.seconds)
        return remaining


@dataclass(frozen=True)
class Repo:
    """The pushed checkout's git, each call bounded by the pass's deadline."""

    root: Path

    def git(self, argv: list[str], deadline: Deadline, *, index: Path | None = None, stdin: str = "") -> str:
        env = dict(os.environ) if index is None else {**os.environ, "GIT_INDEX_FILE": str(index)}
        proc = subprocess.run(["git", *argv], cwd=str(self.root), capture_output=True, text=True, check=False,
                              input=stdin, env=env, timeout=deadline.left())
        if proc.returncode != 0:
            raise GitError(f"`git {' '.join(argv[:3])}` exited {proc.returncode} in {self.root}: {proc.stderr.strip()}")
        return proc.stdout

    def changed(self, rule: StaticRule, origin: str, commit: str, deadline: Deadline) -> tuple[str, ...]:
        """The paths matching the rule's ``files`` that differ from ``origin`` to ``commit``, deleted ones too."""
        out = self.git(["diff", "--name-only", "-z", "--no-renames", origin, commit, "--", *rule.files], deadline)
        return tuple(path for path in out.split("\0") if path)

    def lay_out(self, commit: str, pathspecs: list[str], where: Path, deadline: Deadline) -> Path:
        """The files of ``commit`` matching ``pathspecs``, written under ``where`` through a private index."""
        tree, index = where / "tree", where / "index"
        tree.mkdir(parents=True)
        self.git(["read-tree", commit], deadline, index=index)
        listed = self.git(["ls-files", "-z", "--", *pathspecs], deadline, index=index)
        self.git(["checkout-index", "-z", "--stdin", "--ignore-skip-worktree-bits", f"--prefix={tree}/"], deadline,
                 index=index, stdin=listed)
        return tree


@dataclass(frozen=True)
class Scan:
    """One rule and the changed files it judges."""

    rule: StaticRule
    files: tuple[str, ...]
    root: Path

    def pathspecs(self) -> list[str]:
        return [*self.rule.reads, *(f":(literal){path}" for path in self.files)]

    def _tell(self, tree: Path, said: str, how: str) -> None:
        if said.strip():
            text = textwrap.indent(said.rstrip(), "    ")
            say(f"NOTE {self.rule.name} wrote on stderr in the {tree.parent.name} tree ({how}):\n{text}")

    def findings(self, tree: Path, deadline: Deadline) -> Counter[str]:
        """What the rule's command prints in ``tree``; a command that gives no verdict is itself one finding."""
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")} | {
            "PREPUSH_STATIC_REPO": str(self.root.resolve()), "PREPUSH_STATIC_TREE": tree.parent.name}
        try:
            proc = subprocess.run([*self.rule.command, *self.files], cwd=str(tree), capture_output=True, text=True,
                                  check=False, env=env, timeout=deadline.left())
        except subprocess.TimeoutExpired as exc:  # what it wrote until then comes as bytes, also with text=True
            self._tell(tree, (exc.stderr or b"").decode(errors="replace"), "stopped at the time limit")
            raise
        except OSError as exc:
            return Counter([f"{failure_prefix(self.rule.name)}could not start ({type(exc).__name__}: {exc})"])
        self._tell(tree, proc.stderr, f"exit {proc.returncode}")
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        if proc.returncode == 0:
            return Counter()
        if proc.returncode == 1 and lines:
            return Counter(lines)
        error = (proc.stderr.strip().splitlines() or ["nothing on stderr"])[-1]
        return Counter([f"{failure_prefix(self.rule.name)}gave no verdict (exit {proc.returncode}): {error}"])


def failure_prefix(name: str) -> str:
    """How the one finding of a command that judged nothing begins."""
    return f"the command of {name} "


def own_findings(head: Counter[str], base: Counter[str]) -> list[str]:
    """The findings of the push that the merge base does not have; a line number that only moved is the same finding."""
    left = Counter(_LINE_NUMBER.sub(":#", line) for line in base.elements())
    own: list[str] = []
    for line in head.elements():
        key = _LINE_NUMBER.sub(":#", line)
        if left[key] > 0:
            left[key] -= 1
        else:
            own.append(line)
    return own


def scan_all(scans: list[Scan], tree: Path, deadline: Deadline) -> dict[str, Counter[str] | None]:
    """Each rule's findings, the rules side by side; None is no answer within the time limit."""
    def one(scan: Scan) -> Counter[str] | None:
        try:
            return scan.findings(tree, deadline)
        except subprocess.TimeoutExpired:
            return None

    with ThreadPoolExecutor(max_workers=max(1, len(scans))) as pool:
        return {scan.rule.name: found for scan, found in zip(scans, pool.map(one, scans), strict=True)}


@dataclass(frozen=True)
class Policy:
    """What ``.hstack.yaml`` declares, and how the PR's base is read (tests pass their own)."""

    rules: tuple[StaticRule, ...]
    seconds: int
    rulings_path: str
    skip_value: str
    base: Callable[[Path, Deadline], str]


_READ_BASE: Final = "import pathlib, sys, pr_push_base_ref as b; print(b.resolve_base(pathlib.Path(sys.argv[1])))"


def pr_base(root: Path, deadline: Deadline) -> str:
    """The PR's base, fetched; ``origin/main`` with a WARNING when it cannot be read.

    In a process of its own: the lookup is several network calls, and only a process can be ended at the limit.
    """
    proc = subprocess.run([sys.executable, "-c", _READ_BASE, str(root.resolve())], stdout=subprocess.PIPE, text=True,
                          cwd=str(Path(__file__).resolve().parent), check=False, timeout=deadline.left())
    if proc.returncode != 0 or not proc.stdout.strip():
        raise GitError(f"the lookup of the PR's base exited {proc.returncode} without naming it (its error is above)")
    return proc.stdout.strip()


def no_answer(names: list[str], seconds: int, what: str) -> None:
    for name in names:
        say(f"WARN {name}: NO ANSWER in {seconds} s ({what}; busy host?): the push goes on unjudged by this rule, and "
            "the full test judges it on a runner")


def waived(policy: Policy, root: Path, base: str, names: list[str], deadline: Deadline) -> list[str]:
    """The red rules an approved waiver skips, each named; a reason that is no approved waiver skips none."""
    from prepush_route import Ruling, skip_reason, skip_ruling

    reason = skip_reason(policy.skip_value)
    if reason is None:
        return []
    ruling = skip_ruling(root, reason, base, policy.rulings_path, deadline.left())
    if not isinstance(ruling, Ruling):
        say(f"WARNING skip {reason!r} not honoured: {ruling}")
        return []
    skipped = [name for name in names if not ruling.guards or name in ruling.guards]
    for name in skipped:
        say(f"SKIP {name}: ruling {ruling.ruling} ({ruling.url}), approved by {ruling.approved_by}: {reason}")
    return skipped


def show(findings: Counter[str]) -> None:
    print("\n".join(f"    {line}" for line in findings.elements()), file=sys.stderr, flush=True)


def verdict(name: str, head: Counter[str], base: Counter[str], commit: str, origin: str) -> int:
    """Say what one red rule found, the inherited findings and the push's own apart; 4 when it has one of its own."""
    own = Counter(own_findings(head, base))
    inherited = head - own
    if inherited:
        say(f"WARN {name}: {inherited.total()} finding(s) INHERITED from the merge base {origin[:7]}")
        show(inherited)
    failed = Counter(line for line in base if line.startswith(failure_prefix(name)) and line not in head)
    if own and failed:
        say(f"WARN {name}: NOT COMPARED with the merge base {origin[:7]}, so a finding may be older than this push:")
        show(failed)
    if own:
        where = "here" if failed else f"not on the merge base {origin[:7]}"
        say(f"FAIL {name}: {own.total()} finding(s) of this push at {commit[:7]}, {where}")
        show(own)
    return EXIT_RED if own else 0


def refuse_own(repo: Repo, commit: str, red: dict[str, Counter[str]], scans: list[Scan], policy: Policy,
               scratch: Path) -> int:
    """Judge the red rules against the merge base with the PR's own base: 4 when one finding is the push's own."""
    origin, before, deadline = "", dict[str, Counter[str] | None](), Deadline(policy.seconds)
    todo, reading = [scan for scan in scans if scan.rule.name in red], "the PR's base"
    try:
        base = policy.base(repo.root, deadline)
        reading = f"the approved-waiver registry {base}:{policy.rulings_path}"
        skipped = waived(policy, repo.root, base, list(red), deadline)
        todo = [scan for scan in todo if scan.rule.name not in skipped]
        if not todo:
            return 0  # every red rule is waived
        reading = "the merge base"
        origin = repo.git(["merge-base", base, commit], deadline).strip()
        before = scan_all(todo, repo.lay_out(origin, specs_of(todo), scratch / "base", deadline), deadline)
    except subprocess.TimeoutExpired:
        pass  # no rule has an answer at the merge base: each one is named below
    codes = [0]
    for name in (scan.rule.name for scan in todo):
        if (there := before.get(name)) is None:
            missing = "the scan of the merge base did not finish" if name in before else f"{reading} was not read"
            no_answer([name], policy.seconds, f"{red[name].total()} finding(s) here, but {missing}")
            show(red[name])
        else:
            codes.append(verdict(name, red[name], there, commit, origin))
    return max(codes)


def specs_of(scans: list[Scan]) -> list[str]:
    return [spec for scan in scans for spec in scan.pathspecs()]


def judge_commit(repo: Repo, revision: str, policy: Policy, default_base: str) -> int:
    """The declared rules over the files ``revision`` changes; the exit status of the module docstring."""
    started, deadline = time.monotonic(), Deadline(policy.seconds)
    with tempfile.TemporaryDirectory(prefix="prepush-static-") as name:
        scratch = Path(name)
        try:
            commit = repo.git(["rev-parse", "--verify", f"{revision}^{{commit}}"], deadline).strip()
            if commit != repo.git(["rev-parse", "--verify", "HEAD^{commit}"], deadline).strip():
                say(f"WARN NOT JUDGED: {commit[:7]} is not the checked-out commit, so none of its code runs on this "
                    "host; the full test judges it on a runner")
                return 0
            origin = repo.git(["merge-base", default_base, commit], deadline).strip()
            changed = [Scan(rule, repo.changed(rule, origin, commit, deadline), repo.root) for rule in policy.rules]
            scans = [scan for scan in changed if scan.files]
            if not scans:
                say(f"nothing to scan: {commit[:7]} changes no file of {', '.join(r.name for r in policy.rules)}")
                return 0
            tree = repo.lay_out(commit, specs_of(scans), scratch / "head", deadline)
        except subprocess.TimeoutExpired:
            no_answer([rule.name for rule in policy.rules], policy.seconds, "git was still reading the push")
            return 0
        found = scan_all(scans, tree, deadline)
        no_answer([rule for rule, lines in found.items() if lines is None], policy.seconds, "the scan did not finish")
        red = {rule: lines for rule, lines in found.items() if lines}
        for scan in scans:
            if found[scan.rule.name] is not None and scan.rule.name not in red:
                say(f"PASS {scan.rule.name}: {len(scan.files)} changed file(s) at {commit[:7]}")
        code = refuse_own(repo, commit, red, scans, policy, scratch) if red else 0
    say(f"exit {code} ({time.monotonic() - started:.1f} s)")
    return code


def pushed_commits(lines: list[str]) -> list[str]:
    """The commits a ``pre-push`` hook's stdin sends to branches; a deletion or a tag sends none."""
    commits: list[str] = []
    for line in lines:
        fields = line.split()
        if len(fields) != 4:
            raise ValueError(f"not a pre-push line `<local ref> <local sha> <remote ref> <remote sha>`: {line!r}")
        if fields[2].startswith("refs/heads/") and not _ZERO_SHA.fullmatch(fields[1]) and fields[1] not in commits:
            commits.append(fields[1])
    return commits


def committed_config(root: Path) -> str:
    """``.hstack.yaml`` of the checked-out commit; empty when that commit has none, or when there is no commit."""
    out = Repo(root).git(["cat-file", "--batch"], Deadline(_CONFIG_SECONDS), stdin="HEAD:.hstack.yaml\n")
    header, _, text = out.partition("\n")
    return "" if header.endswith(" missing") else text


def argument_commits(root: Path, push_args: list[str]) -> list[str]:
    """The commits a `git push` with these arguments sends to branches; HEAD without arguments."""
    if not push_args:
        return ["HEAD"]
    from prepush_route import sent_commits

    return sent_commits(root, push_args)


def run(root: Path, commits: list[str], config: str) -> int:
    from pr_push_config import ConfigUnavailableError, configured_static_rules

    try:
        rules, seconds, rulings_path = configured_static_rules(config)
    except ConfigUnavailableError as exc:
        say(f"REFUSED: the static rules cannot be read, so nothing was judged: {exc}")
        return EXIT_USAGE
    if not rules:
        return 0
    from pr_push_base_ref import DEFAULT_BASE
    from push_lane_settings import ConfigUnavailableError as SettingsUnavailableError
    from push_lane_settings import read_guards_settings

    try:
        skip_env = read_guards_settings(root)[0].prepush_env
    except SettingsUnavailableError as exc:
        say(f"REFUSED: the waiver variable's name cannot be read, so nothing was judged: {exc}")
        return EXIT_USAGE
    policy = Policy(rules, seconds, rulings_path, os.environ.get(skip_env, ""), pr_base)
    return max((judge_commit(Repo(root), commit, policy, DEFAULT_BASE) for commit in commits), default=0)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--hook-stdin", action="store_true", help="judge the commits on a pre-push hook's stdin")
    parser.add_argument("push_args", nargs="*", help="after `--`: the `git push` arguments, to judge what they send")
    args = parser.parse_args(argv)
    try:
        config = committed_config(args.repo_root)
        if not _DECLARED.search(config):
            return 0  # nothing else is loaded and nothing runs
        commits = (pushed_commits(sys.stdin.read().splitlines()) if args.hook_stdin
                   else argument_commits(args.repo_root, args.push_args))
        return run(args.repo_root, commits, config)
    except subprocess.TimeoutExpired:
        say(f"WARN: NO ANSWER in {_CONFIG_SECONDS} s while git read the committed .hstack.yaml (busy host?): the push "
            "goes on unjudged, and the full test judges it on a runner")
        return 0
    except (RuntimeError, ValueError, ImportError) as exc:  # GitError; a malformed skip value is a ValueError
        say(f"REFUSED: {exc}")
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
