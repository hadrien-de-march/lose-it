#!/usr/bin/env python3
"""A repository whose BASE declares ``runner_targets`` asks for no macOS runner (hstack#4715, P2).

The universal-pool plan (``docs/plans/2026-11-24-universal-runner-pool.md`` in hstack) takes every CI job off the
Macs. A repository declares it has moved by carrying the ``runner_targets:`` block in its ``.hstack.yaml``, which
derives its five runner label knobs from pool labels. From then on a change that brings a Mac back is refused:

* a label knob of the head ``.hstack.yaml`` that names macOS, whether written by hand or inherited: a head that drops
  the block and leaves ``ci_self_hosted_runner_labels`` unset falls back to hstack's ``[self-hosted, macOS, ARM64]``,
  and every unset knob inherits it;
* a ``runner_targets`` tier label (``heavy``, ``gate``, ``light``, ``review``) that is ``macOS``;
* a job ``runs-on`` label in any ``.github/workflows/*.yml`` of the head that names macOS (a ``macOS`` label, a
  ``macos-*`` hosted image, or either inside an expression), hand-written workflows included. Only labels are read:
  the string or list form, or a mapping's ``labels``; a mapping's ``group`` names a runner group, never a label;
* a label that takes a static matrix value whole (``${{ matrix.os }}``, ``${{ matrix['os'] }}``,
  ``${{ matrix.target.runner }}``), when a value the axis lists or an ``include`` entry sets names macOS. Only the
  referenced axis is read, and an ``exclude`` is not subtracted: drop the macOS value from the axis instead;
* a label holding any other expression fails closed (hstack#4937), whatever its form (an index, another job's
  output, a variable, a dynamic matrix, a boolean): only the EXACT ``select-runner`` forms hstack's templates render,
  in a job that needs the managed ``select-runner``, and a label opening with a literal prefix are accepted
  (``check_runner_targets_expr.py`` lists them and says why).

A label holding ``macos`` as one segment of a longer custom label (``pool-macos-transition``) is a pool label, not a
Mac. A ``runner_targets`` that is not a mapping, a workflow whose ``jobs`` is not a mapping, a job that is not a
mapping and a label that is not a string are input errors (exit 2), never a clean scan.

The declaration is read from the BASE revision, never the head, so a change cannot switch its own guard off by
deleting the block. To go back to a Mac on purpose, first merge a change that removes the block and keeps pool labels
written by hand; the next change, whose base no longer declares the migration, may then name macOS.

Usage
    python3 scripts/check_runner_targets.py --base origin/main     # HEAD against main
    python3 scripts/check_runner_targets.py --merge-commit HEAD    # CI: the PR merge commit

Exit codes: 0 clean (or the base declares no migration), 1 a macOS label or an unresolved expression (reported on
stderr), 2 usage / git / YAML / shape error.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_runner_targets_expr import (  # noqa: E402
    UnreadableLiteral,
    prefixed,
    select_runner_labels,
    select_runner_problem,
    static_labels,
)
from function_size_cap_git import GitError, paths_in_revision, read_revision  # noqa: E402

CONFIG_PATH = ".hstack.yaml"
BLOCK = "runner_targets"
TIERS = ("heavy", "gate", "light", "review")
HSTACK_DEFAULT_LABELS = ("self-hosted", "macOS", "ARM64")
#: Each of the five knobs ``runner_targets`` derives -> the knob it inherits when unset (``None``: the hstack default).
#: ``ci_gate_runner_labels`` unset keeps ``quality`` on the select-runner route, which serves the self-hosted labels,
#: and ``managed-drift-guard`` on the self-hosted labels; set, the drift guard asks for its static list (hstack#4711).
KNOB_PARENTS: dict[str, str | None] = {
    "ci_self_hosted_runner_labels": None,
    "ci_gate_runner_labels": "ci_self_hosted_runner_labels",
    "ci_control_workflow_runner_labels": "ci_self_hosted_runner_labels",
    "ci_review_runner_labels": "ci_self_hosted_runner_labels",
    "main_ci.quality_runner_labels": "ci_review_runner_labels",
}
#: ``macOS`` or a ``macos-<image>`` token standing alone: the characters a runner label is made of (``-``, ``_``, ``.``)
#: on either side make it a segment of a longer custom label such as ``pool-macos-transition``.
_MACOS = re.compile(
    r"(?<![A-Za-z0-9_.-])macos(?:-[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*)?(?![A-Za-z0-9_.-])", re.IGNORECASE
)
#: One key of a matrix path: dot access (``.os``, ``. os``) or a string index (``['os']``, ``''`` escaping a quote).
#: Actions skips whitespace between expression tokens, never inside a quoted key.
_MATRIX_KEY = re.compile(r"\s*(?:\.\s*([A-Za-z_][A-Za-z0-9_-]*)|\[\s*'((?:[^']|'')*)'\s*\])")
#: A ``runs-on`` (or one of its labels) that is a static matrix value taken whole: ``${{ matrix.os }}``,
#: ``${{ matrix['os'] }}`` or a mixed path such as ``${{ matrix.target['runner'] }}``. Actions resolves context names
#: and keys without regard to ASCII case (``${{ MATRIX.OS }}``), so the selector and the lookup do too.
MATRIX_VALUE = re.compile(r"\$\{\{\s*matrix((?:" + _MATRIX_KEY.pattern + r")+)\s*\}\}", re.IGNORECASE)
#: The only plain scalars Actions reads as booleans; PyYAML's YAML 1.1 table also takes ``on``/``off``/``yes``/``no``.
_ACTIONS_BOOL = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
_BOOL_TAG = "tag:yaml.org,2002:bool"
#: Actions reads a date-shaped plain scalar (``runs-on: 2026-11-26``) as a string, never a YAML 1.1 timestamp.
_TIMESTAMP_TAG = "tag:yaml.org,2002:timestamp"
WORKFLOW_PATH = re.compile(r"\.github/workflows/[^/]+\.ya?ml")
#: The keys of a mapping ``runs-on``; Actions reads no other, and an expression key is not resolved.
_RUNS_ON_KEYS = ("group", "labels")
_UNRESOLVED_HINT = (
    "which this check cannot resolve to static labels (hstack#4937): write a literal label, a whole static matrix "
    "value (`${{ matrix.<axis> }}` whose axis lists labels), or the managed select-runner output "
    "`${{ fromJSON(needs.select-runner.outputs.runner) }}` in a job that needs `select-runner`"
)


class CheckError(Exception):
    """An input this check cannot read; it is reported (exit 2), never taken as clean."""


class UnresolvedMatrix(ValueError):
    """A whole matrix selector whose values are not all static labels; the message says which part of the matrix."""


def read_yaml(text: str, source: str, *, workflow: bool = False) -> object:
    """``text`` parsed; a ``workflow`` reads booleans as Actions does, so a matrix axis ``on:`` stays a key ``on``."""
    try:
        import yaml
    except ImportError as error:
        raise CheckError(f"PyYAML is required to read {source}; install pyyaml") from error
    try:
        return yaml.load(text, Loader=_workflow_loader(yaml.SafeLoader)) if workflow else yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise CheckError(f"{source} is not valid YAML: {error}") from error


def _workflow_loader(safe_loader: type[yaml.SafeLoader]) -> type[yaml.SafeLoader]:
    """A SafeLoader subclass whose own resolver table reads only true/false as booleans and no timestamps, as Actions
    does; PyYAML's shared table is kept."""

    class WorkflowLoader(safe_loader):  # type: ignore[valid-type,misc]  # a class built from the lazily imported loader
        pass

    WorkflowLoader.yaml_implicit_resolvers = {
        initial: [(tag, pattern) for tag, pattern in resolvers if tag not in (_BOOL_TAG, _TIMESTAMP_TAG)]
        for initial, resolvers in safe_loader.yaml_implicit_resolvers.items()
    }
    WorkflowLoader.add_implicit_resolver(_BOOL_TAG, _ACTIONS_BOOL, list("tTfF"))
    return WorkflowLoader


