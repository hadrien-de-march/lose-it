#!/usr/bin/env python3
"""Refuse a self-hosted job that never says what it needs from a host.

The full explanation is the ``--help`` text in
``check_runner_capability_labels_text.py``, which is where this docstring went
when this file reached the fleet's 400-line cap: a job naming only an operating
system and an architecture tells GitHub "any idle listener will do", and on a
pool spanning two machines GitHub believes it.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import yaml

# Loaded by PATH, not by name: this file ships as a symlink under ``scripts/``
# and again as a template copy, so ``import`` cannot find its siblings. The
# structure module owns the loader; it is bootstrapped here by path and every
# other sibling comes through it.
_structure_path = Path(__file__).resolve().parent / "check_runner_capability_labels_structure.py"
_spec = importlib.util.spec_from_file_location("check_runner_capability_labels_structure", _structure_path)
_MISSING = (
    f"the runner-capability guard could not load {_structure_path}. Every file in "
    "this family ships beside the others and they must be copied together -- a copy "
    "of this script alone cannot run."
)
if _spec is None or _spec.loader is None:
    raise RuntimeError(_MISSING)
_structure = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _structure
try:
    _spec.loader.exec_module(_structure)
except FileNotFoundError as _exc:
    # This is the FIRST thing a partial copy hits, so it is the message that has
    # to carry the remedy -- not the loader it bootstraps.
    raise RuntimeError(_MISSING) from _exc
_load_sibling = _structure.load_sibling

_text = _load_sibling("check_runner_capability_labels_text")
USAGE = _text.USAGE
HOW_TO_FIX = _text.HOW_TO_FIX
_expr = _load_sibling("check_runner_capability_labels_expr")
DECLARATION_KEY = _expr.DECLARATION_KEY
unaccounted_values = _expr.unaccounted_values
_how_to_declare = _expr._how_to_declare
_unresolved: Callable[[str, str], str] = _expr._unresolved
_array_literal_problem: Callable[[str, Callable[[list[object], str], str | None]], str | None] = (
    _expr.array_literal_problem
)
expression_jobs = _expr.expression_jobs
config_labels = _expr.config_labels
value_producers = _expr.value_producers
DeclarationError = _expr.DeclarationError

# Tokens that select a kind of machine rather than a capability of one. GitHub's
# own OS/arch selectors plus ``self-hosted``; matched case-insensitively because
# ``macOS``/``macos`` and ``ARM64``/``arm64`` are both idiomatic in the fleet.
BASE_LABELS = frozenset(
    {
        "self-hosted",
        "linux",
        "macos",
        "windows",
        "arm",
        "arm64",
        "x64",
        "x86",
    }
)

# GitHub-hosted only when EVERY label names one of GitHub's images; anything else
# targets self-hosted runners. ``[macOS, ARM64]`` with no ``self-hosted`` token
# still lands on one, so keying off that token alone left a hole.
GITHUB_HOSTED_PREFIXES = ("ubuntu-", "macos-", "windows-")



@dataclass(frozen=True)
class Violation:
    """One job that cannot prove it asked for a host able to serve it."""

    workflow: str
    job: str
    detail: str

    def render(self) -> str:
        return f"  {self.workflow}: job '{self.job}' — {self.detail}"


def capability_labels(labels: list[object]) -> list[object]:
    """The subset of ``labels`` that says what a host can DO.

    A label containing ``${{`` is not one of them, whatever its source text
    looks like. ``[self-hosted, macOS, ARM64, "${{ inputs.capability }}"]`` used
    to satisfy the guard purely because the string ``${{ inputs.capability }}``
    is not in ``BASE_LABELS`` -- while the value it stands for may be ``ARM64``
    (review of hstack#1736). An opaque label proves nothing in either direction,
    so it is not counted as a capability and not counted as a selector.
    """
    return [
        label
        for label in labels
        # `[self-hosted, macOS, ARM64, ""]` came back CLEAN: "" is not a base
        # selector and holds no interpolation, so it passed both halves of the
        # rule while denoting nothing (round-11 review of hstack#1736).
        if str(label).strip()
        and str(label).lower() not in BASE_LABELS
        # A GitHub image name is an OS selector with a version, not a capability.
        and not str(label).lower().startswith(GITHUB_HOSTED_PREFIXES)
        and "${{" not in str(label)
    ]




def _is_github_hosted(labels: list[object]) -> bool:
    """Every label names a GitHub-hosted image, so no runner of ours can match."""
    return bool(labels) and all(str(label).lower().startswith(GITHUB_HOSTED_PREFIXES) for label in labels)


def _check_labels(labels: list[object], origin: str, hosted_shortcut: bool = True) -> str | None:
    """None when this set is PROVEN acceptable; otherwise why it is not.

    The order is the whole design. Acceptability is established, never assumed:
    a set is fine because every label is a GitHub-hosted image, or because a
    capability token is present whatever else resolves to. Only then does the
    default become refusal -- including for a set whose self-hosted-ness is
    itself interpolated, which four rounds of review kept finding a way through.
    """
    where = f" {origin}" if origin else ""
    # `str(None)` is "None": every runs-on shape funnels here, so the rule does.
    unreadable = [label for label in labels if not isinstance(label, str)]
    if unreadable:
        return f"runs-on{where} is {labels!r} — {unreadable!r} is not a label"
    # False for the `{group: ...}` form: a runner GROUP is a set of SELF-HOSTED
    # machines, so a GitHub-image-looking label there does not mean the job runs
    # on GitHub. Round 13 handed that form this shortcut by accident.
    if (hosted_shortcut and _is_github_hosted(labels)) or capability_labels(labels):
        return None
    opaque = [label for label in labels if "${{" in str(label)]
    if opaque:
        return (
            f"runs-on{where} is {labels!r} — {opaque!r} may resolve to 'self-hosted' or to another "
            "base selector, and nothing here names a capability either way"
        )
    return f"runs-on{where} is {labels!r} — no capability label, so ANY self-hosted runner matches"


def _check_expression(expr: str, key: str, root: Path) -> str | None:
    """A ``${{ ... }}`` runs-on. The guard does not read it at all; a human declares it.

    A declaration covers what the guard CANNOT see; it does not overrule what it
    can. Two review rounds pushed this line in opposite directions and both were
    right, which is what fixed its position:

    * scanning every quoted string rejected
      ``${{ inputs.arch == 'ARM64' && 'ubuntu-24.04' || 'ubuntu-22.04' }}`` on the
      COMPARISON OPERAND ``'ARM64'`` -- and did so before the declaration was
      read, so a hosted-only job could not be cleared at all;
    * treating the declaration as a blanket pass then let
      ``${{ true && fromJSON('["self-hosted","macOS","ARM64"]') || 'ubuntu-latest' }}``
      through on a declared job, with a bare branch in plain sight.

    So only ``fromJSON('[...]')`` arrays are read -- GitHub's documented way of
    handing an array to ``runs-on``, and therefore unambiguously a label set --
    and they are read BEFORE the declaration, because a human's assertion must
    not be able to contradict the file it is about. Everything looser stays
    unread; that is what the declaration is for.
    """
    array_problem = _array_literal_problem(expr, _check_labels)
    if array_problem:
        return array_problem
    declared = expression_jobs(root)
    workflow = key.rsplit(":", 1)[0]
    # Value halves only, and canonicalised: `needs['select-runner']…` is the
    # same producer as the dot spelling (round-5), and a producer named in a
    # CONDITION can never reach the runs-on (round-7).
    producers = value_producers(expr)
    if key in declared:
        # A declaration on the CONSUMING job says a human checked THIS job. It
        # does not license the producer's labels: when the value comes from a
        # producer output those labels come from the knob, and the knob still
        # has to name a capability (round-18 review of hstack#1736).
        if not producers:
            return None
        labels, origin = config_labels(root)
        return _check_labels(labels, f"(resolved via {origin}, declared by {DECLARATION_KEY})")
    # Declaring the producers says a human checked what THOSE emit; it says
    # nothing about a sibling branch reading somewhere else, which was approved
    # outright (round-3 review of hstack#1736). Declared AND sole, or
    # UNRESOLVED.
    residue = unaccounted_values(expr, producers)
    if producers and not residue and all(
        f"{workflow}:{name}" in declared for name in producers
    ):
        labels, origin = config_labels(root)
        return _check_labels(labels, f"(resolved via {origin}, declared by {DECLARATION_KEY})")
    return _unresolved(expr, _how_to_declare(key, workflow, producers, declared))







def _check_runs_on(runs_on: object, key: str, root: Path) -> str | None:
    if isinstance(runs_on, str):
        if "${{" in runs_on:
            return _check_expression(runs_on, key, root)
        return _check_labels([runs_on], "")
    if isinstance(runs_on, list):
        return _check_labels(list(runs_on), "")
    if isinstance(runs_on, dict):
        return _check_mapping(runs_on)
    # The last default-pass in the file: ``runs-on: null``, a number, anything
    # this guard has no rule for used to return compliant. It cannot know such a
    # value is safe, so it says so instead (review of hstack#1736).
    return (
        f"runs-on is {runs_on!r} ({type(runs_on).__name__}), which this guard has no rule for — "
        "UNRESOLVED, not approved"
    )


def _check_mapping(runs_on: dict[str, object]) -> str | None:
    """The ``{group: ..., labels: [...]}`` form, which is self-hosted by definition.

    ``group`` is not an escape from this guard: a runner group is a SET of
    machines, so it narrows WHICH runners may match without saying what any of
    them can do -- the same shrug as a bare label list, one level up. The labels
    beside it still have to name a capability.
    """
    labels = runs_on.get("labels")
    # A single label may be a bare scalar here, not only a list. Items are NOT
    # stringified, and this form DELEGATES: it called `capability_labels`
    # directly, so the round-13 non-label rule did not reach it.
    listed = labels if isinstance(labels, list) else ([] if labels is None else [labels])
    group = runs_on.get("group")
    scope = f"group {str(group)!r}" if group else "no group"
    return _check_labels(list(listed), f"in a mapping ({scope})", hosted_shortcut=group is None)


class NoWorkflowsError(RuntimeError):
    """The directory this guard exists to walk is not there."""


def iter_workflows(root: Path) -> Iterator[Path]:
    """Every workflow file under ``root``, or a refusal naming what is missing.

    A missing directory used to end the walk silently, and a walk that yields
    nothing is indistinguishable from a repository whose every job is already
    compliant: a mistyped ``--root``, or a checkout without
    ``.github/workflows``, printed the all-clear and exited 0 having checked
    nothing (round-1 review of hstack#1736). This guard's whole value is being
    unable to pass by accident.
    """
    directory = root / ".github" / "workflows"
    if not directory.is_dir():
        raise NoWorkflowsError(
            f"{directory} is not a directory, so no workflow was checked. "
            f"The resolved root was {root}. Point --root at a repository "
            "checkout that contains .github/workflows, rather than reading an "
            "empty walk as an all-clear."
        )
    for path in sorted(directory.iterdir()):
        if path.suffix in {".yml", ".yaml"} and path.is_file():
            yield path


def _workflow_jobs(path: Path, rel: str) -> tuple[dict[str, object] | None, list[Violation]]:
    """The jobs mapping, or the violations that say why there is not one.

    Every branch here REPORTS. Returning [] would say "checked, nothing wrong"
    about a file nothing was read from, which is the false all-clear rounds 4 and
    5 each found one level of.
    """
    try:
        document = _structure.parse_yaml(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        return None, [Violation(rel, "<file>", f"is not parseable YAML, so its jobs cannot be checked: {exc}")]
    if not isinstance(document, dict):
        return None, [Violation(
            rel, "<file>",
            f"parsed as {type(document).__name__}, not a workflow mapping, so "
            "none of its jobs could be checked",
        )]
    jobs = document.get("jobs")
    # Membership, not `is not None`: an explicit `jobs: null` is a PRESENT value
    # of the wrong shape, and treating it as an absent key reported an all-clear
    # for a workflow nothing was read from.
    if "jobs" in document and not isinstance(jobs, dict):
        return None, [Violation(rel, "<jobs>", f"is a {type(jobs).__name__}, not a mapping of job ids")]
    return (jobs or {}), []


def check_workflow(path: Path, root: Path) -> list[Violation]:
    """Every job in one workflow file, checked against the invariant."""
    rel = path.relative_to(root).as_posix()
    jobs, problems = _workflow_jobs(path, rel)
    if jobs is None:
        return problems
    found: list[Violation] = []
    for name, job in jobs.items():
        if not isinstance(job, dict):
            # A job that is not a mapping has no runs-on to read, and skipping
            # it silently is the same false all-clear one level down.
            found.append(Violation(
                rel, str(name),
                f"is a {type(job).__name__}, not a job mapping, so its "
                "runs-on could not be read",
            ))
            continue
        if "runs-on" not in job:
            continue
        problem = _check_runs_on(job["runs-on"], f"{Path(rel).name}:{name}", root)
        if problem:
            found.append(Violation(rel, str(name), problem))
    return found


def check_repo(root: Path) -> list[Violation]:
    """Every workflow in ``root``, checked against the invariant.

    Refuses when NO workflow was read. A missing directory was the first way to
    reach that state and an EMPTY one is the second: the walk yields nothing, the
    CLI prints its all-clear, and it exits 0 having opened no file — the same
    false success by a different route (round-2 review of hstack#1736). The
    condition worth refusing is "this guard checked nothing", so that is what is
    tested, rather than one of the ways to arrive there.
    """
    found: list[Violation] = []
    checked = 0
    for path in iter_workflows(root):
        checked += 1
        found.extend(check_workflow(path, root))
    if checked == 0:
        raise NoWorkflowsError(
            f"{root / '.github' / 'workflows'} contains no .yml or .yaml file, so no "
            f"workflow was checked. The resolved root was {root}. An all-clear from a "
            "run that opened no file would be indistinguishable from a repository "
            "whose every job already names a capability."
        )
    return found


def _summary(violations: list[Violation], root: Path) -> str:
    return (
        f"check-runner-capability-labels: {len(violations)} self-hosted job(s) in {root} "
        "do not say what they need from a host."
    )


def _emit(violations: list[Violation], root: Path, as_json: bool) -> None:
    if as_json:
        payload = [{"workflow": v.workflow, "job": v.job, "detail": v.detail} for v in violations]
        print(json.dumps(payload, indent=2))
        # stdout carries the machine-readable answer alone; stderr says why the
        # exit is 1, which a caller watching only stderr never otherwise learns.
        if violations:
            print(f"{_summary(violations, root)} Details on stdout as JSON.", file=sys.stderr)
        return
    if not violations:
        print(f"check-runner-capability-labels: every self-hosted job in {root} names a capability.")
        return
    print(_summary(violations, root), file=sys.stderr)
    for violation in violations:
        print(violation.render(), file=sys.stderr)
    print(HOW_TO_FIX, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=USAGE, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=".", help="repository root to check (default: the working directory)")
    parser.add_argument("--json", action="store_true", help="emit the violations as JSON on stdout")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        violations = check_repo(root)
    except (NoWorkflowsError, DeclarationError) as exc:
        # Exit 2, not 1: "I could not check" is a different answer from "I
        # checked and found violations", and a caller that conflates them
        # cannot tell a broken invocation from a failing repository.
        # A malformed declaration key belongs here for the same reason: the
        # operator may have declared the very job that would otherwise be
        # refused, so reporting it as a violation would name the wrong cause.
        print(f"check-runner-capability-labels: {exc}", file=sys.stderr)
        return 2
    _emit(violations, root, args.json)
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
