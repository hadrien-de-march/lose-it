#!/usr/bin/env python3
"""The rules of ``check_ci_secrets_box.py``: which jobs can reach the secrets box, and what a job it takes must be.

GitHub gives a job to a runner that carries EVERY label of its ``runs-on``, so ``[self-hosted, Linux, X64]`` reaches
the box as surely as the box's own label does. A job can reach it unless one of its labels is proven absent from the
box. A label built by an expression is resolved as ``check_runner_targets.py`` does (a whole static matrix value, the
managed ``select-runner`` forms, a literal prefix); any other one proves nothing, and the job is refused unless
another of its labels keeps it off the box.

Imported by its sibling from the same directory.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_runner_targets import (  # noqa: E402
    MATRIX_VALUE,
    CheckError,
    UnresolvedMatrix,
    matrix_path,
    matrix_values,
    read_yaml,
    runs_on_labels,
    workflow_jobs,
)
from check_runner_targets_expr import (  # noqa: E402
    UnreadableLiteral,
    prefixed,
    select_runner_labels,
    select_runner_problem,
)
from ci_secrets_box import SECTION, SecretsBox  # noqa: E402

#: Events whose run executes, or is started for, a pull request's code; ``merge_group`` runs it merged, and a
#: ``workflow_call`` runs under its caller's event, a pull request's included.
PR_EVENTS = frozenset({"pull_request", "pull_request_target", "pull_request_review", "pull_request_review_comment",
                       "merge_group", "workflow_call"})
#: ``ubuntu-latest``, ``ubuntu-24.04-arm``, ``macos-15-xlarge``; ``ubuntu-shard`` is some self-hosted runner's label.
HOSTED_IMAGE = re.compile(r"(?:ubuntu|windows|macos)-(?:latest|slim|\d+(?:\.\d+)?)(?:-[a-z0-9.]+)*", re.IGNORECASE)
#: Expressions of a checkout that name the repository itself or, on the box's branch, that branch's own commit.
_OWN_SOURCE = frozenset({"github.repository", "github.ref", "github.ref_name", "github.sha", "github.workflow_sha",
                         "github.event.repository.default_branch"})
#: One expression; ``}}`` inside a quoted string does not end it, as Actions reads it.
_EXPRESSION = re.compile(r"\$\{\{((?:'[^']*'|[^'])*?)\}\}", re.DOTALL)
#: A text that is ONE expression from its first character to its last.
_WHOLE_EXPRESSION = re.compile(r"\$\{\{((?:(?!\}\}).)*)\}\}", re.DOTALL)
#: A docker or sudo COMMAND (a word where a command starts, or after a shell keyword or an assignment there), not the
#: word inside prose.
_PRIVILEGED = re.compile(r"(?:^|[;&|(`]|\$\()\s*(?:(?:if|then|elif|else|do|while|until|time|exec|env|!|\{"
                         r"|[A-Za-z_][A-Za-z0-9_]*=\S*)\s+)*(docker|sudo)\b", re.MULTILINE)
#: ``gh pr checkout``, a pull ref, or a git command on the head an event names (``workflow_run.head_sha``).
_PR_SOURCE = re.compile(r"\bgh\s+pr\s+checkout\b|\brefs/pull/|\bpull/[^\s/]+/(?:head|merge)\b"
                        r"|\bgit\b[^\n]*\$\{\{[^}\n]*\b(?:head_ref|head_sha|head_branch|pull_request)\b")
#: ``secrets.NAME`` or ``secrets['NAME']``; the bare context (``toJSON(secrets)``, a computed index) reads them all.
_SECRET_NAME = re.compile(r"\bsecrets\s*(?:\.\s*([A-Za-z_][A-Za-z0-9_]*)|\[\s*'([^']*)'\s*\])", re.IGNORECASE)
#: Read from left to right: a quoted text (``'refs/heads/ci-secrets'``) names no context, a named secret keeps the
#: quotes of its own index, and any other ``secrets`` is the bare context.
_SECRET_TOKEN = re.compile(rf"'[^']*'|{_SECRET_NAME.pattern}|(\bsecrets\b)", re.IGNORECASE)
#: A job that calls a reusable workflow of this repository, as ``hstack.linux_ci_enrollment`` reads it.
_LOCAL_CALL = re.compile(r"\./\.github/workflows/([A-Za-z0-9_.-]+\.ya?ml)")
Job = dict[object, object]


@dataclass(frozen=True)
class Workflow:
    """One parsed workflow file of the revision judged."""

    path: str
    body: Job
    jobs: dict[object, Job]

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


def read_workflow(text: str, path: str, source: str) -> Workflow:
    body = read_yaml(text, source, workflow=True)
    jobs = workflow_jobs(body, source)
    return Workflow(path, cast(Job, body), jobs)


def _options(label: str, job: Job, jobs: dict[object, Job], box: SecretsBox) -> list[frozenset[str]] | None:
    """The label sets one ``runs-on`` entry can become, in lower case; ``None`` when nothing proves which."""
    text = label.strip()
    if "${{" not in text:
        return [frozenset({text.casefold()})]
    selector = MATRIX_VALUE.fullmatch(text)
    try:
        values = matrix_values(job, matrix_path(selector)) if selector else select_runner_labels(text)
    except (UnresolvedMatrix, UnreadableLiteral):  # why: ``None`` is the unproven label, which the callers refuse
        return None
    if selector is None and values is None:
        return _prefixed_options(text, box)
    if selector is None and select_runner_problem(jobs, job) is not None:
        return None
    # The managed selector itself emits a hosted image or ``ci_self_hosted_runner_labels``, judged with the knobs.
    hosted = [] if selector else [frozenset({"ubuntu-latest"})]
    return hosted + [_folded(value) for value in cast(list[object], values)]


def _folded(value: object) -> frozenset[str]:
    items = cast(list[object], value) if isinstance(value, list) else [value]
    return frozenset(str(item).strip().casefold() for item in items)


def _prefixed_options(text: str, box: SecretsBox) -> list[frozenset[str]] | None:
    """``shard-${{ x }}``: one label opening with ``shard-``, so off the box unless a label of the box opens so."""
    prefix = text.split("${{", 1)[0].casefold()
    if not prefixed(text) or any(label.startswith(prefix) for label in box.folded):
        return None
    return [frozenset({text.casefold()})]


def _where(workflow: Workflow, job_id: object) -> str:
    return f"{workflow.path}: job `{job_id}`"


def reach_problem(workflow: Workflow, job_id: object, box: SecretsBox) -> str | None:
    """Why ``job_id`` can be given to ``box``, or ``None`` when one of its labels keeps it away (or it has none)."""
    job = workflow.jobs[job_id]
    if "runs-on" not in job:
        return None  # a ``uses:`` job: the called file's own jobs ask for the runners
    runs_on = job["runs-on"]
    labels = runs_on_labels(runs_on, f"{_where(workflow, job_id)} runs-on {runs_on!r}")
    if not labels:
        return f"it names a runner group and no label ({runs_on!r}), so any runner of the group may take it"
    options = [_options(label, job, workflow.jobs, box) for label in labels]
    if any(option is not None and not any(labels_ <= box.folded for labels_ in option) for option in options):
        return None
    if None in options:
        return f"its runs-on {runs_on!r} holds an expression this check cannot resolve and no other label keeps it off"
    return f"its runs-on {runs_on!r} matches the labels {list(box.labels)}"


def triggers(workflow: Workflow) -> frozenset[str]:
    on = workflow.body.get("on")
    if isinstance(on, str):
        return frozenset({on})
    if isinstance(on, (list, dict)) and on:
        return frozenset(str(event) for event in on)
    raise CheckError(f"{workflow.path}: `on` must name the events that start the workflow, got {on!r}")


def _guarded(condition: object, box: SecretsBox) -> bool:
    """Whether a job's ``if`` holds only on the box's branch: the guard alone, or first and joined by ``&&`` only.

    With braces, any character outside them makes GitHub read a non-empty text, which is always true: the newline a
    block scalar (``if: |``) ends with is enough. So the braces must enclose the whole condition.
    """
    text = str(condition)
    if "${{" in text or "}}" in text:
        whole = _WHOLE_EXPRESSION.fullmatch(text)
        if whole is None:
            return False
        text = whole.group(1)
    text = " ".join(text.split())
    guard = guard_of(box)
    return text == guard or (text.startswith(f"{guard} && ") and "||" not in text and "${{" not in text)


def guard_of(box: SecretsBox) -> str:
    return f"github.ref == 'refs/heads/{box.branch}'"


def _steps(job: Job) -> list[Job]:
    steps = job.get("steps")
    return [step for step in cast(list[object], steps) if isinstance(step, dict)] if isinstance(steps, list) else []


def _checkout_problem(step: Job) -> str | None:
    """A checkout of anything but this repository at the commit the box's branch runs from, or of a literal ref."""
    inputs = step.get("with")
    if not str(step.get("uses", "")).casefold().startswith("actions/checkout@") or not isinstance(inputs, dict):
        return None
    for key in ("repository", "ref"):
        value = str(inputs.get(key) or "")
        foreign = [found.strip() for found in _EXPRESSION.findall(value) if found.strip() not in _OWN_SOURCE]
        if foreign or _PR_SOURCE.search(value):
            return f"checks out `{key}: {value}`, which can name a pull request's code"
    return None


