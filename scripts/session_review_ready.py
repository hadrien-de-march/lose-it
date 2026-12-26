#!/usr/bin/env python3
"""What a repository still lacks before a session review can count in it (docs/session-review.md).

    python3 scripts/session_review_ready.py [folder]

A repository that switches ``review.session`` on without its stop hook, agent file, review script, job rights or test
workflow writes reviews that nobody reads. This names each missing piece. It reads the checkout only: no network, and
it cannot see whether a session that is already open has loaded the agent type.

Exit codes: 0 nothing is missing; 1 the pieces printed, one to a line.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fast_platform_rule import enabled  # noqa: E402
from session_review_policy import load_settings  # noqa: E402

#: As in session_review_check_tests.py, not imported from it: a repository may keep its own copy of that file.
OWN_ROUTE, WORKFLOW, REMOTE_WORKFLOW = "scripts/remote-tests.sh", "deploy-candidate.yml", "agent-pytest.yml"
RECORDER_JOB, ONE_JOB = "agent pytest (trusted recorder)", "agent pytest"
CONFIG, LOADER, HOOK = ".hstack.yaml", "scripts/agent-review-session.sh", "subagent_stop_wait.py"
AGENT, SETTINGS = ".claude/agents/session-reviewer.md", ".claude/settings.json"
#: A file, and a text without which it is an older copy that knows nothing of session reviews.
HOLDS = ((AGENT, "session-reviewer"), ("scripts/agent-review-prompt.md", ""), (LOADER, "SESSION_REVIEW_MODULES"),
         (f"scripts/{HOOK}", "session_review"), ("scripts/pr-push.sh", "push-ready"))
REVIEW_SCRIPTS, REVIEW_CALL = (".github/agent-review.sh", "scripts/agent-review.sh"), "session_review_step finish"
JOB = "agent-review"
RIGHTS = {"actions": ("read", "write"), "contents": ("read", "write"), "pull-requests": ("write",),
          "statuses": ("write",)}


def _text(root: Path, name: str) -> str:
    path = root / name
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def own_route(root: Path) -> bool:
    """Whether this repository tests a commit with ``remote-tests.sh``; the others use ``gated-pytest.sh --remote``."""
    return (root / OWN_ROUTE).is_file()


def _files(root: Path) -> Iterator[str]:
    for name, needle in HOLDS:
        text = _text(root, name)
        if not text:
            yield f"{name} is not there"
        elif needle not in text:
            yield f"{name} is an older copy: it does not hold `{needle}`"
    listed = re.search(r"SESSION_REVIEW_MODULES=\(([^)]*)\)", _text(root, LOADER))
    for module in listed[1].split() if listed else ():
        if not (root / f"scripts/{module}.py").is_file():
            yield f"scripts/{module}.py is not there"
    name = next((name for name in REVIEW_SCRIPTS if _text(root, name)), "")  # the workflow takes the first one, too
    if not name:
        yield f"none of {', '.join(REVIEW_SCRIPTS)} is there"
    elif REVIEW_CALL not in _text(root, name):
        yield f"{name} never reads a session review: it does not hold `{REVIEW_CALL}`"


def _hook(root: Path) -> Iterator[str]:
    try:
        entries = json.loads(_text(root, SETTINGS) or "{}")["hooks"]["SubagentStop"]
        found = HOOK in json.dumps(entries)
    except (ValueError, KeyError, TypeError):
        found = False
    if not found:
        yield f"{SETTINGS} has no SubagentStop hook that runs {HOOK}: no evidence would be sent"


def _loader_mode(text: str) -> str:
    """The mode as the review job's loader reads it: by its place in the lines, before any Python is there."""
    review = session = False
    mode = ""
    for line in text.split("\n"):
        if re.match(r"[^ #]", line):
            review, session = line.split()[0] == "review:", False
        elif review and re.match(r"  [^ #]", line):
            session = line.split()[0] == "session:"
        elif session and line.startswith("    mode:"):
            mode = (line.split() + [""])[1].strip("\"'")
    return mode or "off"


