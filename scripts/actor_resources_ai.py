#!/usr/bin/env python3
"""The Claude side of the AI column of ``actor_resources.py`` (Codex and Grok: ``actor_resources_meters``).

Claude is read by ``claude_usage_burn``'s own scanner and calibration, never a second formula: per session,
effective tokens over the window, divided by the same tokens-per-percent the ``gauge`` prints (the measured
calibration, else the 2026-10-23 fit). Subagent transcripts sit under their parent session's directory, so they
count in that session. A session maps to a repo through the project directory its transcripts live in, which
encodes the working directory the session was started in (every character outside ``[A-Za-z0-9]`` reads ``-``).

The scan reads every transcript touched in the window whole, which took 52 s on the loaded Mac it was written on.
It therefore runs as a CHILD of the measure (this file, ``--hours H``), started first and collected by a thread
BESIDE the other readings, under a deadline that starts with it (``collect_beside``): past it the child is stopped and the Claude cells read UNMEASURED with the flag that would wait longer,
never a partial sum.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypeVar

import actor_resources_procs as proc_reader

#: The phase name the measure's total deadline cuts when the Claude scan or a Codex or Grok meter runs out of it.
AI_PHASE = "the AI scans"
_ENCODE = re.compile(r"[^A-Za-z0-9]")
_STDERR_TAIL = 300
T = TypeVar("T")


@dataclass(frozen=True)
class Session:
    project: str
    session: str
    repo: str
    percent_per_hour: float
    calls: int


@dataclass(frozen=True)
class ClaudeAi:
    """``note`` is empty when measured; otherwise the cells read UNMEASURED and it says why."""

    sessions: tuple[Session, ...]
    hours: float
    note: str = ""
    rate_note: str = ""
    #: True only when the scan was stopped at its deadline, never for an ``incomplete`` answer (hstack#5760).
    timed_out: bool = False


def encode_project(path: str) -> str:
    """The transcript directory name Claude Code derives from a working directory."""
    return _ENCODE.sub("-", path)


def repo_of_project(project: str, roots: Sequence[tuple[str, str]]) -> str | None:
    """The repo of the LONGEST root whose encoded path is the project name or a ``-`` prefix of it."""
    best: tuple[int, str] | None = None
    for root, repo in roots:
        encoded = encode_project(root.rstrip("/"))
        if (project == encoded or project.startswith(encoded + "-")) and (best is None or len(encoded) > best[0]):
            best = (len(encoded), repo)
    return best[1] if best else None


def start_scan(hours: float, root: str | None, state_file: str | None) -> subprocess.Popen[str]:
    """Start the transcript scan as a child process; ``collect`` reads it under the deadline."""
    argv = [sys.executable, str(Path(__file__).resolve()), "--hours", f"{hours:g}"]
    argv += ["--root", root] if root else []
    argv += ["--state-file", state_file] if state_file else []
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def parse_scan(text: str, hours: float, roots: Sequence[tuple[str, str]], other: str) -> ClaudeAi:
    """The child's JSON answer as sessions mapped to repos; an answer of another shape is refused."""
    try:
        payload = json.loads(text)
        if payload.get("incomplete"):
            return ClaudeAi((), hours, f"UNMEASURED: {payload['incomplete']}")
        sessions = tuple(
            Session(str(row["project"]), str(row["session"]), repo_of_project(str(row["project"]), roots) or other,
                    float(row["percent_per_hour"]), int(row["calls"]))
            for row in payload["sessions"])
        return ClaudeAi(sessions, hours, rate_note=str(payload["rate_note"]))
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise RuntimeError(f"actor_resources_ai: unreadable scan answer ({exc!r}): {text[:200]!r}") from exc


def _forward(err: str | None) -> None:
    """The scan child's stderr (its cache diagnostics) on this command's own stderr, never into the JSON payload."""
    if err:
        sys.stderr.write(err)


def collect(child: subprocess.Popen[str], seconds: float, hours: float, roots: Sequence[tuple[str, str]],
            other: str) -> ClaudeAi:
    """The Claude sessions of the window, or UNMEASURED when the scan passes its deadline."""
    try:
        out, err = child.communicate(timeout=max(seconds, 0.0))
    except subprocess.TimeoutExpired:
        child.kill()  # this command's own child, never another actor's process
        _, late_err = child.communicate()
        _forward(late_err)  # the scan's own cache warning may be why it ran out of time
        return ClaudeAi((), hours, "UNMEASURED: the transcript scan (claude_usage_burn) did not finish before the "
                                   "--ai-seconds deadline; rerun with a larger --ai-seconds", timed_out=True)
    if child.returncode != 0:
        raise RuntimeError(f"actor_resources_ai: the transcript scan failed (exit {child.returncode}): "
                           f"{err.strip()[-_STDERR_TAIL:]}")
    _forward(err)
    return parse_scan(out, hours, roots, other)


