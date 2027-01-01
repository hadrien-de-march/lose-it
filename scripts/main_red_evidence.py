"""What GitHub says about a red ``main``: a run's judged jobs, the failures in a log, the merges a red spans.

Read by ``main_red_issue.py`` (the rolling issue). Every read that fails raises ``WatchdogInputError``: nothing here
turns an unreadable answer into "green". One exception, by design: a job LOG that cannot be read still leaves the job
red, so :meth:`Reader.failures` returns that as a named failure, and :meth:`Reader.blind` names the job.

A JUDGED job is one whose name starts with a judged prefix; its red says something about the code on ``main``. In a
called workflow GitHub names a job ``<caller> / <job>``; only the last part is the job's name here. A job that reached
its own ``timeout-minutes`` is red too: GitHub lists it as ``cancelled``, and only its annotation says why.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pytest_freshness_gh import GhRunner, WatchdogInputError, all_jobs, read_json

RED = frozenset({"failure", "timed_out", "startup_failure"})
DECISIVE = RED | {"success"}
CANCELLED = "cancelled"
#: What GitHub annotates on a job it stopped at the job's own limit ("20m0s"; "45 minutes" in older ones). One that
#: only waited too long for a machine reads "... execution time while awaiting a runner for 24h0m0s": it judged nothing.
TIME_LIMIT = re.compile(r"exceeded the maximum execution time of (\d\w*(?: minutes)?)")
#: The whole run was stopped, by a person, a workflow or a newer run: so were its jobs that end after this one.
RUN_STOPPED = re.compile(r"^(?:The run was canceled|Canceling since)")
#: Main CI's last job names its own run, which ends seconds after it: read again, this often and this far apart.
RUN_END_READS = 13
RUN_END_SECONDS = 10.0
#: One listing page of main's completed runs: how far back a job's last green is looked for.
MAIN_RUNS = 20
#: Main CI is dispatched for one commit and names it at the end of its run title; the run's own head is the tip.
TITLE_SHA = re.compile(r" on ([0-9a-f]{40})$")
#: How a targeted test run names its selection (``deploy_evidence_shards.TARGETED_RUN_MARK``).
TARGETED_MARK = " — shards "
PR_NUMBER = re.compile(r"\(#(\d+)\)\s*$")
#: ``gh`` refuses to print a text that carries terminal escape sequences without this flag, and a test job's log
#: always carries colour codes (hstack#6988).
ALLOW_ESCAPES = "--allow-escape-sequences"
COLOUR = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ?")
TEST = re.compile(r"\b(?:FAILED|ERROR) ((?:backend/)?tests/\S+)")
RUFF = re.compile(r"^([A-Z]+\d+) (?:\[\*\] )?(.+)$")
RUFF_AT = re.compile(r"^\s*--> ([^:\s]+):\d+:\d+")
MYPY = re.compile(r"^(\S+\.pyi?):\d+(?::\d+)?: error: (.+)$")
SIZE = re.compile(r"^\s+(\S+) has \d+ lines \(must be < (\d+)\)")
OPEN_SIZE = re.compile(r"^\s+(?:open size violation|size not judged): (.+? too many|.+)")
ERRORISH = re.compile(r"error|stale|fail|refused|violation|malformed|unreadable", re.IGNORECASE)
JOB_FAILED = re.compile(r"^##\[error\](?:Process completed with exit code|The operation was canceled)")
#: How a shard names the files it is given, one line each (hstack's ``scripts/ci-shard-pytest.sh``).
RAN_FILE = re.compile(r"^shard file: (\S+)$")
#: A test file with a failure or an error, whatever its folder.
RED_FILE = re.compile(r"\b(?:FAILED|ERROR) (\S+?\.py)\b")
#: pytest's last line, its exit code for "some tests failed", and the banner of a session that stopped before its end
#: (a signal, a collection error, ``-x``).
SUMMARY = re.compile(r"^=*\s*\d+ (?:failed|passed|errors?)\b.* in [\d.]+s\b")
TESTS_FAILED = "##[error]Process completed with exit code 1."
STOPPED = re.compile(r"^!{3,} .+ !{3,}$")
TEXT_LIMIT = 180
UNREADABLE = "its log could not be read: open the run"


@dataclass(frozen=True)
class Run:
    run_id: int
    workflow: str
    title: str
    branch: str
    sha: str
    at: str
    url: str
    conclusion: str

    @property
    def order(self) -> tuple[str, int]:
        return self.at, self.run_id


@dataclass(frozen=True)
class Job:
    job_id: int
    name: str
    conclusion: str
    red_step: str
    limit: str = ""  # the time limit it was stopped at; empty for a job that ended by itself


@dataclass(frozen=True)
class Found:
    """The failures read in one job's log; ``precise`` when a tool named them (a test, a file), not a fallback line;
    ``stopped`` when pytest said that it ended before its last test, or the job was cut at its time limit."""

    texts: tuple[str, ...]
    precise: bool
    stopped: bool = False

    @property
    def exhaustive(self) -> bool:
        """Whether a test it does not name did not fail: else the job may have ended before it came to that one."""
        return self.precise and not self.stopped

    def rules_out(self, later: Found) -> bool:
        """Whether a failure of ``later`` that it does not show was not there yet."""
        return self.exhaustive if later.precise else self.texts != (UNREADABLE,)


@dataclass(frozen=True)
class Tested:
    """The test files one job's log names: those it was ``given``, when it lists them, and those with a failure. Only at
    pytest's ``end`` was a file that was given and is not ``red`` green."""

    given: frozenset[str] = frozenset()
    red: frozenset[str] = frozenset()
    end: bool = False