def config_mapping(text: str, source: str) -> dict[str, object]:
    """The top-level mapping of a ``.hstack.yaml`` text; an absent file (``""``) reads as empty."""
    loaded = read_yaml(text, source) if text.strip() else {}
    if not isinstance(loaded, dict):
        raise CheckError(f"{source}: expected a mapping at the top level, got {type(loaded).__name__}")
    config = {str(key): value for key, value in cast(dict[object, object], loaded).items()}
    if BLOCK in config:
        _tiers(config[BLOCK], source)
    return config


def _tiers(block: object, source: str) -> dict[object, object]:
    """A present ``runner_targets`` block, which must be a mapping: ``null`` or a scalar is not an omitted block."""
    if not isinstance(block, dict):
        raise CheckError(f"{source}: `{BLOCK}` must be a mapping such as `{{profile: universal-pool}}`, got {block!r}")
    return cast(dict[object, object], block)


def names_macos(value: object) -> bool:
    """Whether a label, a label list or a ``runs-on`` mapping names macOS anywhere in its text."""
    if isinstance(value, str):
        return bool(_MACOS.search(value))
    if isinstance(value, list):
        return any(names_macos(item) for item in cast(list[object], value))
    if isinstance(value, dict):
        return any(names_macos(item) for item in cast(dict[object, object], value).values())
    return False


