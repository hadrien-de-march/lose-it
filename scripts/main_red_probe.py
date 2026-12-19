#!/usr/bin/env python3
"""The I/O half of main-red attribution: git, the failed-job log, and the probe.

Everything here touches the outside world -- ``git`` in the checkout, ``gh``
for the failed-step log, ``pytest`` in a throwaway DETACHED worktree per probe
(never a checkout of the caller's tree, which may be a shared one). The
decision lives in :mod:`main_red_bisect`; the driver is ``main_red_attribute.py``.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_red_attribution import (  # noqa: E402
    LandedChange,
    ProbeDiagnostic,
    ProbeResult,
    parse_first_parent_log,
    tail,
)
from main_red_junit import junit_verdict  # noqa: E402


def _git(args: list[str], *, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"git command failed in {cwd}: {' '.join(args)!r} "
            f"exit_code={result.returncode} stdout={result.stdout!r} "
            f"stderr={result.stderr!r}",
        )
    return result


def require_commit(sha: str, *, repo_root: Path) -> None:
    """Fail loud when a SHA the bisect needs is not in this checkout.

    A shallow clone is the normal state of an Actions checkout, and a missing
    commit there would otherwise surface as an empty candidate range — which
    renders as the perfectly plausible "nothing landed in the range" instead of
    "this job cannot see the history it is reasoning about".
    """
    probe = _git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo_root, check=False)
    if probe.returncode != 0:
        raise RuntimeError(
            f"commit {sha} is not present in the checkout at {repo_root} — the "
            f"attribution job needs full history (`fetch-depth: 0`) to bisect. "
            f"git said: {probe.stderr.strip()!r}",
        )


def first_parent_range(
    *, good_sha: str, bad_sha: str, repo_root: Path,
) -> tuple[LandedChange, ...]:
    """The landed changes in ``good_sha..bad_sha``, oldest first."""
    result = _git(
        ["log", "--first-parent", "--format=%H\x1f%s", f"{good_sha}..{bad_sha}"],
        cwd=repo_root,
    )
    return parse_first_parent_log(result.stdout)


LOG_ABSENT_RE = re.compile(r"log not found(?:\s*:\s*(?P<job>\d+))?", re.IGNORECASE)
"""``gh``'s signature for "GitHub does not serve this job's log".