def _step_problems(job: Job) -> Iterator[str]:
    for step in _steps(job):
        run = str(step.get("run") or "")
        if (command := _PRIVILEGED.search(run)) is not None:
            yield f"runs `{command.group(1)}`: the box's runner user has neither docker nor sudo"
        if _PR_SOURCE.search(run):
            yield "fetches a pull request's code in a `run` step"
        if str(step.get("uses", "")).startswith("docker://"):
            yield "uses a docker action: the box has no docker"
        if (problem := _checkout_problem(step)) is not None:
            yield problem


def _declared_problems(workflow: Workflow, job: Job, box: SecretsBox) -> Iterator[str]:
    if events := sorted(triggers(workflow) & PR_EVENTS):
        yield f"its workflow starts on {events}, which runs pull request code: keep the job in a workflow of its own"
    if "uses" in job:
        yield "calls a reusable workflow, whose jobs would run another file's steps: write its steps in place"
    else:
        labels = runs_on_labels(job.get("runs-on"), f"{workflow.path}: runs-on {job.get('runs-on')!r}")
        if sorted(label.casefold() for label in labels) != sorted(box.folded):
            yield f"its runs-on {job.get('runs-on')!r} is not exactly the box's {list(box.labels)}"
    if not _guarded(job.get("if"), box):
        yield (f"its `if` is {job.get('if')!r}: it must be `{guard_of(box)}`, alone or first and joined by `&&`, or "
               "a run started on another branch gives that branch's files to the box")
    if carried := [key for key in ("container", "services") if key in job]:
        yield f"asks for {carried}: the box has no docker"
    yield from _step_problems(job)