def knob_value(config: dict[str, object], knob: str) -> object | None:
    block, _, key = knob.rpartition(".")
    holder = config.get(block) if block else config
    return cast(dict[object, object], holder).get(key) if isinstance(holder, dict) else None


def _effective(config: dict[str, object], knob: str) -> tuple[object, str]:
    """A knob's labels at the head when no block derives them, and where they come from."""
    value = knob_value(config, knob)
    if value is not None:
        return value, f"{knob} in {CONFIG_PATH}"
    parent = KNOB_PARENTS[knob]
    if parent is None:
        return list(HSTACK_DEFAULT_LABELS), f"{knob} unset: the hstack default {list(HSTACK_DEFAULT_LABELS)}"
    labels, origin = _effective(config, parent)
    return labels, f"{knob} unset, inherits {origin}"


def config_findings(config: dict[str, object]) -> list[str]:
    """One line per macOS label the head ``.hstack.yaml`` asks for."""
    findings = [f"{CONFIG_PATH}: {knob} names macOS" for knob in KNOB_PARENTS if names_macos(knob_value(config, knob))]
    if BLOCK in config:
        tiers = _tiers(config[BLOCK], CONFIG_PATH)
        findings += [f"{CONFIG_PATH}: {BLOCK}.{tier} names macOS" for tier in TIERS if names_macos(tiers.get(tier))]
        return findings
    findings.append(f"{CONFIG_PATH}: the head drops `{BLOCK}`, which the base declares")
    for knob in KNOB_PARENTS:
        labels, origin = _effective(config, knob)
        if knob_value(config, knob) is None and names_macos(labels):
            findings.append(f"{CONFIG_PATH}: {origin}, which names macOS")
    return findings if len(findings) > 1 else []


def matrix_path(selector: re.Match[str]) -> tuple[str, ...]:
    """The keys of a whole matrix selector: ``("target", "runner")`` for ``${{ matrix.target['runner'] }}``."""
    return tuple(dot or indexed.replace("''", "'") for dot, indexed in _MATRIX_KEY.findall(selector.group(1)))


def _matrix_key(mapping: object, key: str) -> object:
    """``mapping[key]`` as Actions looks a matrix key up: an exact match first, then one equal but for ASCII case."""
    if not isinstance(mapping, dict):
        return None
    entries = cast(dict[object, object], mapping)
    if key in entries:
        return entries[key]
    folded = [value for name, value in entries.items() if isinstance(name, str) and name.lower() == key.lower()]
    return folded[0] if key.isascii() and folded else None


