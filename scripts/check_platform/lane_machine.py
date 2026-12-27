"""Whether a merge-gating job over its bound ran on a machine slower than the scaler's speed floor.

The CI scaler scores every machine it starts. One that is slower than the floor is replaced, unless no replacement can
be paid for: then it serves, and the scaler logs that once (``box speed: verdict=served score=.. floor=.. ..
box=<name>: <why>``). A runner registers under its machine's name, so the job record names the line. ``ci_pr_lane_wall``
shows it beside a job over the bound and in its action. The grade stays: the wall is what the author of the PR waited.

The log is ``check_platform.gate_starvation.scaler_log``; a board without it shows nothing, and neither does a job that
started before its machine was scored. It is read only when a job is over the bound.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from check_platform.context import Context, expand, parse_instant

#: The scaler's own line for a machine that serves under the floor (``hcloud_ci_scaler_speed_gate.score_line``).
_SERVED = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) hcloud-ci-scaler: box speed: verdict=served "
                     r"score=(\d+(?:\.\d+)?) floor=(\d+(?:\.\d+)?) .*?\bbox=([A-Za-z0-9_.-]+)")
_MARK = "verdict=served "


def served_slow(lines: Iterable[str]) -> dict[str, tuple[float, str]]:
    """``{machine: (when it was scored, what to say of it)}`` for every one the scaler let serve under the floor."""
    slow: dict[str, tuple[float, str]] = {}
    for match in (_SERVED.search(line) for line in lines if _MARK in line):
        if match is not None:
            scored, score, floor, box = match.groups()
            try:
                when = parse_instant(scored).timestamp()
            except ValueError as exc:
                raise ValueError(f"no instant {scored!r} in the line of {box}: {exc}") from exc
            slow[box] = (when, f"on a machine under the speed floor ({box}: {float(score):.0f} of {float(floor):.0f})")
    return slow


def slow_machines(ctx: Context, runners: Mapping[int, tuple[str, float]]) -> tuple[dict[int, str], str]:
    """``{job id: what to say of its machine}`` for the jobs of ``runners`` (job id -> the runner's name and the job's
    start) whose machine was scored slow before they started, and the reason when the declared log cannot be read: that
    is said in the row and hides no wall."""
    declared = ctx.board.gate_starvation
    if declared is None or not runners:
        return {}, ""
    path = expand(declared.scaler_log, ctx.home)
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            slow = served_slow(handle)
    except (OSError, ValueError) as exc:
        cause = exc.strerror if isinstance(exc, OSError) else exc
        return {}, f", machine speed unreadable ({path}: {type(exc).__name__}: {cause})"
    return {job_id: slow[runner][1] for job_id, (runner, started) in runners.items()
            if runner in slow and slow[runner][0] < started}, ""


def advice(machine: str | None) -> str:
    """The end of the row's action for a job that ran on such a machine."""
    return "" if machine is None else (f"; it ran {machine}: first compare it with the same job on a machine over the "
                                       "floor, a slow machine is not cured in the tests")
