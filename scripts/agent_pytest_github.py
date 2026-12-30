#!/usr/bin/env python3
"""The git and GitHub calls of ``gated-pytest.sh --remote`` (``scripts/agent_pytest_remote.py``).

Ported from the reference consumer's ``pytest_offload_remote.py``, ``pytest_offload_run_state.py`` and
``pytest_offload_artifact.py`` (qtp-reference-2026-12/b8a):

* the scratch tag ``agent-pytest/<sha7>-<nonce>`` makes the exact commit fetchable without pushing a branch; a tag
  push skips the branch-only pre-push guards (``.safety-hooks/bin/pre-push`` still runs the isolation guard)
  and triggers no branch-push workflow;
* the tag pushes of one host queue on ONE lock (``push_slot``): nine at once at load 309 kept one 5 min 25 s in its
  pre-push hook, past the push timeout (2026-12-09). The wait for the lock is not part of ``PUSH_TIMEOUT_SECONDS``;
* the dispatch asks GitHub for the run it created (``return_run_details``), so the run's id comes back with it;
* a request's own read of its run is ONE GraphQL query on the run's own page. Most polls are answered by the listing
  the requests of one machine share (``agent_pytest_shared_runs``). Either answer must name the dispatched run id and
  this request's run-name (``agent-pytest <request> <sha>``);
* the result is the run's artifact, which names the SHA it tested. Any job of a run can upload an artifact under any
  name, so the artifact is accepted only when its files match the SEAL the run's trusted recorder job printed on its
  own check run (``agent_pytest_record.seal_of``, hstack#6124): one more GraphQL query, once the run has completed.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from agent_pytest_record import (
    CREDIT_MESSAGE,
    CREDIT_TITLE,
    PYTEST_EXIT_CODES,
    RECORDER_JOB,
    SEAL_MESSAGE,
    SEAL_TITLE,
    SELECTION_MESSAGE,
    SELECTION_TITLE,
    TEARDOWN_TITLE,
    reported_teardown,
    seal_of,
)
from agent_pytest_url import scrubbed, without_credential
from agent_pytest_whole import run_whole, sent_again

WORKFLOW = "agent-pytest.yml"
#: How old a stored answer the managed ``gh`` wrapper may give without asking GitHub (60 s by default).
POLL_FLOOR_ENV = "HSTACK_GH_POLL_FLOOR_SECONDS"
TAG_PREFIX = "agent-pytest"
#: The workflow's ``name:``: a fresh run's title until GitHub renders the run-name (~15 s after a dispatch). Accepted
#: only beside a queued status; beside a later one the read is retried (a warm runner was faster than the title, #6006).
PLACEHOLDER_TITLE = "Agent pytest"
TITLE_WORD = "agent-pytest"
QUEUED_STATES = frozenset({"queued", "waiting", "requested", "pending"})
KNOWN_STATES = QUEUED_STATES | {"in_progress", "completed"}
RUN_QUERY = ("query($url: URI!) { resource(url: $url) { __typename "
             "... on WorkflowRun { databaseId displayTitle checkSuite { status conclusion } } } }")
#: The check runs of the run (its jobs) with their annotations: the recorder job prints the result's seal as one.
SEAL_QUERY = ("query($url: URI!) { resource(url: $url) { __typename ... on WorkflowRun { databaseId checkSuite { "
              "checkRuns(first: 50) { nodes { name conclusion annotations(first: 50) { nodes { title message } } } } "
              "} } } }")
#: The tail of the run's output shown to the caller (the reference consumer measured ~2,000 chars per failure).
OUTPUT_TAIL_CHARS = 24000
FIELD_FILES = ("sha.txt", "rc.txt", "summary.txt", "runner.txt")
GH_TIMEOUT_SECONDS = 60
PUSH_TIMEOUT_SECONDS = 300  # every git call's: at load 520 a local `git tag` behind the safety wrapper passed 60 s
#: Names the host-wide scratch-push lock file (see ``push_lock_path``).
PUSH_LOCK_ENV = "HSTACK_AGENT_PYTEST_PUSH_LOCK"
PUSH_LOCK_NAME = "agent-pytest-push.lock"
#: How long one push queues for the lock before refusing: six holders at the full push timeout.
PUSH_LOCK_WAIT_SECONDS = 6 * PUSH_TIMEOUT_SECONDS
PUSH_LOCK_POLL_SECONDS = 2.0
#: A wait at least this long is said on stderr, with where it queued and for how long.
PUSH_LOCK_REPORT_SECONDS = 5.0
PREFIX = "gated-pytest remote:"  #: The prefix of every line the route says on stderr.

Runner = Callable[[list[str], Path], subprocess.CompletedProcess[str]]


def say(line: str) -> None:
    print(f"{PREFIX} {line}", file=sys.stderr, flush=True)


class RemoteRefusal(RuntimeError):
    """The remote route cannot run or prove this run; the message names the object and the cause."""


class CommandFailed(RemoteRefusal):
    """A command failed or timed out, maybe transiently: a poll may retry it, others refuse (hstack#6156)."""


@dataclass(frozen=True)
class Result:
    sha: str
    rc: int
    summary: str
    runner: str
    tail: str
    #: The dispatched pytest argv the recorder printed beside the seal, or None when it printed none.
    selection: tuple[str, ...] | None = None
    whole_file_credit: bool = False  #: The consumer declared ``agent_pytest.whole_file_credit`` (``recorded_credit``).
    run_id: int = 0  #: The GitHub run the result was read from.
    output: str = ""  #: All of the output the recorder kept; ``tail`` is the end of it, the part shown.
    teardown: str = ""  #: What a failed ``agent_pytest.teardown`` reported; the tests' own result stands.


def run_cmd(argv: list[str], cwd: Path, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` within its own time budget, or within ``timeout`` when that is shorter. The credential of a URL
    in a git argv goes through the environment (``agent_pytest_url``), never through the process list. A command the
    route may send again is stopped whole at its limit (``agent_pytest_whole``). GitHub itself confirms every listing
    of runs: one that lacks a run is the proof that sends a dispatch again, frees a slot or deletes a tag."""
    own = PUSH_TIMEOUT_SECONDS if argv[:1] == ["git"] else GH_TIMEOUT_SECONDS
    limit = own if timeout is None else min(own, timeout)
    argv, env = without_credential(argv, os.environ)
    if any(f"/{WORKFLOW}/runs?" in word for word in argv):
        env = {**os.environ, POLL_FLOOR_ENV: "0"}
    if sent_again(argv):
        return run_whole(argv, cwd, limit, env)
    return subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True, check=False, timeout=limit)


def checked(run: Runner, argv: list[str], cwd: Path, what: str) -> str:
    """``argv``'s stdout; a failure or a timeout raises CommandFailed naming ``what`` and the command's words.
    git repeats a push URL in its own words, so what it said is :func:`scrubbed` (hstack#6732)."""
    try:
        proc = run(argv, cwd)
    except subprocess.TimeoutExpired as exc:
        raise CommandFailed(f"{what}: `{' '.join(argv[:4])} ...` timed out after {exc.timeout} s") from exc
    except OSError as exc:
        raise RemoteRefusal(f"{what}: could not run {argv[0]}: {exc}") from exc
    if proc.returncode != 0:
        detail = scrubbed(proc.stderr or proc.stdout).strip()[-600:]
        raise CommandFailed(f"{what}: `{' '.join(argv[:4])} ...` exited {proc.returncode}: {detail}")
    return proc.stdout


def checked_read(run: Runner, argv: list[str], cwd: Path, what: str) -> str:
    """:func:`checked` for a read: a timeout is tried once more (one slow read ended the whole request, 2026-12-23)."""
    try:
        return checked(run, argv, cwd, what)
    except CommandFailed as first:
        if not isinstance(first.__cause__, subprocess.TimeoutExpired):
            raise
        say(f"{first}; trying once more")
        return checked(run, argv, cwd, f"{first}; second try")


def gh_repo(run: Runner, cwd: Path) -> tuple[str, str]:
    """``owner/name`` and its default branch, the ref whose copy of the workflow is dispatched."""
    out = checked(run, ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef"], cwd,
                  "resolving the GitHub repository")
    try:
        data = json.loads(out)
        return str(data["nameWithOwner"]), str(data["defaultBranchRef"]["name"])
    except (ValueError, KeyError, TypeError) as exc:
        raise RemoteRefusal(f"`gh repo view` answered {out[:200]!r}: no nameWithOwner/defaultBranchRef") from exc


def push_lock_path() -> Path:
    """``$HSTACK_AGENT_PYTEST_PUSH_LOCK``, else the lock under ``$XDG_CACHE_HOME/hstack`` or ``~/.cache/hstack``."""
    named = os.environ.get(PUSH_LOCK_ENV, "").strip()
    if named:
        return Path(named)
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    return (Path(xdg) if os.path.isabs(xdg) else Path.home() / ".cache") / "hstack" / PUSH_LOCK_NAME


@dataclass(frozen=True)
class LockClock:
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    wait_limit: float = PUSH_LOCK_WAIT_SECONDS


def _holder(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip() or "an unnamed holder"
    except OSError as exc:
        return f"an unreadable holder ({exc})"


def _acquire(fd: int, path: Path, what: str, clock: LockClock) -> float:
    """Seconds waited for the exclusive lock on ``fd``; RemoteRefusal past ``clock.wait_limit``.

    The kernel frees a ``flock`` when its holder exits, so a dead holder never blocks; a live one holds it for one push,
    bounded by its timeout. The bound is checked after every sleep, so a wait that reached it never pushes."""
    started = clock.monotonic()
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return clock.monotonic() - started
        except BlockingIOError:
            pass
        waited = clock.monotonic() - started
        if waited < clock.wait_limit:
            clock.sleep(min(PUSH_LOCK_POLL_SECONDS, clock.wait_limit - waited))
            waited = clock.monotonic() - started
        if waited >= clock.wait_limit:
            raise RemoteRefusal(f"{what}: queued {waited:.0f} s for the host's scratch-push lock {path} (holder "
                                f"record: {_holder(path)}), reached the {clock.wait_limit:.0f} s bound")


def _open_lock(lock: Path, what: str) -> int:
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        return os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:  # an unqueued push is the contention the lock exists to prevent (hstack#5796, #6098)
        raise RemoteRefusal(f"{what}: cannot open the host's scratch-push lock {lock}: {exc}") from exc


@contextmanager
def push_slot(what: str, path: Path | None = None, clock: LockClock | None = None) -> Iterator[float]:
    """Hold the host-wide scratch-push lock around one ``git push``; yields the seconds spent queueing.
    They are outside the push's own timeout. A lock file that cannot be opened refuses: no push starts unqueued."""
    lock = path or push_lock_path()
    fd = _open_lock(lock, what)
    try:
        waited = _acquire(fd, lock, what, clock or LockClock())
        os.ftruncate(fd, 0)
        os.write(fd, f"pid {os.getpid()} since {time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n".encode())
        if waited >= PUSH_LOCK_REPORT_SECONDS:
            print(f"agent-pytest: {what}: queued {waited:.0f} s for the scratch-push lock {lock}",
                  file=sys.stderr, flush=True)
        yield waited
    finally:
        os.close(fd)


def create_tag(run: Runner, root: Path, sha: str, tag: str) -> None:
    """Create the local tag, once more after a timeout unless that call had made it; any other failure refuses."""
    what = f"creating the scratch tag {tag}"
    try:
        checked(run, ["git", "tag", tag, sha], root, what)
    except CommandFailed as exc:
        if not isinstance(exc.__cause__, subprocess.TimeoutExpired):
            raise
        say(f"{exc}; looking for the tag before a second try")
        if not checked(run, ["git", "tag", "--list", tag], root, what).strip():
            checked(run, ["git", "tag", tag, sha], root, what)
        elif (at := checked(run, ["git", "rev-parse", f"refs/tags/{tag}^{{commit}}"], root, what).strip()) != sha:
            raise RemoteRefusal(f"{what}: the tag exists at {at}, not at {sha}") from exc


def send_tag(run: Runner, root: Path, tag: str) -> None:
    """Push the local tag, queued on the host's lock; the refspec's source makes it read as a tag push."""
    what = f"pushing the scratch tag {tag}"
    with push_slot(what):
        checked(run, ["git", "push", "origin", f"refs/tags/{tag}:refs/tags/{tag}"], root, what)


def state_argv(repo: str, run_id: int) -> list[str]:
    return ["gh", "api", "graphql", "-f", f"query={RUN_QUERY}", "-f",
            f"url=https://github.com/{repo}/actions/runs/{run_id}"]


def _node(out: str, run_id: int) -> dict[str, object]:
    answer = json.loads(out)
    if not isinstance(answer, dict) or answer.get("errors"):
        raise ValueError(f"run {run_id}'s GraphQL answer is unreadable or carries errors: {out[:300]}")
    data = answer.get("data")
    node = data.get("resource") if isinstance(data, dict) else None
    if not isinstance(node, dict) or node.get("__typename") != "WorkflowRun":
        raise ValueError(f"run {run_id} does not resolve to a WorkflowRun yet ({out[:300]})")
    return node


def run_status_of(out: str, run_id: int, request_id: str, sha: str, untitled: Collection[str] = QUEUED_STATES) -> str:
    """The run's status in REST's words (``queued``, ``in_progress``, ``completed``...), proven to be this request's
    run; ValueError when unreadable or not titled yet (outside ``untitled``), RemoteRefusal for another run's."""
    node = _node(out, run_id)
    if node.get("databaseId") != run_id:
        raise RemoteRefusal(f"run {run_id}'s page resolved to run {node.get('databaseId')!r}; its status is not read")
    suite = node.get("checkSuite")
    raw = suite.get("status") if isinstance(suite, dict) else None
    status = raw.lower() if isinstance(raw, str) else ""
    if status not in KNOWN_STATES:
        raise ValueError(f"run {run_id}'s check suite status {raw!r} is none of {sorted(KNOWN_STATES)}")
    title = str(node.get("displayTitle") or "")
    if title.split() == [TITLE_WORD, request_id, sha] or (title == PLACEHOLDER_TITLE and status in untitled):
        return status
    if title == PLACEHOLDER_TITLE:
        raise ValueError(f"run {run_id} is {status} but still titled {title!r}: not proven this request's run yet")
    raise RemoteRefusal(f"run {run_id} is titled {title!r}, not '{TITLE_WORD} {request_id} {sha}': it is not proven "
                        "this request's run")


def cancel(run: Runner, cwd: Path, repo: str, run_id: int) -> None:
    checked(run, ["gh", "run", "cancel", str(run_id), "-R", repo], cwd,
            f"cancelling run {run_id} (cancel it at https://github.com/{repo}/actions/runs/{run_id})")


def read_result(folder: Path, run_id: int, sha: str) -> Result:
    """The artifact's fields, refused when one is missing (with the output's tail), names another SHA, or holds a
    status pytest never returns."""
    output_path = folder / "output.txt"
    output = output_path.read_text(encoding="utf-8", errors="replace") if output_path.is_file() else ""
    missing = [name for name in (*FIELD_FILES, "output.txt") if not (folder / name).is_file()]
    if missing:
        lacks = FileNotFoundError(f"run {run_id}'s artifact lacks {', '.join(missing)}, so pytest gave no result")
        ends = f"; its output ends:\n{output[-OUTPUT_TAIL_CHARS:]}" if output else "; it holds no output to say why"
        raise RemoteRefusal(f"{lacks}{ends}") from lacks
    tested, rc_text, summary, runner = ((folder / name).read_text(encoding="utf-8").strip() for name in FIELD_FILES)
    if tested != sha:
        raise RemoteRefusal(f"run {run_id} tested {tested or '(nothing)'}, not {sha}; its result is not this commit's")
    if rc_text not in PYTEST_EXIT_CODES:
        raise RemoteRefusal(f"run {run_id}'s rc.txt reads {rc_text!r}, none of pytest's exit statuses "
                            f"{sorted(PYTEST_EXIT_CODES)} (a signal or a crash is not a result)")
    return Result(tested, int(rc_text), summary, runner, output[-OUTPUT_TAIL_CHARS:], run_id=run_id, output=output)


def seal_argv(repo: str, run_id: int) -> list[str]:
    return ["gh", "api", "graphql", "-f", f"query={SEAL_QUERY}", "-f",
            f"url=https://github.com/{repo}/actions/runs/{run_id}"]


def _nodes(holder: object, key: str) -> list[dict[str, object]]:
    """The dict entries of ``holder[key]["nodes"]``; an answer of another shape holds none."""
    inner = holder.get(key) if isinstance(holder, dict) else None
    nodes = inner.get("nodes") if isinstance(inner, dict) else None
    return [node for node in nodes if isinstance(node, dict)] if isinstance(nodes, list) else []


def recorded_seal(out: str, run_id: int) -> str:
    """The seal the run's trusted recorder job printed on its own check run; RemoteRefusal unless there is exactly
    one recorder job and exactly one seal on it. A job's annotations are written by that job's runner alone."""
    try:
        node = _node(out, run_id)
    except ValueError as exc:
        raise RemoteRefusal(f"reading run {run_id}'s result seal: {exc}") from exc
    if node.get("databaseId") != run_id:
        raise RemoteRefusal(f"run {run_id}'s page resolved to run {node.get('databaseId')!r}; its seal is not read")
    recorders = [job for job in _nodes(node.get("checkSuite"), "checkRuns") if job.get("name") == RECORDER_JOB]
    if len(recorders) != 1:
        raise RemoteRefusal(f"run {run_id} has {len(recorders)} jobs named {RECORDER_JOB!r}, not one, so no trusted "
                            "recorder vouches for its artifact (a default branch whose agent-pytest.yml predates "
                            "hstack#6124 has none: sync it); not a result")
    seals = [found.group(1) for note in _nodes(recorders[0], "annotations") if note.get("title") == SEAL_TITLE
             for found in [SEAL_MESSAGE.match(str(note.get("message") or "").strip())] if found]
    if len(seals) != 1:
        raise RemoteRefusal(f"run {run_id}'s recorder job (conclusion {recorders[0].get('conclusion')!r}) printed "
                            f"{len(seals)} result seals, not one; not a result")
    return seals[0]


def _recorder_notes(out: str, run_id: int, title: str) -> list[str]:
    """The messages of the ``title`` notices on the run's ONE recorder job (none when it has not exactly one)."""
    recorders = [job for job in _nodes(_node(out, run_id).get("checkSuite"), "checkRuns")
                 if job.get("name") == RECORDER_JOB]
    if len(recorders) != 1:
        return []
    return [str(note.get("message") or "").strip() for note in _nodes(recorders[0], "annotations")
            if note.get("title") == title]


def recorded_credit(out: str, run_id: int) -> bool:
    """Whether the recorder printed exactly one ``agent_pytest_record.CREDIT_TITLE`` notice, reading as declared."""
    return _recorder_notes(out, run_id, CREDIT_TITLE) == [CREDIT_MESSAGE]


def recorded_selection(out: str, run_id: int) -> tuple[str, ...] | None:
    """The pytest argv the recorder job printed beside its seal (``agent_pytest_record.print_selection``), or None
    when it printed none, more than one, or one that is not a JSON list of strings. Read from the same answer as
    :func:`recorded_seal`, which has already proven the run has exactly one recorder job."""
    found = [match.group(1) for note in _recorder_notes(out, run_id, SELECTION_TITLE)
             for match in [SELECTION_MESSAGE.match(note)] if match]
    if len(found) != 1:
        return None
    try:
        argv = json.loads(bytes.fromhex(found[0]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return tuple(argv) if isinstance(argv, list) and all(isinstance(item, str) for item in argv) else None


def collect(run: Runner, cwd: Path, repo: str, run_id: int, request_id: str, sha: str) -> Result:
    """The run's result, read from its artifact only once the artifact matches the recorder's seal, so no refusal
    ever quotes files the recorder did not vouch for (#6130)."""
    with tempfile.TemporaryDirectory(prefix="agent-pytest-") as tmp:
        checked(run, ["gh", "run", "download", str(run_id), "-R", repo, "-n", f"agent-pytest-{request_id}",
                      "-D", tmp], cwd, f"collecting run {run_id}'s result artifact")
        answer = checked(run, seal_argv(repo, run_id), cwd, f"reading run {run_id}'s result seal")
        sealed, actual = recorded_seal(answer, run_id), seal_of(Path(tmp))
        if actual != sealed:
            raise RemoteRefusal(f"run {run_id}'s artifact is not the result its recorder job sealed (seal "
                                f"{sealed[:12]}..., artifact {actual[:12]}...); not a result")
        try:
            teardown = reported_teardown(Path(tmp), _recorder_notes(answer, run_id, TEARDOWN_TITLE))
        except ValueError as exc:
            raise RemoteRefusal(f"run {run_id}'s artifact {exc}; not a result") from exc
        if teardown:  # said here, once for every caller: a run without a result ends in a refusal below
            say(f"WARNING `agent_pytest.teardown` failed in run {run_id}; no test result changes:\n{teardown}")
        return replace(read_result(Path(tmp), run_id, sha), selection=recorded_selection(answer, run_id),
                       whole_file_credit=recorded_credit(answer, run_id), teardown=teardown)
