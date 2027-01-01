"""``consumer_size_check/<name>``: do the size limits hold in this repository, and is its main free of open violations?

Founders' decision, 25 December 2026: files, functions, classes and tables may not be too long in any repository. The
limits hold where four things stand on the consumer's ``origin/main``, read by git from its local checkout:

* PUSH: the pre-push hook runs ``size_push_gate.py``;
* MERGE: ``guarded-gh-pr-merge.sh`` runs ``size_merge_gate.py``;
  in both, a gate that is only named, or put into a variable that no ``python`` line runs, does not count;
* PULL REQUESTS: a step of a workflow started by ``pull_request`` calls ``check_function_size_cap.py`` on the change. A
  comment, a list of file names and a ``--full-tree`` call do not count: a repository with its own ``ci.yml`` can lack
  the call;
* MAIN: ``main-size-limits.yml`` is there, and its newest ended run on main is green (one GitHub read; two more
  when it is not green).

FAIL names the repository and what is missing, or the run that found an open violation. A run that is not green
and names no violation (``size_main_check.py`` exit 2, a cancelled or broken run) did not judge main: UNKNOWN. So is
a read that failed.
"""

from __future__ import annotations

import re
from typing import NamedTuple

import yaml

from check_platform import consumer_census as census
from check_platform.config import Consumer
from check_platform.consumer_census import NotMeasurable, Source
from check_platform.consumers import NOT_ADOPTED_ACTION, checkout_path, fetched_age, graded
from check_platform.context import TTL_LIVE_SECONDS, Context, guarded
from check_platform.owner_reader import owner_json, owner_runner
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "consumers"
PLACE = 20
ROW = "consumer_size_check"
TARGET = "the size check runs at the push, the merge, on pull requests and on main, and main has no open size violation"
CHECK = "check_function_size_cap.py"
MAIN_WORKFLOW = "main-size-limits.yml"
#: The name of its job, and the words of ``size_main_check.py`` that only an open violation has.
MAIN_JOB = "Main size limits"
OPEN_VIOLATION = "size violation(s) open on"
WORKFLOWS = ".github/workflows/"
#: What may stand before a program: keywords, assignments, launchers.
_BEFORE = r"(?:(?:if|then|elif|else|do|while|until|!|\{|exec|time|env|\w+=\S*)[ \t]+)*"
#: What may stand before that on its line. A quoted text is passed over whole: a separator in it starts no command, only
#: ``$(`` between double quotes does.
_DOUBLE = r'"(?:[^"\\\n]|\\.)*'
_PASSED = rf"""(?:[^#'"\\\n]|\\.|'[^'\n]*'|{_DOUBLE}")*"""
#: A command that runs the check on the change: Python where a command starts, by its name or its path. Not a comment,
#: not a command that prints the call, not a list of names, not the whole tree.
CALL = re.compile(rf"^(?:{_PASSED}(?:[;&|(]|{_DOUBLE}\$\())?[ \t]*{_BEFORE}[\"']?(?:[^\s;&|#]*/)?python[^\s/]*\s+\S*{re.escape(CHECK)}"
                  r"(?!(?:[^\n;&|]|(?<=[<>])&)*--full-tree)", re.MULTILINE)
#: In a shell script: a variable gets a value; a function begins or ends; Python starts a file, named or in a variable.
ASSIGNED = re.compile(r"^\s*(?:(?:local|readonly|export)\s+)?(?P<name>\w+)=(?P<value>.*)$")
FUNCTION_EDGE = re.compile(r"^\s*(?:function\s+)?[\w-]+\s*\(\)|^\}")
STARTED = re.compile(r"^\s*(?:if\s+)?(?:!\s+)?(?:exec\s+)?python\S*\s+[\"']?"
                     r"(?:\$\{?(?P<name>\w+)\}?(?=[\"'\s]|$)|(?P<path>[^\s\"'#]+))")
