#!/usr/bin/env python3
"""Thin client from ``ci-host-semaphore.py run`` into the host compute pool.

Loaded by the sibling ``ci-host-semaphore.py`` only when a shared compute pool
is configured on this host (hstack#1749 PR 3). It owns the seven things that
path needs beyond the flock semaphore:

* ``resolve_cpu`` -- ``--cpu auto`` is the LESSER of this host's cores and the
  pool's usable CPU (``capacity.cpu - reserve.cpu`` in the pool config). A
  request larger than usable capacity can never be admitted, so asking for
  every core on a 16-core host whose pool reserves 4 was an instant exit 75
  (``gated-pytest.sh -n auto`` requested 16 of 12 usable). An unreadable config
  is refused loudly, never guessed.
* ``wait_budget`` -- the admission wait is charged to the lane's OWN job
  budget (ported from QTP's ``ci_compute_pool.wait_budget``). When the lane
  publishes its start clock (``CI_LANE_START_EPOCH_FILE``) and timeout
  (``CI_LANE_TIMEOUT_MINUTES``), the wait is cut so that what is left of the
  job after it still holds ``HSTACK_CI_HOST_SEMAPHORE_JOB_RESERVE_SECONDS``
  (default 600). Without a clock the configured wait is used as is.
* ``annotate_admission_refused`` -- a refused lane fails loud (operator ruling
  2026-09-28 on hstack#1749) and reads as a refusal, not a test failure.
* ``run_with_proof`` -- exit 75 alone does NOT prove a refusal: the pool passes
  a payload's own status through, and a payload may exit 75 itself (#2271).
  The command is launched behind a one-line stamp written by the process that
  is about to ``exec`` it, so "75 and no stamp" means it provably never
  started, and only that is annotated as a refusal. "75 after the stamp" is
  reported as what it is: the command, or the pool mid-run, ended it.
* ``publish_refusal`` -- a PROVEN refusal is also written where a workflow can
  read it (hstack#2972): the step output ``admission_refused=true`` and a
  job-summary block. A refusal is not a test result, and a check rollup shows
  exit 75 exactly like a failing test; the output is what lets a verdict job
  report the lane as NOT RUN instead of red. Only the proven case writes it: a
  configuration error or a command that itself exited 75 stays a plain failure.
* ``inherited_cpu`` -- inside an enclosing admission, ``--cpu auto`` runs at
  that admission's CPU as ``host-compute verify-admission`` authenticates it
  (never host cores, pool capacity or an unchecked env value); unverifiable
  is refused.
* ``supervise`` -- runs the pool client as a CHILD (the semaphore used to
  ``exec`` it) so the exit status can be read and annotated, forwarding
  TERM/INT/HUP so a directed cancel still reaches the admitted payload.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from types import FrameType

#: The fleet's "admission refused / try later" status; never a pytest status.
ADMISSION_REFUSED = 75
RESERVE_ENV = "HSTACK_CI_HOST_SEMAPHORE_JOB_RESERVE_SECONDS"
DEFAULT_JOB_RESERVE_SECONDS = 600
#: The step output a PROVEN refusal sets to ``true``; a workflow reads it to report the lane as not run.
REFUSED_OUTPUT = "admission_refused"
#: What to do about a refusal. The client cannot see which kind host-compute printed, so it names both: a
#: request above usable capacity is refused forever, and only a smaller request or profile fixes it (hstack#3928).
RERUN_ADVICE = ("The host-compute REFUSING line above says why. If it says the request exceeds usable capacity, "
                "it can never be admitted and a rerun will not help: lower the request (for example "
                "`ci_quality_gate_cpu`) or the host's pool profile. Otherwise it names the holders; rerun this "
                "exact job once they free.")
CLOCK_FILE_ENV = "CI_LANE_START_EPOCH_FILE"
CLOCK_MINUTES_ENV = "CI_LANE_TIMEOUT_MINUTES"
FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
# ``touch``, not a redirection on the ``:`` builtin: a failed special-builtin
# redirection terminates a POSIX sh outright instead of reaching ``exit 70``.
PROOF_SCRIPT = (
    'if ! touch "$1"; then echo "ci-host-semaphore: could not stamp the run proof at $1 -- '
    'refusing to launch the command unprovably." >&2; exit 70; fi; shift; exec "$@"'
)
#: Bound on the one verify-admission call; it takes the queue mutex briefly and nothing else.
VERIFY_TIMEOUT_SECONDS = 120


def _integer(raw: str, name: str) -> int:
    try:
        return int(raw.strip())
    except ValueError:
        raise ValueError(f"{name}: expected an integer; observed {raw!r}") from None


def _config_cpu(row: object, field: str, config: Path) -> int:
    section = row.get(field) if isinstance(row, dict) else None
    value = section.get("cpu") if isinstance(section, dict) else None
    if type(value) is not int or value < 0:
        raise ValueError(f"{config}: {field}.cpu must be an integer >= 0; observed {value!r}")
    return value


def usable_cpu(config: Path) -> int:
    """The pool's usable CPU: ``capacity.cpu - reserve.cpu``, read from ``config``."""
    try:
        row = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read the pool's usable CPU from {config}: {exc}") from exc
    capacity, reserve = _config_cpu(row, "capacity", config), _config_cpu(row, "reserve", config)
    if capacity - reserve < 1:
        raise ValueError(f"{config}: usable CPU is capacity.cpu {capacity} - reserve.cpu {reserve} < 1")
    return capacity - reserve