def matrix_values(job: dict[object, object], reference: tuple[str, ...]) -> list[object]:
    """Every value a static ``strategy.matrix`` gives ``reference``: its axis list and the ``include`` entries that set
    it. Raises ``UnresolvedMatrix`` naming the part that is not static: the matrix, the axis or ``include`` built by an
    expression, an ``include`` entry without the axis (whether it joins a combination or stands alone without a label
    is Actions' matching rule, which this check does not model: name the axis in every entry), no value, or a value
    that is no label list."""
    strategy = job.get("strategy")
    matrix = cast(dict[object, object], strategy).get("matrix") if isinstance(strategy, dict) else None
    if not isinstance(matrix, dict):
        raise UnresolvedMatrix(f"`strategy.matrix` is not a static mapping: {matrix!r}")
    axis, *keys = reference
    listed, include = _matrix_key(matrix, axis), cast(dict[object, object], matrix).get("include", [])
    if listed is not None and not isinstance(listed, list):
        raise UnresolvedMatrix(f"`strategy.matrix.{axis}` is not a static list: {listed!r}")
    if not isinstance(include, list) or not all(isinstance(entry, dict) for entry in cast(list[object], include)):
        raise UnresolvedMatrix(f"`strategy.matrix.include` is not a static list of mappings: {include!r}")
    included = [_matrix_key(entry, axis) for entry in cast(list[object], include)]
    if None in included:
        raise UnresolvedMatrix(f"a `strategy.matrix.include` entry does not name `{axis}`")
    values = list(cast(list[object], listed or [])) + included
    for key in keys:
        values = [_matrix_key(value, key) for value in values]
    if not values:
        raise UnresolvedMatrix(f"`strategy.matrix` gives `{axis}` no value")
    unstatic = [value for value in values if not static_labels(value)]
    if unstatic:
        raise UnresolvedMatrix(f"matrix.{'.'.join(reference)} takes {unstatic[0]!r}, which is no static label list")
    return values


def _label_finding(label: str, job: dict[object, object], jobs: dict[object, dict[object, object]]) -> str | None:
    """Why one ``runs-on`` label is refused: it names macOS, or it holds an expression this check cannot resolve.

    A label opening with a literal prefix is judged as the whole label it resolves to (``box-${{ 'macos-14' }}`` is
    ``box-macos-14``, a custom label), so the prefix rule comes before the macOS text check."""
    text = label.strip()
    selector = MATRIX_VALUE.fullmatch(text)
    if selector is not None:
        reference = matrix_path(selector)
        try:
            values = matrix_values(job, reference)
        except UnresolvedMatrix as error:
            return f"holds `{text}` ({error}), {_UNRESOLVED_HINT}"
        return f"takes matrix.{'.'.join(reference)} {values!r}, which names macOS" if names_macos(values) else None
    if "${{" in text and prefixed(text):
        return None
    if names_macos(text):
        return "names macOS"
    return None if "${{" not in text else _expression_finding(text, job, jobs)


def _expression_finding(text: str, job: dict[object, object], jobs: dict[object, dict[object, object]]) -> str | None:
    """A whole-expression label: refused unless it is a ``SELECT_RUNNER_FORMS`` form the job can read, whose literals
    name no macOS label; the line says which literal or which dependency broke it."""
    try:
        literals = select_runner_labels(text)
    except UnreadableLiteral as error:
        return f"holds `{text}` ({error}), {_UNRESOLVED_HINT}"
    problem = None if literals is None else select_runner_problem(jobs, job)
    if literals is None or problem is not None:
        return f"holds `{text}`{f' ({problem})' if problem else ''}, {_UNRESOLVED_HINT}"
    return f"takes {literals!r}, which names macOS" if names_macos(literals) else None


def runs_on_labels(runs_on: object, where: str) -> list[str]:
    """The labels a ``runs-on`` asks for: the string, the list or a mapping's ``labels``, never its runner ``group``.

    An omitted ``runs-on`` (a ``uses:`` job) or ``labels`` asks for none; an explicit ``null``, an empty label and a
    mapping key other than ``group`` and ``labels`` (an expression key such as ``${{ 'labels' }}`` included, never
    resolved) are input errors."""
    if isinstance(runs_on, dict):
        mapping = cast(dict[object, object], runs_on)
        unknown = [key for key in mapping if key not in _RUNS_ON_KEYS]
        if unknown:
            raise CheckError(f"{where}: the mapping key {unknown[0]!r} is neither `group` nor `labels`")
        runs_on = mapping.get("labels", [])
    items = cast(list[object], runs_on) if isinstance(runs_on, list) else [runs_on]
    if not all(isinstance(item, str) and item for item in items):
        raise CheckError(f"{where}: the labels must be a non-empty string or a list of non-empty strings")
    return cast(list[str], items)


