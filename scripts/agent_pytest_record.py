#!/usr/bin/env python3
"""The RECORDER job of ``gated-pytest.sh --remote`` (``.github/workflows/agent-pytest.yml``), and the result's seal.

hstack#6124: the tested commit must not control the program that records its own SHA and pytest's exit status. The
tested commit's setup and tests run in the workflow's TESTED job (``scripts/agent_pytest_run.py``). This module runs
in a SEPARATE job, from the workflow's own revision, with that job's own fresh runner files and environment. It
starts no process and reads no file of the tested job: its only inputs are strings GitHub hands it
(``needs.tested``). ``tests/test_agent_pytest_record.py`` holds that it imports no module that starts a process and
calls none of the process functions of ``os``.

A PASS is published only when three things agree, the first two of which the tested commit's code cannot write:

* ``AGENT_PYTEST_TESTED_SHA``: the tested job's HEAD, read by a step that ran BEFORE any code of the tested commit,
  equals the SHA the caller asked for;
* ``AGENT_PYTEST_LAUNCHER``: the runner's own report of how the trusted launcher step ended (``success`` only when
  the launcher exited 0, which it does only when the pytest process it started exited 0);
* ``AGENT_PYTEST_RAW_RC``: the status the launcher wrote as a step output. The tested commit's code shares that job's
  account and could rewrite it, so it is read as a claim: it must be 0 beside ``success`` and 1 to 5 beside
  ``failure``, and anything else is no result.

It writes the folder the caller reads (``sha.txt``, ``rc.txt`` only for a result, ``summary.txt``, ``runner.txt``,
``output.txt``: the end of the tested job's output, never executed, never printed here) and prints the folder's
SEAL, a SHA-256 over those files, as a notice on this job's own check run. Any job of a run can upload an artifact
under any name, so the caller (``scripts/agent_pytest_github.py``) accepts a result only when the files it downloaded
match the seal it reads from the check run named ``RECORDER_JOB``, which only this job's runner writes. The text of a
failed tear-down goes to ``teardown.txt``, which the seal leaves out: a caller synced before it existed computes the
same seal. It has a notice of its own (:data:`TEARDOWN_TITLE`), without which a caller refuses the file. Beside the
seal it prints the dispatched ``pytest_args`` (:func:`print_selection`), so a reader can tell which test files a
sealed result covers.

It refuses to run on the runner that ran the tested job (:func:`refuse_the_tested_runner`, hstack#6156).

Exit status: 0 a result was recorded (whatever pytest's status); 3 no result; 2 a refused input.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

EXIT_REFUSED = 2
EXIT_NO_RESULT = 3
#: pytest's documented exit statuses, for the recorder and the caller alike (#6130); any other status (127, a signal)
#: means the configured command did not run pytest to its end: no result.
PYTEST_EXIT_CODES = frozenset({"0", "1", "2", "3", "4", "5"})
#: The ``name:`` of the recorder job in agent-pytest.yml: the caller reads the seal from the check run of this name.
RECORDER_JOB = "agent pytest (trusted recorder)"
#: The title of the notice that carries the seal.
SEAL_TITLE = "agent-pytest-seal"
SEAL_MESSAGE = re.compile(r"\Asha256=([0-9a-f]{64})\Z")
#: The title of the notice that carries the dispatched ``pytest_args`` input, hex-encoded so no character of it can
#: act as a workflow command. The deploy evidence gate reads it to know which test files a run covered
#: (``deploy_evidence_agent_pytest.py``). It is not part of the seal, so callers that predate it are unaffected.
SELECTION_TITLE = "agent-pytest-selection"
SELECTION_MESSAGE = re.compile(r"\Ahex=((?:[0-9a-f]{2})+)\Z")
#: A longer ``pytest_args`` is not printed: an annotation's message is bounded, and a cut selection proves nothing.
MAX_SELECTION_CHARS = 8000
#: The notice that says the consumer declared ``agent_pytest.whole_file_credit``: its pytest command keeps a whole
#: test file's suite selection, so a green whole-file run may stand for those files as deploy evidence.
CREDIT_TITLE = "agent-pytest-credit"
CREDIT_MESSAGE = "whole_file_credit=true"
#: Every file of a result folder, in the order the seal reads them.
RESULT_FILES = ("sha.txt", "rc.txt", "summary.txt", "runner.txt", "output.txt")
#: The failed tear-down's text, written only for one, and the title of the notice that names its bytes.
TEARDOWN_FILE = "teardown.txt"
TEARDOWN_TITLE = "agent-pytest-teardown"
#: The launcher sends less (``agent_pytest_run.TEARDOWN_BYTES``); the tested commit's code can write that output too.
TEARDOWN_CHARS = 5_000
SUMMARY = re.compile(r"\d+ (passed|failed|error|errors|skipped|deselected|xfailed|xpassed)\b|no tests ran")
OUTCOMES = frozenset({"success", "failure", "cancelled", "skipped"})
_SHA = re.compile(r"\A[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_STATUS = re.compile(r"\A-?[0-9]{1,4}\Z")
_RUNNER = re.compile(r"\A[A-Za-z0-9._ -]{1,128}\Z")


def seal_of(folder: Path) -> str:
    """The SHA-256 that names exactly this folder's result files: each one's name, presence, length and bytes."""
    digest = hashlib.sha256()
    for name in RESULT_FILES:
        path = folder / name
        data = path.read_bytes() if path.is_file() and not path.is_symlink() else None
        digest.update(f"{name}:{'absent' if data is None else len(data)}\n".encode())
        digest.update(data or b"")
    return digest.hexdigest()


def sha256_notice(data: bytes) -> str:
    return f"sha256={hashlib.sha256(data).hexdigest()}"


def reported_teardown(folder: Path, notices: list[str]) -> str:
    """The failed tear-down's text in a result folder, "" when none was reported. ValueError when the file and the
    messages of the recorder's :data:`TEARDOWN_TITLE` notices do not name the same thing."""
    path = folder / TEARDOWN_FILE
    data = path.read_bytes() if path.is_file() and not path.is_symlink() else None
    if notices != ([] if data is None else [sha256_notice(data)]):
        raise ValueError(f"{'holds no' if data is None else 'holds a'} {TEARDOWN_FILE}, and its recorder job printed "
                         f"{len(notices)} {TEARDOWN_TITLE} notices that do not match it")
    return "" if data is None else data.decode("utf-8", errors="replace").strip()