#: Where the push and the merge call their gate: (the caller, the gate beside the other scripts, what is missing).
DOORS = (
    (".safety-hooks/bin/pre-push", "size_push_gate.py", "the push (the pre-push hook does not run size_push_gate.py)"),
    ("scripts/guarded-gh-pr-merge.sh", "size_merge_gate.py",
     "the merge (guarded-gh-pr-merge.sh does not run size_merge_gate.py)"),
)


def _joined(script: str) -> str:
    """``script`` with each command that goes on after a backslash on one line, joined as a shell does: by nothing."""
    return script.replace("\\\n", "")


def runs_gate(script: str, gate: str) -> bool:
    """Does a line of this shell script start ``gate`` with Python, by its path or by a variable that holds it there?
    A variable counts until it gets another value, and no further than its function: many use the same name."""
    held: set[str] = set()
    for line in _joined(script).splitlines():
        if FUNCTION_EDGE.match(line):
            held.clear()
        if given := ASSIGNED.match(line):
            held.discard(given["name"])
            if given["value"].rstrip().rstrip("\"'").rsplit("/", 1)[-1] == gate:
                held.add(given["name"])
        elif ran := STARTED.match(line):
            if ran["name"] in held or (ran["path"] or "").rsplit("/", 1)[-1] == gate:
                return True
    return False


def _list_of(found: object, key: str) -> list[object]:
    inner = found.get(key) if isinstance(found, dict) else None
    return list(inner.values()) if isinstance(inner, dict) else inner if isinstance(inner, list) else []


def pull_request_commands(path: str, text: str) -> str:
    """What the steps of a workflow started by ``pull_request`` run, one command a line; "" for any other workflow."""
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as error:
        said = " ".join(str(error).split())
        raise MeasureError(f"git show origin/main:{path}", f"{path} is no readable YAML: {said}") from error
    # YAML reads the bare word ``on`` as true.
    started = (document.get(True) or document.get("on")) if isinstance(document, dict) else None
    if started != "pull_request" and not (isinstance(started, (list, dict)) and "pull_request" in started):
        return ""
    steps = [step for job in _list_of(document, "jobs") for step in _list_of(job, "steps")]
    return "\n".join(_joined(str(step.get("run") or "")) for step in steps if isinstance(step, dict))


def missing(source: Source) -> list[str]:
    """What this repository lacks, in words; empty when the check is called everywhere."""
    listed = census.git_text(source.root, "ls-tree", "-r", "--name-only", source.sha, "--", WORKFLOWS, "scripts/",
                             ".safety-hooks/")
    files = set(listed.splitlines())

    def text(path: str) -> str:
        return census.git_text(source.root, "show", f"{source.sha}:{path}") if path in files else ""

    lacks = [words for caller, gate, words in DOORS
             if f"scripts/{gate}" not in files or not runs_gate(text(caller), gate)]
    paths = [path for path in sorted(files) if path.startswith(WORKFLOWS) and path.endswith((".yml", ".yaml"))]
    naming = ((path, said) for path in paths if CHECK in (said := text(path)))
    commands = [pull_request_commands(path, said) for path, said in naming]  # all of them: one may be unreadable
    if not any(CALL.search(one) for one in commands):
        lacks.append(f"pull requests (no workflow of a pull request calls {CHECK})")
    if WORKFLOWS + MAIN_WORKFLOW not in files:
        lacks.append(f"main (no {WORKFLOWS}{MAIN_WORKFLOW})")
    return lacks


class MainState(NamedTuple):
    status: Status
    said: str
    action: str = ""
    evidence: tuple[str, ...] = ()


def _list(ctx: Context, repo: str, path: str, jq: str) -> list[object]:
    full = f"repos/{repo}/{path}"
    found = owner_json(ctx, full, jq=jq, ttl=TTL_LIVE_SECONDS, runner=owner_runner(ctx.repo.split("/", 1)[0], repo))
    if not isinstance(found, list):
        raise MeasureError(f"gh api {full}", f"expected a list, got {found!r:.200}")
    return found


