#!/usr/bin/env python3
"""The dedicated CI secrets box: one runner for the jobs that hold secrets, which never takes a pull request job.

A runner that takes pull request jobs runs code nobody has reviewed yet, as a user that can rewrite its own runner.
A job that reads a repository secret, or that holds a write token, on the same machine hands both to that code. The
``ci_secrets_box`` block of ``.hstack.yaml`` declares one machine kept apart, and the only jobs it takes::

    ci_secrets_box:
      runner: ci-secrets-1            # required: the name the runner is registered under
      labels: [self-hosted, Linux, X64, ci-secrets]  # the listener's WHOLE label set (this is the default)
      branch: main                    # the one branch its jobs run on (default main)
      jobs:                           # required: workflow file -> the job ids routed to the box
        nightly-janitor.yml: [janitor]
      secrets: [JANITOR_TOKEN]        # optional: secrets only those jobs may read on a self-hosted runner
      secret_exempt_jobs:             # optional: jobs that read one of them elsewhere, by decision
        map-refresh.yml: [refresh]

Without the block nothing is checked, read or rented. With it, ``check_ci_secrets_box.py`` refuses a workflow that
would let another job reach the box, and the board row ``ci_secrets_box`` grades the registered runner. Nothing here
buys, starts or configures a server, and no secret's value is ever read: only secret NAMES are compared.

    python3 scripts/ci_secrets_box.py show                               what the repository declares
    python3 scripts/ci_secrets_box.py policy --input P --output NEW      cut an enrollment policy to the box's jobs

``policy`` reads the ``workflow-policy.json`` of ``python -m hstack.linux_ci_enrollment`` and keeps the declared jobs
alone, so that the box's job-start fence refuses every other workflow, whatever a branch writes in ``runs-on``.

Exit codes: 0 done (or no block), 2 refused, naming the cause.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

SECTION: Final = "ci_secrets_box"
CONFIG_NAME: Final = ".hstack.yaml"
WORKFLOW_DIR: Final = ".github/workflows"
KEYS: Final = frozenset({"runner", "labels", "branch", "jobs", "secrets", "secret_exempt_jobs"})
DEFAULT_LABELS: Final = ("self-hosted", "Linux", "X64", "ci-secrets")
DEFAULT_BRANCH: Final = "main"
#: The labels GitHub gives a runner by itself: they say what the machine is, never which jobs it is kept for.
GITHUB_LABELS: Final = frozenset({"self-hosted", "linux", "macos", "windows", "x64", "x86", "arm", "arm64"})
#: hstack's pool labels open with this: a pool box takes any member's pull request jobs.
POOL_PREFIX: Final = "pool-"
_LABEL: Final = re.compile(r"[A-Za-z0-9_.-]+")
_BRANCH: Final = re.compile(r"[A-Za-z0-9_./-]+")
_WORKFLOW: Final = re.compile(r"[A-Za-z0-9_.-]+\.ya?ml")
_JOB: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_SECRET: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: One job of one workflow file: ``("nightly-janitor.yml", "janitor")``.
JobKey = tuple[str, str]


class SecretsBoxError(ValueError):
    """The declaration, or a policy cut from it, cannot be used; the message names the file and the key."""


@dataclass(frozen=True)
class SecretsBox:
    """What ``ci_secrets_box`` declares; label and secret names compare without regard to case, as GitHub does."""

    runner: str
    labels: tuple[str, ...]
    label: str  #: the one label of ``labels`` GitHub does not give by itself
    branch: str
    jobs: frozenset[JobKey]
    secrets: frozenset[str]  #: upper case
    secret_exempt_jobs: frozenset[JobKey]

    @property
    def folded(self) -> frozenset[str]:
        return frozenset(label.casefold() for label in self.labels)


def _names(where: str, raw: object, pattern: re.Pattern[str]) -> tuple[str, ...]:
    """A non-empty list of distinct names of one shape."""
    if not isinstance(raw, list) or not raw:
        raise SecretsBoxError(f"{where} must be a non-empty list, got {raw!r}")
    for item in raw:
        if not isinstance(item, str) or not pattern.fullmatch(item):
            raise SecretsBoxError(f"{where}: {item!r} is not a name of the form {pattern.pattern}")
    names = tuple(str(item) for item in raw)
    if len({name.casefold() for name in names}) != len(names):
        raise SecretsBoxError(f"{where} names one entry twice: {list(names)}")
    return names


def _labels(where: str, raw: object) -> tuple[tuple[str, ...], str]:
    """The listener's labels, and the one that is not GitHub's: none would let any job in, two would be a pool."""
    labels = _names(where, raw, _LABEL)
    custom = [label for label in labels if label.casefold() not in GITHUB_LABELS]
    if len(custom) != 1:
        raise SecretsBoxError(f"{where} must hold exactly one label of your own beside GitHub's "
                              f"{sorted(GITHUB_LABELS)}, got {custom}")
    if custom[0].casefold().startswith(POOL_PREFIX):
        raise SecretsBoxError(f"{where}: {custom[0]!r} is a pool label, and pool runners take pull request jobs")
    return labels, custom[0]


def _jobs(where: str, raw: object) -> frozenset[JobKey]:
    if not isinstance(raw, dict) or not raw:
        raise SecretsBoxError(f"{where} must map workflow files to lists of job ids, got {raw!r}")
    found: set[JobKey] = set()
    for workflow, jobs in raw.items():
        if not isinstance(workflow, str) or not _WORKFLOW.fullmatch(workflow):
            raise SecretsBoxError(f"{where}: {workflow!r} is not a file name in {WORKFLOW_DIR}/ (name.yml)")
        found |= {(workflow, job) for job in _names(f"{where}.{workflow}", jobs, _JOB)}
    return frozenset(found)


def _text(where: str, raw: object, pattern: re.Pattern[str]) -> str:
    if not isinstance(raw, str) or not pattern.fullmatch(raw):
        raise SecretsBoxError(f"{where} must be a name of the form {pattern.pattern}, got {raw!r}")
    return raw


def _exempt_jobs(where: str, block: Mapping[object, object], jobs: frozenset[JobKey]) -> frozenset[JobKey]:
    if "secret_exempt_jobs" not in block:
        return frozenset()
    if "secrets" not in block:
        raise SecretsBoxError(f"{where}.secret_exempt_jobs exempts nothing without {where}.secrets")
    exempt = _jobs(f"{where}.secret_exempt_jobs", block["secret_exempt_jobs"])
    if both := sorted(exempt & jobs):
        raise SecretsBoxError(f"{where}: {both} stand in both `jobs` and `secret_exempt_jobs`")
    return exempt


def parse(source: str, raw: Mapping[object, object] | Mapping[str, object]) -> SecretsBox | None:
    """The declaration in the ``.hstack.yaml`` mapping ``raw`` of ``source``; ``None`` without the block."""
    if SECTION not in raw:
        return None
    block, where = raw[SECTION], f"{source}: `{SECTION}`"
    if not isinstance(block, dict):
        raise SecretsBoxError(f"{where} must be a mapping, got {block!r}")
    if unknown := sorted(str(key) for key in block if key not in KEYS):
        raise SecretsBoxError(f"{where} has unknown keys {unknown}; allowed: {sorted(KEYS)}")
    if missing := sorted({"runner", "jobs"} - set(block)):
        raise SecretsBoxError(f"{where} lacks the required keys {missing}")
    labels, label = _labels(f"{where}.labels", block.get("labels", list(DEFAULT_LABELS)))
    jobs = _jobs(f"{where}.jobs", block["jobs"])
    secrets = _names(f"{where}.secrets", block["secrets"], _SECRET) if "secrets" in block else ()
    return SecretsBox(
        runner=_text(f"{where}.runner", block["runner"], _LABEL), labels=labels, label=label,
        branch=_text(f"{where}.branch", block.get("branch", DEFAULT_BRANCH), _BRANCH), jobs=jobs,
        secrets=frozenset(name.upper() for name in secrets), secret_exempt_jobs=_exempt_jobs(where, block, jobs),
    )


def read(path: Path) -> SecretsBox | None:
    """The declaration of the ``.hstack.yaml`` at ``path``; a file that never names the block needs no PyYAML."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise SecretsBoxError(f"{path} does not exist") from None
    if SECTION not in text:
        return None
    import yaml  # noqa: PLC0415 - only a repository that declares the block needs it

    try:
        raw: object = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SecretsBoxError(f"{path} is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise SecretsBoxError(f"{path}: expected a mapping at the top level, got {type(raw).__name__}")
    return parse(str(path), raw)


def _cut_row(workflow: str, jobs: Sequence[str], row: object) -> dict[str, object]:
    """One workflow's enrollment with the declared jobs alone; its digest and every other field are kept."""
    enrolled = row.get("jobs") if isinstance(row, dict) else None
    if not isinstance(row, dict) or not isinstance(enrolled, dict):
        raise SecretsBoxError(f"the enrollment policy does not enroll {WORKFLOW_DIR}/{workflow}")
    if row.get("approved_variants"):
        raise SecretsBoxError(f"the enrollment policy approves other bytes of {WORKFLOW_DIR}/{workflow} too "
                              "(`approved_variants`); the secrets box admits the reviewed file only")
    if row.get("called_jobs"):
        raise SecretsBoxError(f"{WORKFLOW_DIR}/{workflow} calls reusable workflows (`called_jobs` of its enrollment); "
                              "the secrets box admits its own jobs' bytes only")
    if missing := [job for job in jobs if job not in enrolled]:
        raise SecretsBoxError(f"the enrollment policy enrolls {WORKFLOW_DIR}/{workflow} without its jobs {missing}")
    return {**row, "jobs": {job: enrolled[job] for job in jobs}}


def cut_policy(policy: Mapping[str, object], box: SecretsBox) -> dict[str, object]:
    """``policy`` cut to the box's own jobs, so that the box's job-start fence refuses every other one.

    A declared workflow that calls a reusable one is refused: the called jobs would run another file's bytes there.
    """
    workflows = policy.get("workflows")
    if policy.get("version") != 1 or not isinstance(workflows, dict):
        raise SecretsBoxError("the enrollment policy is not a version-1 policy with a `workflows` mapping")
    called = policy.get("called_jobs", {})
    if not isinstance(called, dict):
        raise SecretsBoxError(f"the enrollment policy's `called_jobs` must be a mapping, got {called!r}")
    files = sorted({workflow for workflow, _job in box.jobs})
    if callers := [name for name in files if called.get(name)]:
        raise SecretsBoxError(f"{callers} call reusable workflows; the secrets box admits its own jobs' bytes only")
    kept = {f"{WORKFLOW_DIR}/{name}": _cut_row(name, sorted(job for file, job in box.jobs if file == name),
                                               workflows.get(f"{WORKFLOW_DIR}/{name}")) for name in files}
    return {**{key: value for key, value in policy.items() if key != "called_jobs"}, "workflows": kept}


def _write_new(output: Path, text: str) -> None:
    """``text`` at ``output`` whole or not at all; a file already there, or made meanwhile, is never replaced."""
    partial = output.with_name(f".{output.name}.{os.getpid()}.partial")
    try:
        partial.write_text(text, encoding="utf-8")
        os.link(partial, output)
    except FileExistsError:
        raise SecretsBoxError(f"{output} exists; the cut policy is written to a new file only") from None
    except OSError as exc:
        raise SecretsBoxError(f"cannot write the cut policy {output}: {exc}") from exc
    finally:
        partial.unlink(missing_ok=True)


def _write_policy(source: Path, output: Path, box: SecretsBox) -> None:
    try:
        policy: object = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SecretsBoxError(f"cannot read the enrollment policy {source}: {exc}") from exc
    if not isinstance(policy, dict):
        raise SecretsBoxError(f"{source}: expected a JSON object, got {type(policy).__name__}")
    cut = cut_policy(policy, box)
    _write_new(output, json.dumps(cut, indent=2, sort_keys=True) + "\n")
    print(f"{SECTION}: {len(box.jobs)} job(s) kept in {output}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=Path(CONFIG_NAME), help=f"default: ./{CONFIG_NAME}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("show", help="print what the repository declares")
    policy = commands.add_parser("policy", help="cut an enrollment policy to the box's jobs")
    policy.add_argument("--input", type=Path, required=True)
    policy.add_argument("--output", type=Path, required=True)
    return parser


def describe(box: SecretsBox) -> str:
    jobs = ", ".join(f"{workflow}:{job}" for workflow, job in sorted(box.jobs))
    return f"runner {box.runner}, labels {list(box.labels)}, branch {box.branch}, {len(box.jobs)} job(s): {jobs}"


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        box = read(args.config)
        if box is None:
            print(f"{SECTION}: {args.config} declares no secrets box")
            return 0
        if args.command == "policy":
            _write_policy(args.input, args.output, box)
        else:
            print(f"{SECTION}: {describe(box)}")
        return 0
    except SecretsBoxError as exc:
        print(f"{SECTION}: REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
