#!/usr/bin/env python3
"""Run a repository's declared merge-preflight gates on a PR's reviewed head, for the pre-push hook (hstack#6394).

The hook's ``medium_only_defer`` rule refuses a fix push on a deferred parent. It already lets through the push
that greens a red GitHub check row and the push that clears a pre-merge check recorded by the canonical merge gate.
A consumer's OWN merge preflight is neither, so its refusal was invisible: the parent could neither merge nor take
the push that greens the gate.

``pr_push.merge_gates`` in the BASE ``.hstack.yaml`` (``origin/<the PR base>``) declares those gates as argv
commands, so a PR cannot declare a gate for itself. ``check`` runs each one, in order, from a throwaway detached
checkout of the reviewed head, never in the caller's worktree. A gate exiting 0 accepts the head and a gate exiting
1 refuses it. Any other exit (an interpreter that could not load the gate exits 2, a shell 126 or 127), a missing
executable or a timeout mean the gate CANNOT RUN. That never counts as a refusal, and it outranks a refusal by
another gate: every gate runs, and the exemption opens only when none failed to run and one refused.
The ``hstack.pr_push_merge_gates_policy`` module validates the same entry shape at config load.

Exit codes of ``check``:

* 0: a gate refuses the reviewed head. stdout starts with ``ADMIT_MARKER`` and the gate's name, then the tail of
  its report, and the admission is appended to ``<git-common-dir>/hstack-premerge-refusals/exceptions.jsonl``.
* 1: every declared gate accepts the reviewed head, so the deferral can be consummated as it stands.
* 2: the gates could not be evaluated (the base or its config unreadable, a malformed entry, a gate that cannot
  run). The reason goes to stdout. It never admits a push.
* 3: no gate is declared on the base. Nothing is printed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

EXIT_REFUSED = 0
EXIT_ACCEPTED = 1
EXIT_CANNOT = 2
EXIT_NONE = 3
#: The first stdout line of an admission. The hook requires it beside exit 0, so a helper that exits 0 without
#: evaluating anything (an empty or truncated file) never opens the exemption.
ADMIT_MARKER = "hstack-declared-merge-gate: REFUSED"
DEFAULT_TIMEOUT_SECONDS = 300
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_GATE_KEYS = ("name", "command", "timeout_seconds")
_HEAD_LINES = 5
_TAIL_LINES = 15
# A pre-push hook may run with these set; a git or a gate started in another checkout must not inherit them.
_GIT_LOCAL_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_OBJECT_DIRECTORY")


class CannotEvaluate(Exception):
    """The gates cannot be evaluated; the message names what and why."""


@dataclass(frozen=True)
class Gate:
    name: str
    command: tuple[str, ...]
    timeout_seconds: int


@dataclass(frozen=True)
class Outcome:
    """``refused``, ``accepted`` or ``cannot_run``, with the exit code and the gate's report.

    A ``cannot_run`` detail is the whole captured report; the others keep its head and tail (``_excerpt``).
    """

    gate: Gate
    verdict: str
    exit_code: int | None
    detail: str


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _GIT_LOCAL_VARS}


def _git(repo: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False,
                              timeout=timeout, env=_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CannotEvaluate(f"git {' '.join(args)} could not run in {repo}: {exc}") from exc


def _git_out(repo: Path, *args: str) -> str:
    done = _git(repo, *args)
    if done.returncode != 0:
        raise CannotEvaluate(f"git {' '.join(args)} failed in {repo} (rc={done.returncode}): {done.stderr.strip()}")
    return done.stdout


def _pr_view_argv(pr: str) -> list[str]:
    """``gh pr view <pr> --json baseRefName`` read over REST by ``gh_pr_view_rest.py`` beside this file (hstack#6502,
    PR C slice 2: GitHub's GraphQL burst limit refused gh pr view while REST answered); without that helper (a
    partial sync) the same gh pr view, named on stderr."""
    helper = Path(__file__).resolve().with_name("gh_pr_view_rest.py")
    if os.environ.get("HSTACK_PR_VIEW_TRANSPORT") == "graphql":  # the kill switch: the gh pr view call itself
        return ["gh", "pr", "view", pr, "--json", "baseRefName"]
    if helper.is_file():
        return [sys.executable, str(helper), pr, "--json", "baseRefName"]
    print(f"declared_merge_gates: NOTE {helper} is missing (re-run hstack sync); reading PR #{pr} with gh pr view "
          "(GraphQL), as before hstack#6502", file=sys.stderr)
    return ["gh", "pr", "view", pr, "--json", "baseRefName"]


def pr_base(pr: str) -> str:
    """The PR's base branch, from ``gh pr view`` (over REST); an unreadable answer is never guessed."""
    try:
        done = subprocess.run(_pr_view_argv(pr), capture_output=True, text=True,
                              check=False, timeout=180, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CannotEvaluate(f"gh pr view {pr} --json baseRefName could not run: {exc}") from exc
    if done.returncode == 0 and done.stderr:
        sys.stderr.write(done.stderr)  # a successful REST-to-GraphQL fallback keeps its warning visible
    if done.returncode != 0:
        raise CannotEvaluate(f"gh pr view {pr} --json baseRefName exited {done.returncode}: {done.stderr.strip()}")
    try:
        base = json.loads(done.stdout).get("baseRefName")
    except (ValueError, AttributeError) as exc:
        raise CannotEvaluate(f"gh pr view {pr} --json baseRefName printed no usable JSON: {exc}") from exc
    if not isinstance(base, str) or not base:
        raise CannotEvaluate(f"gh pr view {pr} --json baseRefName named no base branch ({done.stdout.strip()[:200]})")
    return base


def base_ref(base: str) -> str:
    """The fully qualified remote-tracking ref of ``base``: a tag or branch named ``origin/<base>`` cannot shadow it."""
    return f"refs/remotes/origin/{base}"


def base_config(repo: Path, base: str) -> str | None:
    """``refs/remotes/origin/<base>:.hstack.yaml``, or ``None`` when the base has no such file."""
    revision = base_ref(base)
    if not _git_out(repo, "ls-tree", "--name-only", revision, ".hstack.yaml").strip():
        return None
    return _git_out(repo, "show", f"{revision}:.hstack.yaml")


def _gate(where: str, entry: object) -> Gate:
    if not isinstance(entry, dict):
        raise CannotEvaluate(f"`{where}` must be a mapping with `name` and `command`; got {entry!r}")
    unknown = sorted(str(k) for k in entry if k not in _GATE_KEYS)
    if unknown:
        raise CannotEvaluate(f"`{where}` has unknown key(s) {unknown}; allowed: {', '.join(_GATE_KEYS)}")
    name = entry.get("name")
    if not isinstance(name, str) or not _NAME.match(name):
        raise CannotEvaluate(f"`{where}.name` must match {_NAME.pattern}; got {name!r}")
    command = entry.get("command")
    if not isinstance(command, list) or not command or any(not isinstance(a, str) or not a.strip() for a in command):
        raise CannotEvaluate(f"`{where}.command` must be a non-empty argv list of strings; got {command!r}")
    timeout = entry.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if type(timeout) is not int or timeout < 1:
        raise CannotEvaluate(f"`{where}.timeout_seconds` must be an integer >= 1; got {timeout!r}")
    return Gate(name=name, command=tuple(command), timeout_seconds=timeout)


def parse_gates(text: str, label: str) -> tuple[Gate, ...]:
    """The gates ``label`` declares; ``()`` when it declares none. A malformed declaration raises."""
    try:
        import yaml

        data = yaml.safe_load(text)
    except Exception as exc:  # PyYAML missing or bad YAML: one answer, with the cause named
        raise CannotEvaluate(f"cannot read {label}: {type(exc).__name__}: {exc}") from exc
    block = data.get("pr_push") if isinstance(data, dict) else None
    value = block.get("merge_gates", []) if isinstance(block, dict) else []
    if not isinstance(value, list):
        raise CannotEvaluate(f"{label}: `pr_push.merge_gates` must be a list of gates; got {value!r}")
    gates = tuple(_gate(f"{label}: pr_push.merge_gates[{i}]", entry) for i, entry in enumerate(value))
    names = [g.name for g in gates]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise CannotEvaluate(f"{label}: `pr_push.merge_gates` repeats name(s) {duplicates}")
    return gates


@contextmanager
def reviewed_checkout(repo: Path, sha: str) -> Iterator[Path]:
    """A detached checkout of ``sha`` in a temporary directory, removed afterwards."""
    parent = Path(tempfile.mkdtemp(prefix="hstack-merge-gate-"))
    tree = parent / "head"
    try:
        _git_out(repo, "worktree", "add", "--detach", "--quiet", str(tree), sha)
        yield tree
    finally:
        _remove_checkout(repo, parent, tree)


def _remove_checkout(repo: Path, parent: Path, tree: Path) -> None:
    """Remove only this evaluation's checkout; a failure is raised, so no admission rests on a dirty cleanup."""
    problems: list[str] = []
    if tree.exists():
        done = _git(repo, "worktree", "remove", "--force", str(tree))
        if done.returncode != 0:
            problems.append(f"git worktree remove --force {tree} exited {done.returncode}: {done.stderr.strip()}")
    try:
        shutil.rmtree(parent)
    except OSError as exc:
        problems.append(f"cannot remove the temporary checkout directory {parent}: {exc}")
    if problems:
        raise CannotEvaluate("; ".join(problems))


def _lines(text: str) -> list[str]:
    return [line.rstrip() for line in text.splitlines() if line.strip()]


def _decoded(output: str | bytes | None) -> str:
    """What a timed-out gate printed: ``TimeoutExpired`` carries raw bytes even under ``text=True``."""
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="backslashreplace")
    return output or ""