@dataclass(frozen=True)
class Span:
    """How ``head`` relates to ``base`` (GitHub's compare status) and the pull requests landed in between."""

    status: str
    prs: tuple[int, ...]

    @property
    def contains(self) -> bool:
        return self.status in {"ahead", "identical"}


def _text(row: dict[str, object], key: str, what: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value:
        raise WatchdogInputError(f"{what}: `{key}` is {value!r}, not a text")
    return value


def parse_run(row: object, what: str) -> Run:
    if not isinstance(row, dict) or not isinstance(row.get("id"), int):
        raise WatchdogInputError(f"{what}: {row!r:.200} is not a run")
    title = str(row.get("display_title") or "")
    named = TITLE_SHA.search(title)
    sha = named.group(1) if named else _text(row, "head_sha", what)
    return Run(int(row["id"]), Path(_text(row, "path", what).split("@")[0]).name, title,
               str(row.get("head_branch") or ""), sha, _text(row, "created_at", what), _text(row, "html_url", what),
               str(row.get("conclusion") or ""))


@dataclass(frozen=True)
class Reader:
    """GitHub, read for one repository; ``judged`` holds the prefixes of the job names that judge the code."""

    repo: str
    gh: GhRunner
    judged: tuple[str, ...]
    #: The ids of the jobs whose log could not be read.
    unread: set[int] = field(default_factory=set, compare=False)
    #: The names of the judged jobs listed so far, by run and job id.
    listed: dict[int, dict[int, str]] = field(default_factory=dict, compare=False)
    #: The runs listed so far with a judged job that ended neither green nor red (cancelled, skipped).
    cut: set[int] = field(default_factory=set, compare=False)
    #: What each log read so far says, by job id.
    said: dict[int, tuple[Found, Tested]] = field(default_factory=dict, compare=False)

    @staticmethod
    def parse_judged(raw: str) -> tuple[str, str]:
        prefix, _, workflow = raw.rpartition("=")
        if not prefix or not workflow:
            raise argparse.ArgumentTypeError(f"{raw!r} is not PREFIX=WORKFLOW (job name's start, workflow file)")
        return prefix, workflow

    def _get(self, path: str) -> object:
        return read_json(self.gh(["api", f"repos/{self.repo}/{path}"]), f"`gh api repos/{self.repo}/{path}`")

    def run(self, run_id: int) -> Run:
        """The run once it has ended: before that its conclusion, and any job still open, would read as nothing."""
        for read in range(RUN_END_READS):
            if read:
                time.sleep(RUN_END_SECONDS)
            row = self._get(f"actions/runs/{run_id}")
            status = _text(row, "status", f"run {run_id}") if isinstance(row, dict) else ""
            if status in {"", "completed"}:
                return parse_run(row, f"run {run_id}")
        raise WatchdogInputError(f"run {run_id} is still {status!r} after {(RUN_END_READS - 1) * RUN_END_SECONDS:g} s, "
                                 "expected 'completed'; re-run this job once it has ended")

    def jobs(self, run_id: int) -> list[Job]:
        """The run's judged jobs that finished green or red, or were stopped at their own time limit."""
        found, whole = judged_jobs(all_jobs(self.repo, run_id, self.gh), run_id, self.judged, self._get)
        if not whole:
            self.cut.add(run_id)
        self.listed.setdefault(run_id, {}).update({job.job_id: job.name for job in found})
        return found

    def main_runs(self, workflow: str, branch: str) -> list[Run]:
        """The newest completed runs of ``workflow`` on the default branch, newest first."""
        path = f"actions/workflows/{workflow}/runs?branch={branch}&status=completed&per_page={MAIN_RUNS}"
        payload = self._get(path)
        rows = payload.get("workflow_runs") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise WatchdogInputError(f"`{path}` has no `workflow_runs` list")
        return sorted((parse_run(row, path) for row in rows), key=lambda run: run.order, reverse=True)

    def span(self, base: str, head: str) -> Span:
        payload = self._get(f"compare/{base}...{head}")
        if not isinstance(payload, dict):
            raise WatchdogInputError(f"compare {base[:9]}...{head[:9]} answered {payload!r:.200}")
        status = _text(payload, "status", f"compare {base[:9]}...{head[:9]}")
        if status not in {"ahead", "behind", "identical", "diverged"}:
            raise WatchdogInputError(f"compare {base[:9]}...{head[:9]} answered status {status!r}")
        commits = payload.get("commits")
        if not isinstance(commits, list):
            raise WatchdogInputError(f"compare {base[:9]}...{head[:9]} has no `commits` list")
        return Span(status, tuple(_prs(commits)))

    def merged_pr(self, head_sha: str) -> tuple[int, str] | None:
        """``(number, merge commit)`` of the merged pull request whose head this is; ``None`` when there is none."""
        pulls = self._get(f"commits/{head_sha}/pulls")
        if not isinstance(pulls, list):
            raise WatchdogInputError(f"the pull requests of {head_sha[:9]} are {pulls!r:.200}, not a list")
        for pull in pulls:
            if isinstance(pull, dict) and pull.get("merged_at") and pull.get("head", {}).get("sha") == head_sha:
                return int(pull["number"]), _text(pull, "merge_commit_sha", f"pull request {pull['number']}")
        return None

    def has_file(self, path: str, sha: str) -> bool:
        """Whether commit ``sha`` holds the file; only GitHub's 404 says no."""
        try:
            self._get(f"contents/{quote(path)}?ref={sha}")
        except WatchdogInputError as exc:
            if "(HTTP 404)" not in str(exc):
                raise
            return False
        return True

    def failures(self, job: Job) -> Found:
        """The failures the job's log names; an unreadable log is itself one, so the job stays named and red."""
        return self._read(job)[0]

    def tested(self, job: Job) -> Tested:
        """The test files the job's log names; an unreadable log names none and proves nothing."""
        return self._read(job)[1]

    def _read(self, job: Job) -> tuple[Found, Tested]:
        if job.job_id not in self.said:
            try:
                log = self._log(f"repos/{self.repo}/actions/jobs/{job.job_id}/logs")
            except WatchdogInputError as exc:
                print(f"main-red-issue: log of job {job.job_id} ({job.name}) unreadable: {exc}", file=sys.stderr)
                self.unread.add(job.job_id)
                found, tested = Found((UNREADABLE,), precise=False), Tested()
            else:
                found, tested = parse_log(log, job.red_step), files_of(log, job.conclusion)
            self.said[job.job_id] = at_limit(found, job) if job.limit else found, tested
        return self.said[job.job_id]

    def _log(self, path: str) -> str:
        try:
            return self.gh(["api", path, ALLOW_ESCAPES])
        except WatchdogInputError as exc:
            if f"unknown flag: {ALLOW_ESCAPES}" not in str(exc):
                raise
            return self.gh(["api", path])  # a gh too old to know the flag never refused colour codes

    def all_green(self, run: Run) -> bool:
        """Whether ``run``, its jobs already read, is a complete run with every judged job green: a job it lacks ran
        under another name. GitHub calls a run with a skipped job a success too, and that job did not run."""
        return run.conclusion == "success" and TARGETED_MARK not in run.title and run.run_id not in self.cut

    def blind(self, run_id: int) -> str:
        """The names of the run's own jobs whose log could not be read, ``""`` when there is none, from what was read:
        a second listing, after the issue is written, could fail or hold the new jobs of a re-run."""
        return ", ".join(name for job_id, name in self.listed.get(run_id, {}).items() if job_id in self.unread)


def _step(steps: object, ended: Collection[str]) -> str:
    """The name of the first step with one of these conclusions, ``""`` when there is none."""
    rows = [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []
    return next((str(step.get("name") or "") for step in rows if step.get("conclusion") in ended), "")


def judged_jobs(rows: Iterable[object], run_id: int, judged: tuple[str, ...],
                read: Callable[[str], object]) -> tuple[list[Job], bool]:
    """The judged jobs that decide, and whether each judged job of the run does. ``read`` answers a repository path."""
    named = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), int):
            raise WatchdogInputError(f"run {run_id}: {row!r:.200} is not a job")
        if (name := str(row.get("name") or "").rsplit(" / ", 1)[-1]).startswith(judged):
            named.append((name, row))
    limits = stopped_at_limit([row for _, row in named], read)
    found = []
    for name, row in named:
        conclusion, limit = str(row.get("conclusion") or ""), limits.get(row["id"], "")
        if limit:
            found.append(Job(row["id"], name, "timed_out", _step(row.get("steps"), {CANCELLED}), limit))
        elif conclusion in DECISIVE:
            found.append(Job(row["id"], name, conclusion, _step(row.get("steps"), RED)))
    return found, len(found) == len(named)