def _setting(root: Path) -> Iterator[str]:
    text = _text(root, CONFIG)
    try:
        mode = load_settings(text, CONFIG).mode if text else "off"
        enabled(text, CONFIG)
    except ValueError as error:
        yield str(error)
        return
    if _loader_mode(text) != mode:
        yield (f"{CONFIG} says mode {mode} and the review job reads {_loader_mode(text)}: write `review:`, `session:` "
               "and `mode:` on their own lines, with 0, 2 and 4 spaces before them")


def _mains_rule(text: str) -> Iterator[str]:
    """What is wrong with main's ``fast_platform``. Its ``review.session`` is read, and refused, by `settings_at`."""
    try:
        enabled(text, f"main's {CONFIG}")
    except ValueError as error:
        yield str(error)


def _jobs(root: Path, name: str) -> Mapping[str, Mapping[str, object]]:
    import yaml
    document = yaml.safe_load(_text(root, f".github/workflows/{name}")) or {}
    top = document.get("permissions")
    return {key: {"permissions": top, **job} for key, job in (document.get("jobs") or {}).items()}


def _rights(root: Path) -> Iterator[str]:
    found = False
    for path in sorted((root / ".github/workflows").glob("*.y*ml")):
        job = _jobs(root, path.name).get(JOB)
        if job is None or "agent-review.sh" not in path.read_text(encoding="utf-8"):
            continue
        found, rights = True, job.get("permissions")
        if rights == "write-all":
            continue
        given = rights if isinstance(rights, dict) else {}
        lacks = [f"{name}: {allowed[0]}" for name, allowed in RIGHTS.items() if given.get(name) not in allowed]
        if lacks:
            yield f"the job {JOB} of {path.name} has no `{'`, `'.join(lacks)}`"
    if not found:
        yield f"no workflow has a job `{JOB}` that runs agent-review.sh"


def _tests_can_wait(text: str) -> bool:
    """Whether a change can wait for its tests at all where *text* is the setting: not under ``fast_platform`` with an
    empty ``tests_first_paths``. A setting that cannot be read asks for the tests; the caller names its error."""
    try:
        return not enabled(text, CONFIG) or load_settings(text, CONFIG).tests_first_paths != ()
    except ValueError:  # why: `_setting` or `_mains_rule` names it in the same answer; the tests stay asked for
        return True


def _tests(root: Path, setting: str) -> Iterator[str]:
    if not _tests_can_wait(setting):
        return
    if own_route(root):
        if not _text(root, f".github/workflows/{WORKFLOW}"):
            yield f".github/workflows/{WORKFLOW} is not there: no test run can count"
        return
    if not _text(root, "scripts/gated-pytest.sh"):
        yield "scripts/gated-pytest.sh is not there: no test run can be started"
    jobs = {str(job.get("name")): job for job in _jobs(root, REMOTE_WORKFLOW).values()}
    if RECORDER_JOB not in jobs and ONE_JOB not in jobs:
        yield f".github/workflows/{REMOTE_WORKFLOW} has no job `{RECORDER_JOB}`: no test run can count"
    elif re.sub(r"[${} ]", "", str(jobs.get(RECORDER_JOB, {}).get("if", ""))).lower() == "false":
        yield (f"the recorder of {REMOTE_WORKFLOW} is switched off, since it shares its runners with the tested job: "
               "set `agent_pytest.recorder_runner_labels` to another class of runner")


def missing_pieces(root: Path, main_setting: str | None = None) -> list[str]:
    """Everything the checkout at *root* lacks, in words; empty when a session review can count. *main_setting*: main's
    ``.hstack.yaml``, by which the review job decides whether a change waits for its tests; without it, the
    checkout's own is read."""
    setting = _text(root, CONFIG) if main_setting is None else main_setting
    found = [*_files(root), *_hook(root), *_setting(root), *(_mains_rule(main_setting) if main_setting else ())]
    try:
        return [*found, *_rights(root), *_tests(root, setting)]
    except ImportError:
        return [*found, "PyYAML is not installed here, so the workflows cannot be read"]
    except Exception as error:  # noqa: BLE001 - PyYAML's own errors, or a workflow of another shape: named, never passed
        return [*found, f"a workflow cannot be read ({type(error).__name__}: {error})"]


def main(argv: list[str]) -> int:
    root = Path(argv[0]) if argv else Path.cwd()
    lacks = missing_pieces(root)
    print("\n".join(lacks) or f"{root}: nothing is missing for session reviews")
    return 1 if lacks else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