def collect_beside(child: subprocess.Popen[str], seconds: float, hours: float, roots: Sequence[tuple[str, str]],
                   other: str, work: Callable[[], T], *, total_end: float | None = None) -> tuple[T, ClaudeAi]:
    """Run ``work`` while the scan is collected BESIDE it, under a deadline that starts now, never after ``work``.

    So a scan that finished in time is kept however long ``work`` takes, and one past its deadline is stopped
    while ``work`` is still running. If ``work`` raises, the child is stopped and the error goes up unchanged.
    ``total_end`` is the measure's total's absolute end: the deadline never passes it, and it is fixed BEFORE the
    collector is built, so time spent building it is charged, never granted again (hstack#5768)."""
    collector: ThreadPoolExecutor | None = None
    try:
        end = time.monotonic() + seconds  # absolute: a collector thread scheduled late never waits past it
        end = end if total_end is None else min(end, total_end)
        collector = ThreadPoolExecutor(max_workers=1)  # inside the guard: a thread the OS refuses still stops the child
        scan = collector.submit(lambda: collect(child, end - time.monotonic(), hours, roots, other))
        done = work()
        return done, scan.result()
    finally:
        if child.poll() is None:
            child.kill()  # this command's own child only; the collector's communicate() then returns
        if collector is not None:
            collector.shutdown(wait=True)
        child.wait()  # reaped only once the collector is done, never beside its communicate()


def collect_within(args: argparse.Namespace, total: proc_reader.Total, roots: Sequence[tuple[str, str]], other: str,
                   work: Callable[[], T]) -> tuple[T, ClaudeAi]:
    """``collect_beside`` under what is left of the measure's ``total`` as well as ``--ai-seconds``, the allowance
    read right before the child starts and again right before it is collected, so setup time counts. A total
    already spent starts NO child: the Claude cells read UNMEASURED naming it, ``work`` still runs, and the AI
    scans are cut. The scan is cut too when it passed a deadline the total set (hstack#5760)."""
    seconds, flag = total.bound(args.ai_seconds, "--ai-seconds", AI_PHASE)
    if seconds <= 0:  # no time at all, whichever flag set it: no child is started only to be killed
        if flag == proc_reader.TOTAL_SECONDS_FLAG:
            total.record_cut(AI_PHASE)
        return work(), ClaudeAi((), args.ai_hours, f"UNMEASURED: the transcript scan was not started, no time "
                                                   f"remained under {flag}")
    child = start_scan(args.ai_hours, args.ai_root, args.ai_state_file)
    end, flag = total.phase_end(args.ai_seconds, "--ai-seconds")  # the end and its flag from one reading
    done, claude = collect_beside(child, end - proc_reader.now(), args.ai_hours, roots, other, work, total_end=end)
    if claude.timed_out and flag == proc_reader.TOTAL_SECONDS_FLAG:  # a larger --ai-seconds would not help
        total.record_cut(AI_PHASE)
        claude = replace(claude, note=f"UNMEASURED: the transcript scan (claude_usage_burn) did not finish within "
                                      f"the {flag} deadline of the whole measure")
    return done, claude


def scan_payload(hours: float, root: str, state_file: str, now: datetime | None = None) -> dict[str, object]:
    """What the child prints: per (project, session), the fitted % of the weekly limit per hour."""
    from claude_usage_burn_cmds import _load_calibration  # the gauge's own rate: measured, else the fit
    from claude_usage_burn_model import Weights
    from claude_usage_burn_scan import aggregate, scan

    end = now or datetime.now(UTC)
    start = end - timedelta(hours=hours)
    result = scan(Path(root).expanduser(), start, end, end)
    if result.uncounted():
        return {"incomplete": f"{result.uncounted()} transcript record(s) could not be counted, first at "
                              f"{result.uncounted_at[:1]} ({result.scan_line()})"}
    weights = Weights()
    _state, rate, rate_note = _load_calibration(argparse.Namespace(state_file=state_file, weights=weights), end)
    if rate is None:
        return {"incomplete": "claude_usage_burn has no tokens-per-percent rate at the default weights"}
    agg = aggregate(result.calls, start, end)
    sessions = [{"project": project, "session": session, "calls": piece.total.calls,
                 "percent_per_hour": piece.total.effective(weights) / rate / hours}
                for (project, session), piece in sorted(agg.sessions.items())]
    return {"hours": hours, "rate_note": rate_note, "sessions": sessions, "scan": result.scan_line()}


def main(argv: list[str] | None = None) -> int:
    from claude_usage_burn_model import DEFAULT_ROOT, DEFAULT_STATE_FILE, BurnError

    parser = argparse.ArgumentParser(description="per-session Claude %/h of the weekly limit, as JSON")
    parser.add_argument("--hours", type=float, required=True)
    parser.add_argument("--root", default=DEFAULT_ROOT)
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    args = parser.parse_args(argv)
    if args.hours <= 0:
        parser.error(f"--hours {args.hours!r} must be above 0")
    try:
        payload = scan_payload(args.hours, args.root, args.state_file)
    except BurnError as exc:
        print(f"actor_resources_ai: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    from claude_usage_burn_cache import install_or_note  # here: tests import this module, no process-wide cache

    install_or_note()
    sys.exit(main())