def _notes(job_id: object, read: Callable[[str], object]) -> list[str]:
    """The texts GitHub annotated on one job."""
    try:
        rows = read(f"check-runs/{job_id}/annotations?per_page=100")
    except WatchdogInputError as exc:
        raise WatchdogInputError(f"why job {job_id} was cancelled is not known; the workflow's token needs "
                                 f"`checks: read` for it: {exc}") from exc
    if not isinstance(rows, list):
        raise WatchdogInputError(f"the annotations of job {job_id} are {rows!r:.200}, not a list")
    return [str(row.get("message") or "") for row in rows if isinstance(row, dict)]


def stopped_at_limit(jobs: Iterable[dict[str, object]], read: Callable[[str], object]) -> dict[object, str]:
    """The time limit each job was stopped at, by job id. Asked, one call each: the jobs cancelled inside a step, the
    first to end first, up to one that says the whole run was stopped. A run stopped by hand costs one call."""
    limits: dict[object, str] = {}
    cut = [job for job in jobs if job.get("conclusion") == CANCELLED and _step(job.get("steps"), {CANCELLED})]
    for job in sorted(cut, key=lambda job: str(job.get("completed_at") or "")):
        said = _notes(job["id"], read)
        limit = next((found[1] for text in said if (found := TIME_LIMIT.search(text))), "")
        if limit:
            limits[job["id"]] = limit
        elif any(map(RUN_STOPPED.match, said)):
            break
    return limits