def _job_findings(
    path: str, source: str, job_id: object, job: dict[object, object], jobs: dict[object, dict[object, object]]
) -> list[str]:
    """One line per label of the job's ``runs-on`` that names macOS or that this check cannot resolve."""
    runs_on = job.get("runs-on", [])
    labels = runs_on_labels(runs_on, f"{source}: job `{job_id}` runs-on {runs_on!r}")
    findings = [finding for label in labels if (finding := _label_finding(label, job, jobs)) is not None]
    return [f"{path}: job `{job_id}` runs-on {runs_on!r} {finding}" for finding in findings]


def workflow_jobs(workflow: object, source: str) -> dict[object, dict[object, object]]:
    """A workflow's jobs; a ``jobs`` or a job this check cannot read is an input error, never a clean scan."""
    jobs = cast(dict[object, object], workflow).get("jobs") if isinstance(workflow, dict) else None
    if not isinstance(jobs, dict):
        raise CheckError(f"{source}: `jobs` must be a mapping of job ids, got {type(jobs).__name__}")
    for job_id, job in cast(dict[object, object], jobs).items():
        if not isinstance(job, dict):
            raise CheckError(f"{source}: job `{job_id}` must be a mapping, got {type(job).__name__}")
    return cast(dict[object, dict[object, object]], jobs)


def workflow_text_findings(text: str, path: str, source: str) -> list[str]:
    """One line per ``runs-on`` label of one workflow that names macOS or that this check cannot resolve."""
    jobs = workflow_jobs(read_yaml(text, source, workflow=True), source)
    return [finding for job_id, job in jobs.items() for finding in _job_findings(path, source, job_id, job, jobs)]


def workflow_findings(repo_root: Path, revision: str) -> list[str]:
    """``workflow_text_findings`` of every workflow file of ``revision``."""
    findings: list[str] = []
    for path in sorted(p for p in paths_in_revision(repo_root, revision) if WORKFLOW_PATH.fullmatch(p)):
        findings += workflow_text_findings(read_revision(repo_root, revision, path), path, f"{path} at {revision}")
    return findings


def collect(repo_root: Path, base: str, head: str) -> list[str] | None:
    """``None`` when the base declares no migration; otherwise every macOS label of the head."""
    base_paths = paths_in_revision(repo_root, base)
    base_text = read_revision(repo_root, base, CONFIG_PATH) if CONFIG_PATH in base_paths else ""
    if BLOCK not in config_mapping(base_text, f"{CONFIG_PATH} at {base}"):
        return None
    head_text = read_revision(repo_root, head, CONFIG_PATH) if CONFIG_PATH in paths_in_revision(repo_root, head) else ""
    return config_findings(config_mapping(head_text, f"{CONFIG_PATH} at {head}")) + workflow_findings(repo_root, head)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="A repo whose base declares runner_targets asks for no macOS runner.")
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--base", help="judge --head (default HEAD) against this revision's declaration")
    where.add_argument("--merge-commit", help="judge this merge commit against its first parent (CI)")
    parser.add_argument("--head", default="HEAD", help="the revision judged with --base (default HEAD)")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="the repository (default: cwd)")
    return parser


def _report(findings: list[str] | None, base: str) -> int:
    if findings is None:
        print(f"check_runner_targets: off ({CONFIG_PATH} at {base} declares no `{BLOCK}`).")
        return 0
    if not findings:
        print(f"check_runner_targets: no macOS label ({CONFIG_PATH} at {base} declares `{BLOCK}`).")
        return 0
    print(f"check_runner_targets: {len(findings)} finding(s): a macOS runner in a repository migrated off the Macs, "
          "or a runs-on this check cannot resolve (hstack#4715):", file=sys.stderr)
    for line in findings:
        print(f"  {line}", file=sys.stderr)
    print(f"Ask for a pool label instead (the `{BLOCK}` tiers). To return to a Mac on purpose, first merge a change "
          f"that removes `{BLOCK}` and writes pool labels by hand; see this script's docstring.", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    base, head = (f"{args.merge_commit}^1", args.merge_commit) if args.merge_commit else (args.base, args.head)
    try:
        return _report(collect(args.repo_root.resolve(), base, head), base)
    except (GitError, CheckError) as error:
        print(f"check_runner_targets: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
