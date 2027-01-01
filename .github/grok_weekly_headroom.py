#!/usr/bin/env python3
"""Keep a share of Grok's WEEKLY limit free: read what is left before an automatic use spends on it.

Founders' decision, 2026-12-24: 30 % of Grok's weekly limit stays free, so that Grok remains usable for other things.

This file holds the ONE reader of Grok's weekly percentage (:func:`billing`, :func:`weekly_reading`);
``ai_usage_grok.py`` imports it. It is standard library only and imports no sibling, because the review workflows stage
it alone from trusted main beside ``agent-review.sh``.

Three verdicts, the exit codes of ``codex_weekly_headroom.py`` (``2`` is a usage or configuration error):

* ``USABLE`` (0): more than the reserve is left.
* ``EXHAUSTED_WEEKLY`` (10): the reserve or less is left.
* ``UNPROVABLE`` (11): no reading, and no earlier one recent enough to stand in for it.

THE READING. ``grok agent stdio`` answers ``_x.ai/billing`` under the login of the account that runs this: no model is
called, nothing is bought. Measured 2026-12-24: 4.5 to 6.0 s, and once no answer within 60 s. So:

* the read has its own time limit (:data:`READ_TIMEOUT_SECONDS`);
* a good reading is kept in a state file, and a later call within :data:`FRESH_SECONDS` reuses it unasked;
* when the meter gives no answer, the kept reading decides for up to :data:`KEPT_SECONDS`, and the summary states its
  age. A kept reading at or under the reserve decides until its week ends, since a week's usage only rises;
* the meter leaves the percentage out at the start of a week (measured 2026-12-30: from the reset on, and after one
  short question still). A running week without it reads 0, unless a kept reading saw that week used.

The state file holds the percentage, the week's bounds and the time of the reading: no login, token or account name.
No text of the Grok CLI's own error output is printed: the summary reaches a pull request comment.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import math
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Final, NamedTuple

RESERVE_ENV_VAR: Final = "AGENT_REVIEW_GROK_MIN_WEEKLY_HEADROOM_PERCENT"
DEFAULT_RESERVE_PERCENT: Final = 30.0
READ_TIMEOUT_SECONDS: Final = 20.0
FRESH_SECONDS: Final = 600.0
KEPT_SECONDS: Final = 6 * 3600.0
WEEK_SECONDS: Final = 7 * 86400
WEEKLY: Final = "USAGE_PERIOD_TYPE_WEEKLY"

USABLE: Final = "USABLE"
EXHAUSTED_WEEKLY: Final = "EXHAUSTED_WEEKLY"
UNPROVABLE: Final = "UNPROVABLE"
EXIT_CODES: Final[dict[str, int]] = {USABLE: 0, EXHAUSTED_WEEKLY: 10, UNPROVABLE: 11}
EXIT_USAGE_ERROR: Final = 2


class Reading(NamedTuple):
    """One weekly percentage, its week and when it was read (seconds since the epoch)."""

    used_percent: float
    resets_at: int
    window_start: float
    read_at: float


class Verdict(NamedTuple):
    """What the reading allows. ``note`` says what was not normal; the numbers mean nothing when UNPROVABLE."""

    verdict: str
    note: str = ""
    used_percent: float = 0.0
    headroom_percent: float = 0.0
    resets_at: int = 0
    age_seconds: int = 0


class BillingError(OSError):
    """The Grok CLI gave no billing answer; ``cause`` is safe to publish, the message may quote the CLI's stderr."""

    def __init__(self, cause: str, detail: str = "") -> None:
        super().__init__(f"{cause}: {detail}" if detail else cause)
        self.cause = cause


class ReserveError(ValueError):
    """The configured reserve is not a percentage this check can apply."""


# The reader ----------------------------------------------------------------------------------------------------------


def _pump(stream: Iterable[str], lines: queue.Queue[str | None]) -> None:
    for line in stream:
        lines.put(line)
    lines.put(None)