def at_limit(found: Found, job: Job) -> Found:
    """The tests a stopped job's log names, if any, and the limit, under the job's name: other jobs have the same step.
    Always ``stopped``: a test the job did not reach is not a test that is green again. Without a log the limit stands
    alone, as GitHub's annotation gave it; that the log was not read is in the exit code and on stderr."""
    said = f"{job.name}: stopped at its time limit of {job.limit}, in step {job.red_step}"
    return Found((*(found.texts if found.precise else ()), said[:TEXT_LIMIT]), found.precise, stopped=True)


def _prs(commits: Iterable[object]) -> Iterable[int]:
    for row in commits:
        commit = row.get("commit") if isinstance(row, dict) else None
        message = str(commit.get("message") or "") if isinstance(commit, dict) else ""
        number = PR_NUMBER.search(message.split("\n", 1)[0])
        if number:
            yield int(number.group(1))


def _named(lines: Sequence[str]) -> Iterable[str]:
    """Every failure ruff, mypy or the size gate names, without its line number: a later push may move the line."""
    for index, line in enumerate(lines):
        if mypy := MYPY.match(line):
            yield f"mypy: {mypy.group(1)}: {mypy.group(2)}"
        elif size := SIZE.match(line):
            yield f"code size: {size.group(1)} is over {size.group(2)} lines"
        elif still_open := OPEN_SIZE.match(line):
            yield f"code size: {still_open.group(1)}"
        elif (ruff := RUFF.match(line)) and index + 1 < len(lines) and (at := RUFF_AT.match(lines[index + 1])):
            yield f"ruff {ruff.group(1)}: {at.group(1)}: {ruff.group(2)}"


