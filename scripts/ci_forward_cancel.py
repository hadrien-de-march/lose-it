#!/usr/bin/env python3
"""Run one command so that cancelling its CI job still lets it print its summary.

Ported from the reference consumer (its #16601, 2026-11-01). A cancelled or timed-out job
reported nothing: a lane showed one ``F`` and died before pytest's summary could
name it. The Actions runner cancels a step by sending SIGINT to the step's TOP
process only, then SIGTERM about 7.5 s later, then kills the tree about 2.5 s
after that. A shell or a Python wrapper waiting on pytest never passes the signal
on, so pytest never sees it and writes neither its summary nor its junit report.

HOW. The step ``exec``s this script, or a wrapper calls :func:`run`, so it IS the
top process. It starts the command with the default SIGINT disposition and
forwards the FIRST INT or TERM as one SIGINT (a second one would interrupt
pytest's own summary). It then waits and returns the command's status, or
128 + N for a command killed by signal N.

It never kills anything: if the summary outlasts the runner's grace, the runner's
final kill still applies.
"""
from __future__ import annotations

import signal
import subprocess
import sys
from collections.abc import Mapping
from types import FrameType


def run(command: list[str], env: Mapping[str, str] | None = None) -> int:
    """Run ``command`` to its end, forwarding the first INT or TERM to it as one SIGINT."""
    child = subprocess.Popen(command, env=env)
    forwarded = False

    def forward(signum: int, _frame: FrameType | None) -> None:
        nonlocal forwarded
        name = signal.Signals(signum).name
        if forwarded:
            print(f"ci-forward-cancel: {name} received; SIGINT was already sent to pid {child.pid}", flush=True)
            return
        forwarded = True
        print(f"ci-forward-cancel: {name} received; sending SIGINT to pid {child.pid} so it can report", flush=True)
        child.send_signal(signal.SIGINT)

    previous = {signum: signal.signal(signum, forward) for signum in (signal.SIGINT, signal.SIGTERM)}
    try:
        status = child.wait()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    return 128 - status if status < 0 else status


def main(argv: list[str]) -> int:
    if not argv:
        print("ci-forward-cancel: usage: ci_forward_cancel.py <command> [args...]", file=sys.stderr)
        return 64
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
