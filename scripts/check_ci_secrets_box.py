#!/usr/bin/env python3
"""No job but the declared ones can reach the CI secrets box, and none of those runs a pull request's code.

``ci_secrets_box`` in ``.hstack.yaml`` declares the box (``ci_secrets_box.py`` says how). Once the base or the head of
a change declares one, the head is refused when:

* a job that is not in ``ci_secrets_box.jobs`` can be given to the box. GitHub gives a job to any runner carrying
  every label of its ``runs-on``, so a plain ``[self-hosted, Linux, X64]`` is refused as well as the box's own label;
* a label knob of ``.hstack.yaml`` (the runners of the managed pull request workflows) can, or ``linux_runners`` names
  the box's label, which would make a pool runner take the box's jobs;
* a declared job does not exist, asks for other labels than exactly the box's, sits in a workflow a pull request can
  start, has no ``if`` keeping it on the box's branch, calls a reusable workflow, needs docker or sudo, or fetches a
  pull request's code;
* another job of a declared workflow calls a reusable workflow of this repository with a job that may take a
  self-hosted Linux runner: ``ci_secrets_box.py policy`` refuses to cut the box's enrollment from such a workflow;
* a job reads one of ``ci_secrets_box.secrets`` on a self-hosted runner other than the box, unless
  ``secret_exempt_jobs`` names it.

The labels of BOTH revisions are judged, so a change cannot open the box by deleting or renaming its declaration: take
the jobs off the box and drop the block in the same change. A base whose block is malformed is named and skipped, so
that the change repairing it can pass.

This reads files, never the machine. A branch's own workflow file runs as that branch wrote it, before any check: the
box's job-start fence, with the enrollment ``ci_secrets_box.py policy`` cuts, is what refuses it there.

Usage
    python3 scripts/check_ci_secrets_box.py --base origin/main     # HEAD against main
    python3 scripts/check_ci_secrets_box.py --merge-commit HEAD    # CI: the PR merge commit

Exit codes: 0 clean (or no box declared), 1 findings (on stderr), 2 usage / git / YAML / declaration error.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_ci_secrets_box_jobs import (  # noqa: E402
    Workflow,
    declared_findings,
    reach_problem,
    read_workflow,
    secret_findings,
)
from check_runner_targets import (  # noqa: E402
    BLOCK,
    CONFIG_PATH,
    HSTACK_DEFAULT_LABELS,
    KNOB_PARENTS,
    TIERS,
    WORKFLOW_PATH,
    CheckError,
    config_mapping,
    knob_value,
)
from ci_secrets_box import SECTION, SecretsBox, SecretsBoxError, parse  # noqa: E402
from function_size_cap_git import GitError, paths_in_revision, read_revision  # noqa: E402

POOL_BLOCK = "linux_runners"


def _knob_labels(config: dict[str, object]) -> Iterator[tuple[str, object]]:
    """Each label list the managed workflows are rendered with, and where it is written."""
    block = config.get(BLOCK)
    if isinstance(block, dict):
        tiers = cast(dict[object, object], block)
        yield from ((f"{BLOCK}.{tier}", ["self-hosted", tiers[tier]]) for tier in TIERS if tier in tiers)
        return
    for knob, parent in KNOB_PARENTS.items():
        value = knob_value(config, knob)
        if value is not None:
            yield knob, value
        elif parent is None:
            yield f"{knob} (unset, the hstack default)", list(HSTACK_DEFAULT_LABELS)


def _holds(value: object, label: str) -> bool:
    """Whether ``label`` stands anywhere in ``value`` as a whole string."""
    if isinstance(value, dict):
        return any(_holds(item, label) for item in cast(dict[object, object], value).values())
    if isinstance(value, list):
        return any(_holds(item, label) for item in cast(list[object], value))
    return isinstance(value, str) and value.strip().casefold() == label.casefold()


def config_findings(config: dict[str, object], box: SecretsBox) -> list[str]:
    findings = []
    for origin, labels in _knob_labels(config):
        asked = {str(label).strip().casefold() for label in (labels if isinstance(labels, list) else [labels])}
        if asked and asked <= box.folded:
            findings.append(f"{CONFIG_PATH}: {origin} is {labels}, which the box labelled {list(box.labels)} matches: "
                            "the managed pull request workflows would run there")
    if _holds(config.get(POOL_BLOCK), box.label):
        findings.append(f"{CONFIG_PATH}: `{POOL_BLOCK}` names the box's label {box.label!r}: a pool runner carrying it "
                        "would take the box's jobs")
    return findings


def reach_findings(workflows: Sequence[Workflow], head: SecretsBox | None, base: SecretsBox | None) -> list[str]:
    """One line per undeclared job the box can be given, under the head's labels or the base's."""
    boxes = [box for box in (head, base) if box is not None]
    declared = head.jobs if head is not None else frozenset()
    findings: list[str] = []
    for workflow in workflows:
        for job_id in workflow.jobs:
            if (workflow.name, str(job_id)) in declared:
                continue
            problem = next((found for box in boxes if (found := reach_problem(workflow, job_id, box))), None)
            if problem is not None:
                findings.append(f"{workflow.path}: job `{job_id}` can be given to the secrets box: {problem}")
    return findings


def judge(config: dict[str, object], workflows: Sequence[Workflow], head: SecretsBox | None,
          base: SecretsBox | None) -> list[str]:
    """Every finding of a head whose ``.hstack.yaml`` is ``config``; ``head`` and ``base`` are the declarations."""
    boxes = [box for box in (head, base) if box is not None]
    findings = list(dict.fromkeys(line for box in boxes for line in config_findings(config, box)))
    findings += reach_findings(workflows, head, base)
    return findings if head is None else [*findings, *declared_findings(workflows, head),
                                          *secret_findings(workflows, head)]


def _config(repo_root: Path, revision: str) -> dict[str, object]:
    present = CONFIG_PATH in paths_in_revision(repo_root, revision)
    return config_mapping(read_revision(repo_root, revision, CONFIG_PATH) if present else "",
                          f"{CONFIG_PATH} at {revision}")


def _base_box(repo_root: Path, base: str) -> SecretsBox | None:
    try:
        return parse(f"{CONFIG_PATH} at {base}", _config(repo_root, base))
    except SecretsBoxError as error:
        print(f"check_ci_secrets_box: only the head is judged, the base declares no usable box: {error}",
              file=sys.stderr)
        return None


def _workflows(repo_root: Path, revision: str) -> list[Workflow]:
    paths = sorted(path for path in paths_in_revision(repo_root, revision) if WORKFLOW_PATH.fullmatch(path))
    return [read_workflow(read_revision(repo_root, revision, path), path, f"{path} at {revision}") for path in paths]


def collect(repo_root: Path, base: str, head: str) -> list[str] | None:
    """``None`` when neither revision declares a box; otherwise what is wrong with the head."""
    config = _config(repo_root, head)
    declared, before = parse(f"{CONFIG_PATH} at {head}", config), _base_box(repo_root, base)
    if declared is None and before is None:
        return None
    return judge(config, _workflows(repo_root, head), declared, before)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="No pull request job can reach the declared CI secrets box.")
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--base", help="judge --head (default HEAD) with this revision's declaration too")
    where.add_argument("--merge-commit", help="judge this merge commit against its first parent (CI)")
    parser.add_argument("--head", default="HEAD", help="the revision judged with --base (default HEAD)")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="the repository (default: cwd)")
    return parser


def _report(findings: list[str] | None) -> int:
    if findings is None:
        print(f"check_ci_secrets_box: off ({CONFIG_PATH} declares no `{SECTION}`).")
        return 0
    if not findings:
        print("check_ci_secrets_box: only the declared jobs can reach the secrets box.")
        return 0
    print(f"check_ci_secrets_box: {len(findings)} finding(s) on the CI secrets box:", file=sys.stderr)
    for line in findings:
        print(f"  {line}", file=sys.stderr)
    print("Give every other self-hosted job a label the box does not carry (a pool label); see this script's "
          "docstring for what a job of the box must be.", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    base, head = (f"{args.merge_commit}^1", args.merge_commit) if args.merge_commit else (args.base, args.head)
    try:
        return _report(collect(args.repo_root.resolve(), base, head))
    except (GitError, CheckError, SecretsBoxError) as error:
        print(f"check_ci_secrets_box: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
