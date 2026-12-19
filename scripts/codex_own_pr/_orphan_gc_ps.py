"""``ps`` process-table probes for orphan-GC.

Split out of ``_orphan_gc.py`` (hstack#1489 size cap). The timeout is a
parameter: ``_orphan_gc`` evaluates ``HSTACK_ORPHAN_GC_PS_TIMEOUT_SECONDS`` at its
own import time and its ``_probe_pid_cmdline`` / ``_probe_pid_started_at``
wrappers (the monkeypatch seams) pass it in.
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime

from codex_own_pr._orphan_gc_records import PidCmdlineProbe, PidStartedAtProbe


def _nonzero_ps_error(returncode: int, stdout: str, stderr: str) -> str | None:
    """Describe a non-zero ``ps`` exit; ``None`` means "no row" (the PID is gone)."""
    if not stdout and not stderr:
        return None
    details = [f"ps exited {returncode}"]
    if stderr:
        details.append(f"stderr={stderr!r}")
    if stdout:
        details.append(f"stdout={stdout!r}")
    return "; ".join(details)


def probe_pid_cmdline(pid: int, *, timeout: float) -> PidCmdlineProbe:
    """Return the PID's argv via ``ps -ww -o command=`` plus any failure detail."""
    if pid <= 0:
        return PidCmdlineProbe(cmdline="")
    try:
        proc = subprocess.run(
            ["ps", "-ww", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return PidCmdlineProbe(
            cmdline=None,
            error=f"{type(exc).__name__}: {exc}",
        )
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        error = _nonzero_ps_error(proc.returncode, stdout, stderr)
        if error is None:
            return PidCmdlineProbe(cmdline="")
        return PidCmdlineProbe(cmdline=None, error=error)
    return PidCmdlineProbe(cmdline=stdout)


def _parse_lstart(stdout: str) -> PidStartedAtProbe:
    """Parse one ``ps -o lstart=`` value (C locale) into an epoch timestamp."""
    if not stdout:
        return PidStartedAtProbe(started_at=None)
    try:
        return PidStartedAtProbe(
            started_at=datetime.strptime(stdout, "%a %b %d %H:%M:%S %Y").timestamp()
        )
    except ValueError as exc:
        return PidStartedAtProbe(
            started_at=None,
            error=f"unparseable ps lstart {stdout!r}: {exc}",
        )


def probe_pid_started_at(pid: int, *, timeout: float) -> PidStartedAtProbe:
    """Return the PID's ``ps lstart`` timestamp plus any probe failure detail."""
    if pid <= 0:
        return PidStartedAtProbe(started_at=None)
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return PidStartedAtProbe(
            started_at=None,
            error=f"{type(exc).__name__}: {exc}",
        )
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return PidStartedAtProbe(
            started_at=None, error=_nonzero_ps_error(proc.returncode, stdout, stderr)
        )
    return _parse_lstart(stdout)