def summary_line(output: str) -> str:
    lines = [line.strip(" =") for line in output.splitlines() if SUMMARY.search(line)]
    return lines[-1] if lines else "(pytest printed no summary line)"


def temp_root(environ: Mapping[str, str]) -> Path:
    """The job's own temp area: ``RUNNER_TEMP`` on a runner, else the system temp directory."""
    return Path(environ.get("RUNNER_TEMP") or tempfile.gettempdir()).resolve()


def fresh_result_dir(out: Path, temp: Path) -> None:
    """An empty ``out`` strictly inside the job's temp area; any other path is refused before anything is deleted.

    hstack#6120: a result an earlier attempt left must never be read as this one's. hstack#6124: a result path
    naming a sibling worktree was removed recursively.
    """
    if temp not in out.resolve().parents:
        raise ValueError(f"the result folder {out} is outside the job's temp area {temp}; refusing to clear it "
                         "(hstack#6124)")
    if out.is_symlink() or out.is_file():
        out.unlink()
    elif out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)


def decide(want: str, tested: str, launcher: str, raw_rc: str) -> tuple[str | None, str]:
    """The exit status to publish, or None and why there is no result (module docstring: the three facts).

    The reason names a value of the tested job only when it has the shape of that value: it is printed in this job.
    """
    claimed = raw_rc.strip() if _STATUS.match(raw_rc.strip()) else ""
    if not _SHA.match(want):
        return None, "the requested SHA is not a full commit SHA"
    if tested != want:
        proven = tested if _SHA.match(tested) else "no commit"
        return None, f"the tested job proved {proven} checked out, the caller asked for {want}"
    if launcher == "success":
        if claimed == "0":
            return "0", ""
        return None, f"the launcher step succeeded but reported pytest status {claimed or '(none)'}"
    if launcher == "failure" and claimed in PYTEST_EXIT_CODES and claimed != "0":
        return claimed, ""
    ended = launcher if launcher in OUTCOMES else "(not reported)"
    return None, (f"the launcher step ended {ended} and reported pytest status {claimed or '(none)'}: setup failed, "
                  "pytest did not start, HEAD moved, or the tested job was cut short")