def _excerpt(text: str) -> str:
    """The first ``_HEAD_LINES`` and the last ``_TAIL_LINES`` lines, with an elision marker between them.

    A gate commonly prints its cause first and progress after it, so a bare tail would lose the cause (hstack#6398).
    """
    lines = [line[:300] for line in _lines(text)]
    if len(lines) <= _HEAD_LINES + _TAIL_LINES:
        return "\n".join(lines)
    elided = len(lines) - _HEAD_LINES - _TAIL_LINES
    return "\n".join([*lines[:_HEAD_LINES], f"... {elided} line(s) elided ...", *lines[-_TAIL_LINES:]])


def run_gate(gate: Gate, tree: Path, env: dict[str, str]) -> Outcome:
    """Run one gate from ``tree``; a gate that cannot start or finish is ``cannot_run``, never ``refused``."""
    try:
        # stdin is closed: the pre-push hook's stdin holds the push records of the other branches.
        # One pipe for both streams keeps the emission order, so the excerpt's head is what the gate said first.
        done = subprocess.run(list(gate.command), cwd=tree, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, check=False, timeout=gate.timeout_seconds,
                              env={**env, "HSTACK_MERGE_GATE_NAME": gate.name}, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        detail = f"still running after timeout_seconds={gate.timeout_seconds}"
        whole = "\n".join(_lines(_decoded(exc.stdout)))
        return Outcome(gate, "cannot_run", None, f"{detail}\n{whole}" if whole else detail)
    except OSError as exc:
        return Outcome(gate, "cannot_run", None, f"could not start {gate.command[0]!r}: {exc}")
    report = done.stdout or ""
    if done.returncode == 0:
        return Outcome(gate, "accepted", 0, _excerpt(report))
    if done.returncode == 1:
        return Outcome(gate, "refused", 1, _excerpt(report))
    # Only exit 1 is the refusal contract: an interpreter that could not load the gate (python3 exits 2 on a
    # missing script, a shell 126 or 127) evaluated nothing, so it can never authorize a push.
    # The whole report, untruncated: nothing was evaluated, so the cause is all the operator gets (hstack#6398).
    whole = "\n".join(_lines(report))
    return Outcome(gate, "cannot_run", done.returncode, f"exit {done.returncode} (not the refusal exit 1): {whole}")


def _log_admitted(repo: Path, outcome: Outcome, args: argparse.Namespace) -> None:
    common = Path(_git_out(repo, "rev-parse", "--git-common-dir").strip())
    store = (common if common.is_absolute() else repo / common) / "hstack-premerge-refusals"
    store.mkdir(parents=True, exist_ok=True)
    entry = {
        "pr": args.pr,
        "source": "declared_merge_gate",
        "gate": outcome.gate.name,
        "exit_code": outcome.exit_code,
        "refusal": outcome.detail,
        "reviewed": args.reviewed,
        "pushed": args.new,
        "at": datetime.now(UTC).isoformat(),
    }
    with (store / "exceptions.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")


def evaluate(repo: Path, args: argparse.Namespace) -> tuple[int, list[Outcome], tuple[Gate, ...]]:
    """Read the base's gates and run every one on the reviewed head; a gate that cannot run outranks a refusal."""
    base = pr_base(args.pr)
    text = base_config(repo, base)
    # A base that never names the knob is the default: say nothing, parse nothing, run nothing.
    if text is None or "merge_gates" not in text:
        return EXIT_NONE, [], ()
    gates = parse_gates(text, f"{base_ref(base)}:.hstack.yaml")
    if not gates:
        return EXIT_NONE, [], ()
    env = {**_env(), "HSTACK_MERGE_GATE_PR": args.pr, "HSTACK_MERGE_GATE_HEAD": args.reviewed,
           "HSTACK_MERGE_GATE_BASE": base_ref(base), "HSTACK_MERGE_GATE_REPO": str(repo)}
    with reviewed_checkout(repo, args.reviewed) as tree:
        outcomes = [run_gate(gate, tree, env) for gate in gates]
    if any(o.verdict == "cannot_run" for o in outcomes):
        return EXIT_CANNOT, outcomes, gates
    refused = any(o.verdict == "refused" for o in outcomes)
    return (EXIT_REFUSED if refused else EXIT_ACCEPTED), outcomes, gates


def _say_outcomes(outcomes: list[Outcome], skip: Outcome | None = None) -> None:
    for outcome in outcomes:
        if outcome is skip:
            continue
        sys.stdout.write(f"gate {outcome.gate.name}: {outcome.verdict.replace('_', ' ')}\n")
        for line in outcome.detail.splitlines():
            sys.stdout.write(f"  {line}\n")


def cmd_check(args: argparse.Namespace) -> int:
    repo = Path(args.repo_root)
    try:
        code, outcomes, gates = evaluate(repo, args)
    except CannotEvaluate as exc:
        sys.stdout.write(f"the declared merge gates could not be evaluated: {exc}\n")
        return EXIT_CANNOT
    if code == EXIT_NONE:
        return EXIT_NONE
    if code == EXIT_REFUSED:
        refused = next(o for o in outcomes if o.verdict == "refused")
        try:
            _log_admitted(repo, refused, args)
        except (CannotEvaluate, OSError) as exc:
            sys.stdout.write(f"gate {refused.gate.name} refused, but the admission could not be logged: {exc}\n")
            return EXIT_CANNOT
        sys.stdout.write(f"{ADMIT_MARKER} {refused.gate.name}\n")
        sys.stdout.write(f"declared merge gate {refused.gate.name} REFUSES the reviewed head {args.reviewed} "
                         f"(exit {refused.exit_code}); its report ends:\n{refused.detail or '<no output>'}\n")
        _say_outcomes(outcomes, skip=refused)
        return EXIT_REFUSED
    _say_outcomes(outcomes)
    names = ", ".join(g.name for g in gates)
    if code == EXIT_CANNOT:
        sys.stdout.write(f"the declared merge gates ({names}) were not all evaluated on the reviewed head, and a "
                         "gate that cannot run never opens the exemption, whatever the others say\n")
    else:
        sys.stdout.write(f"every declared merge gate ({names}) accepts the reviewed head {args.reviewed}\n")
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    chk = sub.add_parser("check", help="run the base's declared gates on the reviewed head")
    chk.add_argument("--repo-root", required=True)
    chk.add_argument("--pr", required=True)
    chk.add_argument("--reviewed", required=True, help="the PR head the review scored (the push's remote SHA)")
    chk.add_argument("--new", required=True, help="the head being pushed, recorded in the admission log")
    chk.set_defaults(func=cmd_check)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