def resolve_cpu(spec: str, cores: int | None, config: Path) -> int:
    """``auto`` -> min(cores, usable); a number is returned as declared."""
    if spec != "auto":
        return _integer(spec, "--cpu")
    if cores is None or cores < 1:
        raise ValueError(f"--cpu auto: this host reports no usable core count (observed {cores!r})")
    usable = usable_cpu(config)
    chosen = min(cores, usable)
    print(f"ci-host-semaphore: --cpu auto -> {chosen} (host cores {cores}, pool usable cpu {usable} "
          f"from {config})", file=sys.stderr, flush=True)
    return chosen


def inherited_cpu(executable: Path, config: Path, kind: str) -> int:
    """The enclosing admission's CPU, as ``host-compute verify-admission`` authenticates it."""
    argv = [str(executable), "verify-admission", "--config", str(config), "--class", kind]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=VERIFY_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"cannot verify the inherited admission ({' '.join(argv)}): {exc}") from exc
    try:
        row = json.loads(done.stdout) if done.returncode == 0 else None
    except ValueError:
        row = None
    resources = row.get("resources") if isinstance(row, dict) and row.get("verified") is True else None
    cpu = resources.get("cpu") if isinstance(resources, dict) else None
    if type(cpu) is not int or cpu < 1:
        raise ValueError(f"the inherited admission's CPU could not be verified by {' '.join(argv)}: "
                         f"exit {done.returncode}, stdout {done.stdout.strip()!r}, stderr {done.stderr.strip()!r}")
    return cpu


def _lane_clock(env: Mapping[str, str], now: float) -> tuple[int, int, int] | None:
    clock, minutes = env.get(CLOCK_FILE_ENV), env.get(CLOCK_MINUTES_ENV)
    if clock is None and minutes is None:
        return None
    if not clock or not minutes:
        raise ValueError(f"admission wait budget needs BOTH {CLOCK_FILE_ENV} and {CLOCK_MINUTES_ENV}; "
                         f"observed {CLOCK_FILE_ENV}={clock!r}, {CLOCK_MINUTES_ENV}={minutes!r}")
    try:
        started = _integer(Path(clock).read_text(encoding="utf-8"), f"{CLOCK_FILE_ENV} {clock}")
    except OSError as exc:
        raise ValueError(f"cannot read the lane start clock {clock}: {exc}") from exc
    duration = _integer(minutes, CLOCK_MINUTES_ENV) * 60
    reserve = _integer(env.get(RESERVE_ENV, str(DEFAULT_JOB_RESERVE_SECONDS)), RESERVE_ENV)
    if started <= 0 or duration <= 0 or reserve < 0 or started > now:
        raise ValueError(f"invalid lane clock for admission: start {started} (file {clock}), "
                         f"{duration}s job, {reserve}s reserve, now {int(now)}")
    return started, duration, reserve


def wait_budget(base: int, env: Mapping[str, str] = os.environ, clock: Callable[[], float] = time.time) -> int:
    """The admission wait, cut so it can never spend the lane's reserved tail."""
    if base < 1:
        raise ValueError(f"admission wait must be a positive number of seconds; observed {base}")
    now = clock()
    lane = _lane_clock(env, now)
    if lane is None:
        return base
    started, duration, reserve = lane
    budget = min(base, max(1, int(started + duration - now - reserve)))
    if budget < base:
        print(f"ci-host-semaphore: admission wait {base}s cut to {budget}s by the lane clock "
              f"({duration}s job started at {started}, {reserve}s reserved)", file=sys.stderr, flush=True)
    return budget