def _enrolled(workflow: Workflow, job: Job) -> bool:
    """Whether the enrollment takes ``job`` for one a self-hosted Linux runner may run: any but a macOS or Windows job
    or one on hosted images alone. It resolves no expression, so ``${{ matrix.os }}`` counts whatever its values are,
    and it refuses a ``runs-on`` mapping (a runner group)."""
    if "runs-on" not in job:
        return False
    labels = runs_on_labels(job["runs-on"], f"{workflow.path}: runs-on {job['runs-on']!r}")
    if isinstance(job["runs-on"], dict) or any("${{" in label for label in labels):
        return True
    return not ({"macos", "windows"} & {label.casefold() for label in labels}
                or all(HOSTED_IMAGE.fullmatch(label) for label in labels))


def _caller_findings(workflow: Workflow, by_name: dict[str, Workflow], box: SecretsBox) -> Iterator[str]:
    """The other jobs of a declared workflow that make ``ci_secrets_box.py policy`` refuse all of it: GitHub shows a
    called job to the box's fence under the caller's name, so the cut policy admits no workflow that calls one.

    One level is read, as the enrollment does; a declared workflow that is itself called is refused by its trigger.
    """
    for job_id, job in workflow.jobs.items():
        call = _LOCAL_CALL.fullmatch(str(job.get("uses", "")))
        called = by_name.get(call.group(1)) if call else None
        if called is None or (workflow.name, str(job_id)) in box.jobs:
            continue
        if enrolled := [str(name) for name, inner in called.jobs.items() if _enrolled(called, inner)]:
            yield (f"{_where(workflow, job_id)} calls {called.path}, whose jobs {enrolled} may take a self-hosted "
                   "Linux runner: the box's policy cannot be cut from such a workflow, so keep the box's jobs in one "
                   "of their own")