def refuse_the_tested_runner(environ: Mapping[str, str]) -> None:
    """Refuse to record on the runner that ran the tested job (hstack#6156).

    The workflow keeps the two jobs on runner classes that share no runner; a runner registered with both classes
    would still let a reused runner take the recorder job after running tested code, which can leave files behind
    that later jobs run (the cached actions under ``_work/_actions`` are not wiped between jobs).
    """
    here = environ.get("RUNNER_NAME", "").strip()
    if here and here == environ.get("AGENT_PYTEST_TESTED_RUNNER", "").strip():
        raise ValueError(f"the recorder job runs on {here}, the runner that ran the tested commit's code; a result "
                         "recorded there is not trusted (hstack#6156): give agent_pytest.recorder_runner_labels a "
                         "runner class the tested job never uses")


def print_selection(environ: Mapping[str, str]) -> None:
    """Print the dispatched ``pytest_args`` (a dispatch input, never a value of the tested job) as a notice on this
    job's own check run, hex-encoded (nothing when it is empty or longer than :data:`MAX_SELECTION_CHARS`), so a
    red run names the files it failed in. The dispatched frontend files are part of that selection, so the run is
    whole-file evidence for no test file: another runner ran some of it. Beside it, only when the rendered
    ``AGENT_PYTEST_WHOLE_FILE_CREDIT`` is ``true``, the :data:`CREDIT_TITLE` notice: the consumer declared
    (``agent_pytest.whole_file_credit``) that its
    pytest command keeps a whole file's suite selection, so a green run may claim the whole files it ran."""
    raw, frontend = environ.get("AGENT_PYTEST_ARGS", ""), environ.get("AGENT_PYTEST_FRONTEND_TESTS", "")
    if frontend:
        raw = json.dumps([*json.loads(raw), *json.loads(frontend)])
    if raw and len(raw) <= MAX_SELECTION_CHARS:
        print(f"::notice title={SELECTION_TITLE}::hex={raw.encode('utf-8').hex()}", flush=True)
    if environ.get("AGENT_PYTEST_WHOLE_FILE_CREDIT", "") == "true":
        print(f"::notice title={CREDIT_TITLE}::{CREDIT_MESSAGE}", flush=True)


def record(out: Path, environ: Mapping[str, str]) -> bool:
    """Write the result folder and print its seal; True when it holds a result (an exit status)."""
    refuse_the_tested_runner(environ)
    fresh_result_dir(out, temp_root(environ))
    tested = environ.get("AGENT_PYTEST_TESTED_SHA", "").strip()
    rc, why = decide(environ["AGENT_PYTEST_SHA"].strip(), tested, environ.get("AGENT_PYTEST_LAUNCHER", "").strip(),
                     environ.get("AGENT_PYTEST_RAW_RC", ""))
    runner = environ.get("AGENT_PYTEST_TESTED_RUNNER", "").strip()
    output = environ.get("AGENT_PYTEST_RAW_TAIL", "")
    fields = {"runner.txt": runner if _RUNNER.match(runner) else "(unknown)"}
    if _SHA.match(tested):
        fields["sha.txt"] = tested
    if rc is None:
        print(f"agent-pytest recorder: NO RESULT: {why}", file=sys.stderr)
        output = f"{output.rstrip()}\nagent-pytest recorder: NO RESULT: {why}"
    else:
        fields.update({"rc.txt": rc, "summary.txt": summary_line(output)})
    fields["output.txt"] = output.rstrip("\n")
    teardown = environ.get("AGENT_PYTEST_RAW_TEARDOWN", "").strip()[:TEARDOWN_CHARS]
    if teardown:
        fields[TEARDOWN_FILE] = teardown
    for name, text in fields.items():
        (out / name).write_bytes(f"{text}\n".encode("utf-8", errors="replace"))
    if teardown:
        print(f"::notice title={TEARDOWN_TITLE}::{sha256_notice((out / TEARDOWN_FILE).read_bytes())}", flush=True)
    print_selection(environ)
    print(f"::notice title={SEAL_TITLE}::sha256={seal_of(out)}", flush=True)
    return rc is not None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--out", required=True, type=Path)
    known = parser.parse_args(argv)
    try:
        return 0 if record(known.out, os.environ) else EXIT_NO_RESULT
    except (KeyError, ValueError) as exc:
        print(f"agent-pytest recorder: REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