def _fallback(lines: Sequence[str], red_step: str) -> str:
    """The first line of the failed step that reads like an error, else its last line, under the step's name."""
    end = next((index for index, line in enumerate(lines) if JOB_FAILED.match(line)), len(lines))
    start = next((index for index in range(end - 1, -1, -1) if lines[index].startswith("##[endgroup]")), -1)
    said = [line.removeprefix("##[error]").strip() for line in lines[start + 1:end] if line.strip()]
    line = next((text for text in said if ERRORISH.search(text)), said[-1] if said else "the log names no error")
    return f"step {red_step or 'unknown'}: {line}"


def _plain(log: str) -> list[str]:
    return [STAMP.sub("", COLOUR.sub("", line)).rstrip() for line in log.splitlines()]


def files_of(log: str, conclusion: str) -> Tested:
    """What the log proves about test files. A green job ran all of its files. A red one did when pytest stopped at its
    end: its summary is the last line before the exit code of "some tests failed", and no banner says it was cut."""
    lines = _plain(log)
    given = frozenset(match[1] for line in lines if (match := RAN_FILE.match(line)))
    if conclusion == "success":
        return Tested(given, end=True)
    red = frozenset(path for line in lines for path in RED_FILE.findall(line))
    stop = next((index for index, line in enumerate(lines) if JOB_FAILED.match(line)), len(lines))
    last = next((line for line in reversed(lines[:stop]) if line), "")
    whole = lines[stop:stop + 1] == [TESTS_FAILED] and SUMMARY.match(last) and not any(map(STOPPED.match, lines))
    return Tested(given, red, end=bool(whole and red))


def parse_log(log: str, red_step: str) -> Found:
    """The failing tests, else what ruff, mypy or the size gate names, else the failed step's first error line."""
    lines = _plain(log)
    tests = [match for line in lines for match in TEST.findall(line)]
    texts = tests or list(_named(lines))
    if texts:
        return Found(tuple(dict.fromkeys(text[:TEXT_LIMIT] for text in texts)), True, any(map(STOPPED.match, lines)))
    return Found((_fallback(lines, red_step)[:TEXT_LIMIT],), precise=False)