def _errors(ctx: Context, repo: str, run_id: str) -> tuple[str, ...]:
    """The error lines of the size job of a run: they tell an open violation from a main that was not judged."""
    jobs = _list(ctx, repo, f"actions/runs/{run_id}/jobs", f'[.jobs[] | select(.name == "{MAIN_JOB}") | .id]')
    if not jobs:
        raise MeasureError(f"gh api repos/{repo}/actions/runs/{run_id}/jobs", f"the run has no job {MAIN_JOB!r}")
    return tuple(str(line) for line in _list(ctx, repo, f"check-runs/{jobs[0]}/annotations?per_page=100",
                                             '[.[] | select(.annotation_level == "failure") | .message]'))


def main_state(ctx: Context, repo: str) -> MainState:
    """What the newest ended run of ``main-size-limits.yml`` on main says."""
    runs = _list(ctx, repo, f"actions/workflows/{MAIN_WORKFLOW}/runs?branch=main&status=completed&per_page=1",
                 "[.workflow_runs[] | {id, conclusion, head_sha, html_url}]")
    if not runs:
        return MainState(Status.WARN, f"{MAIN_WORKFLOW} has not run on main yet", f"run {MAIN_WORKFLOW} once on main")
    run = runs[0]
    if not isinstance(run, dict):
        raise MeasureError(f"the runs of {MAIN_WORKFLOW} of {repo}", f"expected a run, got {run!r:.200}")
    run_id, conclusion, sha, url = (str(run.get(key) or "") for key in ("id", "conclusion", "head_sha", "html_url"))
    if conclusion == "success":
        return MainState(Status.PASS, f"main is free of open size violations at {sha[:9]}")
    lines = _errors(ctx, repo, run_id)
    if any(OPEN_VIOLATION in line for line in lines):
        return MainState(Status.FAIL, f"main has an open size violation at {sha[:9]} ({url})",
                         f"split what the newest run of {MAIN_WORKFLOW} names", lines)
    return MainState(Status.UNKNOWN, f"main was not judged at {sha[:9]}: the run ended with "
                     f"{conclusion or 'no answer'} and names no open size violation ({url})",
                     f"repair what the newest run of {MAIN_WORKFLOW} reports, then run it again", lines)


def _build(ctx: Context, consumer: Consumer, name: str) -> Row:
    row_id = f"{ROW}/{name}"
    if not consumer.adopted:
        raise NotMeasurable(f"{consumer.repo} has not adopted hstack yet (`adopted: false`)", NOT_ADOPTED_ACTION)
    root = checkout_path(consumer, ctx.home)
    source = Source(root, census.resolve(root, "origin/main"))
    basis = f"{source.sha[:9]} read by git, {fetched_age(root, ctx.now.timestamp())}"
    lacks = missing(source)
    if lacks:
        value = f"{name} is not checked at {'; '.join(lacks)} ({basis})"
        return Row(row_id, SECTION, Status.FAIL, value[:VALUE_CHARS], TARGET, tuple(lacks),
                   f"sync {name} to an hstack release with the size limits, and add the call of scripts/{CHECK} to its "
                   "own ci.yml if it keeps one")
    main = main_state(ctx, consumer.repo)
    value = f"{name} is checked at the push, the merge and on pull requests; {main.said} ({basis})"
    return Row(row_id, SECTION, main.status, value[:VALUE_CHARS], TARGET, main.evidence, main.action)


def size_rows(ctx: Context, consumer: Consumer) -> list[Row]:
    """The one row of ``consumer``."""
    name = consumer.repo.rsplit("/", 1)[-1]
    row_id = f"{ROW}/{name}"
    return list(guarded(row_id, SECTION, TARGET, graded(row_id, TARGET, lambda: _build(ctx, consumer, name))))


def collect(ctx: Context) -> list[Row]:
    """One row per listed consumer; a board that lists none, every one but hstack's, has no such row."""
    return [row for consumer in ctx.board.consumers for row in size_rows(ctx, consumer)]