Measured verbatim on a donor run: ``log not found: <job id>``. Deliberately NARROW — it is the discriminator between an
ORDINARY absence and an anomaly, so an auth failure, a network failure or a
malformed response must not be able to match it and must keep raising.
"""


class JobLogUnavailableError(RuntimeError):
    """GitHub no longer serves the failed job's log for this run.

    An EXPECTED condition, not an anomaly: log retention expires and a reaped
    or cancelled job may never have uploaded one. Carried as its own exception
    type so the driver can degrade to the NAMED REFUSAL the workflow advertises
    instead of dying and leaving the rolling alert with no culprit AND no
    reason.
    """

    def __init__(self, *, repo: str, run_id: int, job_id: str | None, detail: str):
        self.repo = repo
        self.run_id = run_id
        self.job_id = job_id
        self.detail = detail
        job = f"job {job_id}" if job_id is not None else "the failing job"
        super().__init__(
            f"GitHub no longer serves the log of {job} in run {run_id} "
            f"({repo}): {detail!r}",
        )

    def refusal_reason(self) -> str:
        """The refusal, as the rolling issue will read it."""
        job = f"job `{self.job_id}`" if self.job_id is not None else "the failing job"
        return (
            f"GitHub no longer serves the failed-step log of {job} in "
            f"[run {self.run_id}](https://github.com/{self.repo}/actions/runs/"
            f"{self.run_id}) (`gh` said {self.detail!r}), so there are no "
            f"`FAILED <nodeid>` lines to bisect on. Log retention expires and "
            f"a reaped or cancelled job may never have uploaded one, so this "
            f"is an expected absence rather than a fault — but it means this "
            f"red cannot be attributed to a landed commit, and the candidate "
            f"range below is the whole of the answer"
        )


def failing_job_log(*, repo: str, run_id: int) -> str:
    """The failed steps' logs for one run, as text.

    ``--log-failed`` rather than ``--log``: the failing steps are the only place
    a ``FAILED <nodeid>`` line lives, and a full run log is tens of megabytes.

    Raises :class:`JobLogUnavailableError` when GitHub simply has no log to
    serve, and ``RuntimeError`` for every OTHER failure — auth, network, a
    malformed response. The two must not be lumped together: one is an
    expected absence that still owes the reader a refusal, the other is an
    anomaly that must stay loud.
    """
    result = subprocess.run(
        ["gh", "run", "view", str(run_id), "--repo", repo, "--log-failed"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode == 0:
        return result.stdout
    absent = LOG_ABSENT_RE.search(result.stderr)
    if absent is not None:
        raise JobLogUnavailableError(
            repo=repo, run_id=run_id, job_id=absent.group("job"),
            detail=result.stderr.strip(),
        )
    raise RuntimeError(
        f"could not read the failed-step logs of run {run_id} in {repo}: "
        f"exit_code={result.returncode} stderr={result.stderr!r}. Without "
        f"them there are no node ids to bisect on.",
    )



def _print_probe_diagnostic(diagnostic: ProbeDiagnostic) -> None:
    """Print the probe verdict AND its captured stream tails to the workflow log.

    ``diagnostic.label()`` alone names the SHA, verdict, exit code and cause —
    but drops both captured streams, so an import-related collection failure
    logged only the generic exit-2 "INTERRUPTED" explanation where the missing
    module name and traceback were already captured and bounded by
    :func:`tail`. The workflow log is the
    first place an operator looks, and it must carry the same context that
    already reaches the posted issue comment (``_diagnostic_lines`` in
    ``main_red_attribution_report.py``).
    """
    print(f"main-red-attribute: probe {diagnostic.label()}")
    for stream, text in (
        ("stdout", diagnostic.stdout_tail), ("stderr", diagnostic.stderr_tail),
    ):
        if text.strip():
            print(f"main-red-attribute: probe {diagnostic.sha[:9]} {stream} tail:")
            print(text)


class ProbeRunner:
    """Run the reported failing node ids at one SHA, KEEPING the diagnosis.

    A DETACHED worktree per probe, never a checkout of the caller's tree: this
    may run in a shared repository, and switching a shared checkout's branch is
    forbidden there.

    Satisfies :data:`main_red_attribution.Probe` — it is callable with a SHA and
    answers a :class:`ProbeResult` — while also appending a
    :class:`ProbeDiagnostic` per call to :attr:`diagnostics`. The bisect needs
    only the verdict; the human reading the refusal needs the exit code, the
    cause and both streams, and a bare ``UNRUNNABLE`` erases them.
    """

    def __init__(
        self, *, repo_root: Path, node_ids: list[str], pytest_command: list[str],
        rel_rootdir: str, timeout_seconds: float,
    ) -> None:
        self._repo_root = repo_root
        self._node_ids = node_ids
        self._pytest_command = pytest_command
        self._rel_rootdir = rel_rootdir
        self._timeout_seconds = timeout_seconds
        self.diagnostics: list[ProbeDiagnostic] = []

    def __call__(self, sha: str) -> ProbeResult:
        with tempfile.TemporaryDirectory(prefix="main-red-probe-") as tmp:
            tree = Path(tmp) / "tree"
            _git(["worktree", "add", "--detach", str(tree), sha], cwd=self._repo_root)
            try:
                return self._measure(sha, tree)
            finally:
                self._remove_worktree(sha, tree)

    def _measure(self, sha: str, tree: Path) -> ProbeResult:
        """Run the probe and judge it from its JUnit report, never from the exit code alone."""
        report = tree.parent / "probe-junit.xml"
        try:
            completed = subprocess.run(
                [*self._pytest_command, f"--junitxml={report}", *self._node_ids],
                cwd=str(tree / self._rel_rootdir), capture_output=True,
                text=True, check=False, timeout=self._timeout_seconds,
            )
        except subprocess.TimeoutExpired as expired:
            return self._record(
                sha=sha, result=ProbeResult.UNRUNNABLE, exit_code=None,
                reason=f"the probe TIMED OUT after {self._timeout_seconds}s",
                stdout=_decode(expired.stdout), stderr=_decode(expired.stderr),
            )
        result, reason = junit_verdict(report, self._node_ids, completed.returncode)
        return self._record(
            sha=sha, result=result, exit_code=completed.returncode, reason=reason,
            stdout=completed.stdout, stderr=completed.stderr,
        )

    def _record(
        self, *, sha: str, result: ProbeResult, exit_code: int | None,
        reason: str, stdout: str, stderr: str,
    ) -> ProbeResult:
        diagnostic = ProbeDiagnostic(
            sha=sha, result=result, reason=reason, exit_code=exit_code,
            stdout_tail=tail(stdout), stderr_tail=tail(stderr),
        )
        self.diagnostics.append(diagnostic)
        _print_probe_diagnostic(diagnostic)
        return result

    def _remove_worktree(self, sha: str, tree: Path) -> None:
        """A cleanup that fails STOPS the run — it never passes unnoticed.

        ``check=False`` here used to swallow it. A worktree this driver failed
        to remove stays registered in ``repo_root``, so every LATER probe in
        the same bisect can be refused by git or can run against a tree this
        process no longer controls — an unmeasurable commit rendered as a
        measurement, which is the one thing this whole mechanism exists to
        prevent.
        """
        removal = _git(
            ["worktree", "remove", "--force", str(tree)],
            cwd=self._repo_root, check=False,
        )
        if removal.returncode != 0:
            raise RuntimeError(
                f"the probe worktree for {sha} at {tree} could NOT be removed: "
                f"exit_code={removal.returncode} stdout={removal.stdout!r} "
                f"stderr={removal.stderr!r}. A leaked worktree makes every "
                f"later probe in this bisect unreliable, so the run stops here "
                f"rather than attributing on a tree it no longer controls.",
            )


def _decode(stream: str | bytes | None) -> str:
    """``TimeoutExpired`` carries bytes or ``None``; the diagnostic wants text."""
    if stream is None:
        return ""
    if isinstance(stream, bytes):
        return stream.decode("utf-8", errors="replace")
    return stream



def make_probe(
    *, repo_root: Path, node_ids: list[str], pytest_command: list[str],
    rel_rootdir: str, timeout_seconds: float,
) -> ProbeRunner:
    """Build the probe: run ``node_ids`` at one SHA in a throwaway worktree."""
    return ProbeRunner(
        repo_root=repo_root, node_ids=node_ids, pytest_command=pytest_command,
        rel_rootdir=rel_rootdir, timeout_seconds=timeout_seconds,
    )


__all__ = [
    "JobLogUnavailableError",
    "ProbeRunner",
    "failing_job_log",
    "first_parent_range",
    "make_probe",
    "require_commit",
]