def declared_findings(workflows: Sequence[Workflow], box: SecretsBox) -> list[str]:
    """What is wrong with the jobs the box is declared to take; a job that does not exist is named too."""
    by_name = {workflow.name: workflow for workflow in workflows}
    findings: list[str] = []
    for name, job_id in sorted(box.jobs):
        workflow = by_name.get(name)
        if workflow is None or job_id not in workflow.jobs:
            findings.append(f"{SECTION}.jobs names {name}:{job_id}, which does not exist: correct or remove the entry")
            continue
        problems = _declared_problems(workflow, workflow.jobs[job_id], box)
        findings += [f"{_where(workflow, job_id)}: {problem}" for problem in problems]
    for name in sorted({name for name, _job in box.jobs} & by_name.keys()):
        findings += _caller_findings(by_name[name], by_name, box)
    return findings


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in cast(dict[object, object], value).items():
            yield from (*_strings(key), *_strings(item))
    elif isinstance(value, list):
        for item in cast(list[object], value):
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


def secrets_read(value: object, wanted: frozenset[str]) -> set[str]:
    """The ``wanted`` secrets an expression inside ``value`` reads; all of them when it reads the whole context."""
    found: set[str] = set()
    for text in _strings(value):
        for expression in _EXPRESSION.findall(text):
            for dotted, indexed, context in _SECRET_TOKEN.findall(expression):
                if context:
                    return set(wanted)
                found.add((dotted or indexed).upper())
    return found & wanted


def _job_reads(workflow: Workflow, job: Job, box: SecretsBox) -> set[str]:
    """What the job reads, its workflow's ``env`` included. A LOCAL called workflow is judged as its own file, so
    ``secrets: inherit`` counts only towards one this repository does not hold."""
    uses = str(job.get("uses", ""))
    if job.get("secrets") == "inherit" and uses and not uses.startswith("./"):
        return set(box.secrets)
    # ``if`` is an expression with or without its braces.
    condition = f"${{{{ {job.get('if', '')} }}}}"
    return secrets_read([job, workflow.body.get("env"), condition], box.secrets)


def _hosted(workflow: Workflow, job: Job, box: SecretsBox) -> bool:
    """Whether every label is a GitHub-hosted image: a fresh machine per job, which no pull request job shares. A
    runner group may hold self-hosted runners under any label, so a job that names one is not proven hosted."""
    if "runs-on" not in job or (isinstance(job["runs-on"], dict) and "group" in job["runs-on"]):
        return False
    labels = runs_on_labels(job["runs-on"], f"{workflow.path}: runs-on {job['runs-on']!r}")
    options = [_options(label, job, workflow.jobs, box) for label in labels]
    return bool(options) and all(
        option is not None and all(HOSTED_IMAGE.fullmatch(label) for labels_ in option for label in labels_)
        and "select-runner" not in text for option, text in zip(options, labels, strict=True))


def secret_findings(workflows: Sequence[Workflow], box: SecretsBox) -> list[str]:
    """The jobs that read one of ``box.secrets`` on a self-hosted runner other than the box."""
    findings: list[str] = []
    for workflow in workflows if box.secrets else ():
        for job_id, job in workflow.jobs.items():
            if (workflow.name, str(job_id)) in box.jobs | box.secret_exempt_jobs:
                continue
            read = sorted(_job_reads(workflow, job, box))
            if read and not _hosted(workflow, job, box):
                findings.append(f"{_where(workflow, job_id)} reads {read} off the secrets box: route it there and add "
                                f"it to {SECTION}.jobs, or name it in {SECTION}.secret_exempt_jobs")
    return findings