def _response(lines: queue.Queue[str | None], request_id: int, deadline: float) -> dict[str, object]:
    """The response with this id; interleaved notifications (models, MCP servers) are skipped."""
    while True:
        try:
            line = lines.get(timeout=max(0.0, deadline - time.time()))
        except queue.Empty:
            raise BillingError(f"grok agent stdio gave no answer to request {request_id} in time") from None
        if line is None:
            raise BillingError("grok agent stdio closed its output")
        message = json.loads(line) if line.strip() else {}
        if not isinstance(message, dict) or message.get("id") != request_id:
            continue
        if "error" in message:
            raise BillingError(f"grok agent stdio refused request {request_id}", str(message["error"]))
        result = message.get("result")
        if not isinstance(result, dict):
            raise BillingError(f"grok agent stdio answered request {request_id} without a result object")
        return result


def _calls(proc: subprocess.Popen[str], timeout: float) -> dict[str, object]:
    assert proc.stdin is not None and proc.stdout is not None  # both are pipes: billing() opens them
    deadline = time.time() + timeout
    lines: queue.Queue[str | None] = queue.Queue()
    threading.Thread(target=_pump, args=(proc.stdout, lines), daemon=True).start()
    result: dict[str, object] = {}
    for request_id, method in ((1, "initialize"), (2, "_x.ai/billing")):
        params = {"protocolVersion": 1, "clientCapabilities": {}} if request_id == 1 else {}
        proc.stdin.write(json.dumps(dict(jsonrpc="2.0", id=request_id, method=method, params=params)) + "\n")
        proc.stdin.flush()
        result = _response(lines, request_id, deadline)
    return result


