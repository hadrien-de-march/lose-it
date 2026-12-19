"""Grok provider: the weekly credit percentage the server reports, read through ``grok agent stdio``.

Measured grok 1.0.40, 2026-10-24: after ``initialize``, the Agent Client Protocol extension method
``_x.ai/billing`` answers ``config.creditUsagePercent``, ``config.currentPeriod`` (type
``USAGE_PERIOD_TYPE_WEEKLY``, start and end, seven days) and ``subscription_tier``: the data behind the TUI's
``/usage`` modal. It is a read; no top-up, purchase or auto-top-up method is ever called. The answer carries no
account identifier and no history.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from ai_usage_common import SERVER, Options, make_row, percent, unknown_row
from claude_usage_burn_model import BurnError
from claude_usage_burn_sources import load_config

WEEK_SECONDS = 7 * 86400
WEEKLY = "USAGE_PERIOD_TYPE_WEEKLY"


def _pump(stream: Iterable[str], lines: queue.Queue) -> None:
    for line in stream:
        lines.put(line)
    lines.put(None)


def _response(lines: queue.Queue, request_id: int, deadline: float) -> dict:
    """The response with this id; interleaved notifications (models, MCP servers) are skipped."""
    while True:
        try:
            line = lines.get(timeout=max(0.0, deadline - time.time()))
        except queue.Empty:
            raise OSError(f"grok agent stdio gave no answer to request {request_id} in time") from None
        if line is None:
            raise OSError("grok agent stdio closed its output")
        message = json.loads(line) if line.strip() else {}
        if message.get("id") == request_id:
            if "error" in message:
                raise OSError(f"grok agent stdio request {request_id}: {message['error']}")
            return message["result"]


def _calls(proc: subprocess.Popen, timeout: float) -> dict:
    deadline, lines = time.time() + timeout, queue.Queue()
    threading.Thread(target=_pump, args=(proc.stdout, lines), daemon=True).start()
    for request_id, method in ((1, "initialize"), (2, "_x.ai/billing")):
        params = {"protocolVersion": 1, "clientCapabilities": {}} if request_id == 1 else {}
        proc.stdin.write(json.dumps(dict(jsonrpc="2.0", id=request_id, method=method, params=params)) + "\n")
        proc.stdin.flush()
        result = _response(lines, request_id, deadline)
    return result


def billing(grok_bin: str, timeout: float) -> dict:
    """The ``_x.ai/billing`` result of the signed-in login. Read-only."""
    with tempfile.TemporaryFile(mode="w+") as errors:
        proc = subprocess.Popen([grok_bin, "agent", "stdio"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=errors, text=True)
        try:
            return _calls(proc, timeout)
        except OSError as exc:
            errors.seek(0)
            raise OSError(f"{exc}; grok stderr: {errors.read()[-300:].strip() or '(empty)'}") from exc
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def _iso(value: object, what: str) -> float:
    if not isinstance(value, str):
        raise ValueError(f"billing {what} missing")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def server_row(result: dict, at: float, account: str, where: str) -> dict:
    """One weekly row from an ``_x.ai/billing`` answer; anything but a weekly period is refused."""
    config = result.get("config") or {}
    period, used = config.get("currentPeriod") or {}, config.get("creditUsagePercent")
    if period.get("type") != WEEKLY:
        raise ValueError(f"billing period type {period.get('type')!r} is not {WEEKLY}; no weekly reading")
    used = percent(used, "billing creditUsagePercent")
    reset, start = _iso(period.get("end"), "currentPeriod.end"), _iso(period.get("start"), "currentPeriod.start")
    if reset <= at or abs((reset - start) - WEEK_SECONDS) > 3600:
        raise ValueError("billing currentPeriod is not a week ending in the future")
    return make_row("grok", account, "weekly", SERVER, at, used_percent=float(used), resets_at=int(reset),
                    window_start=start, where=where, note=str(result.get("subscription_tier") or ""))


def account_label(options: Options, home: str) -> str:
    """The account the Grok sources config declares for this home's local source; ``default`` without one."""
    path = Path(options.grok_sources).expanduser()
    if not path.is_file():
        return "default"
    config = load_config(str(path), local_root=str(Path(home) / "sessions"))
    labels = {s.account for s in config.sources if not s.ssh and s.account
              and os.path.dirname(os.path.expanduser(s.root).rstrip("/")) == home}
    return labels.pop() if len(labels) == 1 else "default"


def read(options: Options, now: float | None = None) -> list[dict]:
    """The default Grok login's weekly reading; a failure is an UNKNOWN row with its reason."""
    home = str(Path(os.environ.get("GROK_HOME", "~/.grok")).expanduser())
    try:
        label = account_label(options, home)
        answer = billing(options.grok_bin, options.timeout)
        row = server_row(answer, time.time() if now is None else now, label, f"grok agent stdio _x.ai/billing ({home})")
        return [dict(row, home=home)]
    except (BurnError, OSError, ValueError) as exc:
        return [unknown_row("grok", "default", time.time() if now is None else now, f"{type(exc).__name__}: {exc}")]