def annotate_admission_refused(label: str, detail: str, env: Mapping[str, str] = os.environ) -> None:
    """Say, unmistakably, that exit 75 is a refusal and that nothing ran (QTP #10382)."""
    one_line = " ".join(detail.split())
    print(f"ci-host-semaphore: ADMISSION REFUSED for {label}: {one_line} -- exit {ADMISSION_REFUSED}, "
          "NO part of the command ran. The host-compute REFUSING line above names the arithmetic and the "
          "holders.", file=sys.stderr, flush=True)
    if env.get("GITHUB_ACTIONS") == "true":
        print(f"::error title=HOST ADMISSION REFUSED (not a test failure)::{label}: {one_line} -- NO test ran "
              f"in this job. {RERUN_ADVICE}", flush=True)


def publish_refusal(label: str, config: Path, env: Mapping[str, str] = os.environ) -> None:
    """Write a PROVEN refusal where a workflow reads it: the step output and the job summary (hstack#2972)."""
    if env.get("GITHUB_ACTIONS") != "true":
        return
    summary = (f"## HOST ADMISSION REFUSED: `{label}` did NOT run\n\nThe shared compute pool (`{config}`) refused "
               f"admission, so NO part of the command ran (exit {ADMISSION_REFUSED}). This is a capacity refusal, "
               f"not a test result. {RERUN_ADVICE}\n")
    for name, text in (("GITHUB_OUTPUT", f"{REFUSED_OUTPUT}=true\n"), ("GITHUB_STEP_SUMMARY", summary)):
        target = env.get(name)
        if not target:
            continue
        try:
            with open(target, "a", encoding="utf-8") as handle:
                handle.write(text)
        except OSError as exc:
            # Loud, not fatal: without the output the lane reads as a plain failure, which is the safe reading.
            print(f"ci-host-semaphore: could not record the admission refusal in ${name} ({target}): {exc}. "
                  f"The job still exits {ADMISSION_REFUSED} and reads as a FAILURE, not as not-run.",
                  file=sys.stderr, flush=True)


def supervise(argv: list[str]) -> int:
    """Run ``argv`` as a child in this process group, forwarding cancellation signals to it."""
    child = subprocess.Popen(argv)

    def forward(signum: int, _frame: FrameType | None) -> None:
        if child.poll() is None:
            child.send_signal(signum)

    saved = {sig: signal.signal(sig, forward) for sig in FORWARDED_SIGNALS}
    try:
        status = child.wait()
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)
    return status if status >= 0 else 128 - status


def proven(command: list[str], marker: Path) -> list[str]:
    """``command``, launched so that ``marker`` exists exactly when it has started."""
    return ["/bin/sh", "-c", PROOF_SCRIPT, "ci-host-semaphore-runner", str(marker), *command]


def report_exit(label: str, status: int, started: bool, config: Path) -> None:
    """Explain an exit 75: a refusal only when the command provably never started (#2271)."""
    if status != ADMISSION_REFUSED:
        return
    if not started:
        annotate_admission_refused(label, f"the shared compute pool ({config}) refused admission")
        publish_refusal(label, config)
        return
    print(f"ci-host-semaphore: {label} exited {ADMISSION_REFUSED} AFTER the command started, so this is NOT an "
          f"admission refusal: the command itself exited {ADMISSION_REFUSED}, or the pool ended it mid-run "
          "(any host-compute line above says which).", file=sys.stderr, flush=True)


def run_with_proof(prefix: list[str], command: list[str], label: str, config: Path) -> int:
    """Run ``prefix + command`` under :func:`supervise` and report its exit status honestly."""
    proof_dir = Path(tempfile.mkdtemp(prefix="ci-host-semaphore-proof-"))
    marker = proof_dir / "command-started"
    try:
        status = supervise([*prefix, *proven(command, marker)])
        started = marker.exists()
    finally:
        try:
            shutil.rmtree(proof_dir)
        except OSError as exc:
            print(f"ci-host-semaphore: could not remove the run-proof directory {proof_dir}: {exc}",
                  file=sys.stderr, flush=True)
    report_exit(label, status, started, config)
    return status