def _stop(proc: subprocess.Popen[str]) -> None:
    """Close the CLI's input and wait for it; one that stays 2 s is killed: the read keeps its time limit."""
    with contextlib.suppress(OSError):
        if proc.stdin is not None:
            proc.stdin.close()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def billing(grok_bin: str, timeout: float) -> dict[str, object]:
    """The ``_x.ai/billing`` result of the signed-in login. Read-only."""
    with tempfile.TemporaryFile(mode="w+") as errors:
        proc = subprocess.Popen([grok_bin, "agent", "stdio"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=errors, text=True)
        try:
            return _calls(proc, timeout)
        except OSError as exc:
            errors.seek(0)
            cause = exc.cause if isinstance(exc, BillingError) else "grok agent stdio stopped reading its input"
            raise BillingError(cause, f"{exc}; grok stderr: {errors.read()[-300:].strip() or '(empty)'}") from exc
        finally:
            _stop(proc)


def _instant(value: object, what: str) -> float:
    if not isinstance(value, str):
        raise ValueError(f"billing {what} missing")
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _percent(value: object, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise ValueError(f"{what} {str(value)[:80]} is not a finite number")
    if not 0 <= value <= 100:
        raise ValueError(f"{what} is outside [0, 100]")
    return float(value)


def weekly_reading(result: dict[str, object], at: float) -> Reading:
    """The weekly percentage and period of an ``_x.ai/billing`` answer; anything but a running week is refused."""
    config = result.get("config")
    config = config if isinstance(config, dict) else {}
    period = config.get("currentPeriod")
    period = period if isinstance(period, dict) else {}
    if period.get("type") != WEEKLY:
        raise ValueError(f"billing period type {str(period.get('type'))[:80]!r} is not {WEEKLY}; no weekly reading")
    used = _percent(config.get("creditUsagePercent", 0), "billing creditUsagePercent")
    reset = _instant(period.get("end"), "currentPeriod.end")
    start = _instant(period.get("start"), "currentPeriod.start")
    if not start <= at < reset or abs((reset - start) - WEEK_SECONDS) > 3600:
        raise ValueError("billing currentPeriod is not a running week")
    return Reading(used, int(reset), start, at)


# The reserve ---------------------------------------------------------------------------------------------------------


def parse_reserve(raw: str | None) -> float:
    """The reserve in percent of the week: a finite number in ``[0, 100)``, default 30."""
    if raw is None or raw.strip() == "":
        return DEFAULT_RESERVE_PERCENT
    try:
        value = float(raw.strip())
    except ValueError:
        raise ReserveError(f"{RESERVE_ENV_VAR}={raw!r} is not a number") from None
    if not math.isfinite(value) or not 0.0 <= value < 100.0:
        raise ReserveError(f"{RESERVE_ENV_VAR}={raw!r} is out of range: expected a percentage with 0 <= value < 100 "
                           "(Grok is used only while more than this is left of its week)")
    return value


def grok_home() -> str:
    return str(Path(os.environ.get("GROK_HOME") or "~/.grok").expanduser())


def default_state_file() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME") or "~/.cache"
    return Path(cache).expanduser() / "hstack" / "grok-weekly-headroom.json"


def _kind(exc: Exception) -> str:
    """What failed, publishable: the class, and for a file or a program the system's own reason. Never the content."""
    if isinstance(exc, OSError) and exc.strerror:
        return f"{type(exc).__name__}, errno {exc.errno}: {exc.strerror}"
    return type(exc).__name__


def kept_reading(state_file: Path, now: float) -> tuple[Reading | None, str]:
    """The last good reading of this Grok home, while its week still runs, or None; then why a file that is there
    could not be read, without its content."""
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if state["home"] != grok_home():
            return None, ""
        reading = Reading(_percent(state["used_percent"], "kept used_percent"), int(state["resets_at"]),
                          float(state["window_start"]), float(state["read_at"]))
    except FileNotFoundError:
        return None, ""
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        return None, f"the last reading kept in {state_file} cannot be read ({_kind(exc)})"
    return (reading if reading.read_at <= now < reading.resets_at else None), ""


def keep_reading(state_file: Path, reading: Reading) -> str:
    """Write the reading atomically; the reason when it could not be, which never costs the verdict."""
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        partial = state_file.with_name(f"{state_file.name}.{os.getpid()}.tmp")
        partial.write_text(json.dumps({**reading._asdict(), "home": grok_home()}), encoding="utf-8")
        os.replace(partial, state_file)
    except OSError as exc:
        return f"the reading could not be kept in {state_file} ({_kind(exc)})"
    return ""


def _store(cache_file: Path, answer: dict[str, object]) -> str:
    """Write the report for the later calls of this run; the reason when it could not be, which never costs it."""
    try:
        cache_file.write_text(json.dumps(answer), encoding="utf-8")
    except OSError as exc:
        return f"the verdict could not be stored in {cache_file} ({_kind(exc)})"
    return ""


def _joined(*notes: str) -> str:
    return "; ".join(note for note in notes if note)


def _judged(reading: Reading, reserve: float, now: float, note: str) -> Verdict:
    left = 100.0 - reading.used_percent
    return Verdict(USABLE if left > reserve else EXHAUSTED_WEEKLY, note=note, used_percent=reading.used_percent,
                   headroom_percent=left, resets_at=reading.resets_at, age_seconds=max(0, int(now - reading.read_at)))


def _why(exc: Exception) -> str:
    """One publishable sentence for a failed read: never the CLI's own error output."""
    if isinstance(exc, BillingError):
        return exc.cause
    if isinstance(exc, OSError):
        return f"the grok CLI could not be started ({_kind(exc)})"
    if isinstance(exc, json.JSONDecodeError):
        return "grok agent stdio printed a line that is not JSON"
    return str(exc)


def _believed(reading: Reading, kept: Reading | None) -> Reading:
    """``reading``, unless it says 0 of a week that ``kept`` saw used: usage only rises, so that is no reading."""
    if kept is not None and kept.resets_at == reading.resets_at and reading.used_percent == 0 < kept.used_percent:
        raise ValueError(f"the meter names no use of a week that had {_pct(kept.used_percent)}% used")
    return reading


def evaluate(reserve: float, state_file: Path, read: Callable[[], dict[str, object]], now: float) -> Verdict:
    """The verdict: a fresh kept reading, else a new one, else the kept one while it may stand in; never raises."""
    kept, unread = kept_reading(state_file, now)
    if kept is not None and now - kept.read_at <= FRESH_SECONDS:
        return _judged(kept, reserve, now, "")
    try:
        reading = _believed(weekly_reading(read(), now), kept)
    except (OSError, ValueError) as exc:
        why = _why(exc)
        if kept is None:
            return Verdict(UNPROVABLE, note=f"{why}, and {unread or 'no earlier reading of this week is kept'}")
        judged = _judged(kept, reserve, now, f"the meter gave no reading now ({why}), so the last good one decides")
        if judged.verdict == USABLE and judged.age_seconds > KEPT_SECONDS:
            return Verdict(UNPROVABLE, note=f"{why}, and the last good reading is {_age(judged.age_seconds)} old")
        return judged
    return _judged(reading, reserve, now, _joined(unread, keep_reading(state_file, reading)))


# The report ----------------------------------------------------------------------------------------------------------


def _pct(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _age(seconds: int) -> str:
    minutes = seconds // 60
    return f"{minutes // 60} h {minutes % 60:02d} min" if minutes >= 60 else f"{minutes} min"


def summarize(verdict: Verdict, rung: str, reserve_percent: float) -> str:
    """One line for the cascade. ``resets at <time> (...)`` holds no ``;``: the re-run janitor and the cascade's
    reset hint read that phrase, as they read the Codex gate's."""
    reserve = _pct(reserve_percent)
    if verdict.verdict == UNPROVABLE:
        return f"cannot read how much of the Grok week is left, {reserve}% of which is kept free: {verdict.note}"
    reset = dt.datetime.fromtimestamp(verdict.resets_at, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state = ("more than the reserve is left" if verdict.verdict == USABLE
             else f"rung '{rung}' is NOT invoked, because the last {reserve}% of the Grok week is kept free")
    note = f"; {verdict.note}" if verdict.note else ""
    return (f"{state}; resets at {reset} (used {_pct(verdict.used_percent)}%, headroom "
            f"{_pct(verdict.headroom_percent)}%, reserve {reserve}%, read {_age(verdict.age_seconds)} ago){note}")


def report(verdict: Verdict, rung: str, reserve: float) -> dict[str, object]:
    return {"rung": rung, "reserve_percent": reserve, "summary": summarize(verdict, rung, reserve),
            **verdict._asdict()}


def _cached(cache_file: Path | None, rung: str, reserve: float) -> dict[str, object] | None:
    """The report this run already obtained for the same rung and reserve: a silent meter is waited for once."""
    if cache_file is None or not cache_file.is_file():
        return None
    try:
        cached = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cached, dict) or cached.get("verdict") not in EXIT_CODES or "summary" not in cached:
        return None
    return cached if (cached.get("rung"), cached.get("reserve_percent")) == (rung, reserve) else None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--rung", default="grok", help="the reviewer rung name, for the report only")
    parser.add_argument("--format", choices=("json", "summary"), default="json")
    parser.add_argument("--grok-bin", default="grok")
    parser.add_argument("--timeout", type=float, default=READ_TIMEOUT_SECONDS, help="the read's own limit in seconds")
    parser.add_argument("--state-file", help="where the last good reading is kept across runs")
    parser.add_argument("--cache-file", help="reuse the verdict stored here by an earlier call in the same run")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        reserve = parse_reserve(os.environ.get(RESERVE_ENV_VAR))
    except ReserveError as exc:
        print(f"grok_weekly_headroom: {exc}", file=sys.stderr)
        return EXIT_USAGE_ERROR
    cache_file = Path(args.cache_file) if args.cache_file else None
    answer, note = _cached(cache_file, args.rung, reserve), ""
    if answer is None:
        state_file = Path(args.state_file) if args.state_file else default_state_file()
        verdict = evaluate(reserve, state_file, lambda: billing(args.grok_bin, args.timeout), time.time())
        answer = report(verdict, args.rung, reserve)
        if cache_file is not None and (unstored := _store(cache_file, answer)):
            verdict = verdict._replace(note=_joined(verdict.note, unstored))
            answer = report(verdict, args.rung, reserve)
        note = verdict.note
    print(json.dumps(answer, sort_keys=True) if args.format == "json" else answer["summary"], flush=True)
    if note:  # after the answer: the cascade reads both streams as one line and looks for its start
        print(f"grok_weekly_headroom: {note}", file=sys.stderr)
    return EXIT_CODES[str(answer["verdict"])]


if __name__ == "__main__":
    sys.exit(main())
