"""Direct Codex burn from the server's own weekly readings: no fit, no full host coverage (hstack#3409).

The weekly ``used_percent`` the server reports counts every session on the account, on every host, including
runners that no longer exist. Its movement over a window is therefore the ACCOUNT's burn, measured, to the
server's whole-point resolution. The fitted path (``codex_usage_burn_calib``) needs every host's token counters
to fit a per-token cost; one unreadable host leaves it UNKNOWN. This path does not:

* the account burn over exactly the window is bounded by the readings around its start (the last one at or
  before it, the first one at or after it) and the live reading taken after the measurement instant, each
  reading within one point of the true percentage;
* the average per active session is at most the burn's upper end over N, the root sessions the readable
  sources saw (a missing host can only hide sessions);
* with complete coverage, the session family's cost is at most the burn's upper end times its largest share
  of any (model, token class) feature, whatever each feature costs (a weighted mediant; consumption no
  rollout records only lowers the family's true share). With incomplete coverage an unreadable host may hold
  the family's own children, so its upper bound is the whole account burn.

Only UPPER bounds: the server also counts consumption no rollout records (cloud tasks, the ChatGPT apps,
token-free movement), so no lower bound on a session's share is sound. A verdict is UNDER when the upper
bound is within the budget and UNKNOWN otherwise; OVER is the fitted path's. The live reading comes from
``codex app-server``'s read-only ``account/rateLimits/read``, attributed by the ``accountId`` the server returns.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable

from codex_usage_burn_calib import features
from codex_usage_burn_coverage import account_complete
from codex_usage_burn_remote import weekly
from codex_usage_burn_report import attributed

# A reading is within one point of the true percentage at its timestamp: whole-point rounding, and a
# snapshot logged after the response it came with (measured: consecutive rollout readings dip by 1 point).
TOLERANCE_PCT = 1.0
CLASSES = ("input", "cache_read", "cache_write", "output")


def account_burn(points: list[dict], hours: int, now: float) -> dict:
    """Bounds on the account's %/h over exactly ``[now - hours, now]``, or UNKNOWN with the reason.

    Inside one weekly window the true percentage never decreases, and each reading is within
    ``TOLERANCE_PCT`` of it (a consecutive dip beyond two tolerances is UNKNOWN). So the window's movement is
    at most (first reading at or after ``now``) - (last at or before the start) + 2 tolerances, and at least
    (last at or before ``now``) - (first at or after the start) - 2 tolerances. An old start reading only
    widens the bounds; the reading at or after ``now`` is the live one, so no consumption after the newest
    reading is left out.
    """
    start = now - hours * 3600
    ordered = sorted(points, key=lambda p: p["at"])
    later = [p for p in ordered if p["at"] >= now]
    if not later:
        return dict(status="UNKNOWN", reason="no weekly server reading at or after the measurement instant "
                                            "(the live account/rateLimits/read reading supplies it)")
    before = [p for p in ordered if p["at"] <= start]
    if not before:
        return dict(status="UNKNOWN", reason=f"no weekly server reading at or before the {hours} h window start")
    base, end = before[-1], later[0]
    span = [p for p in ordered if base["at"] <= p["at"] <= end["at"]]
    problem = _monotonic_problem(span)
    if problem:
        return dict(status="UNKNOWN", reason=problem)
    first, last = next(p for p in span if p["at"] >= start), [p for p in span if p["at"] <= now][-1]
    high = (end["used_percent"] - base["used_percent"] + 2 * TOLERANCE_PCT) / hours
    inside = last["used_percent"] - first["used_percent"] if last["at"] >= first["at"] else 0.0
    return dict(status="DIRECT", low=max(0.0, inside - 2 * TOLERANCE_PCT) / hours, high=high,
                from_pct=base["used_percent"], to_pct=end["used_percent"],
                base_hours_before_start=(start - base["at"]) / 3600, from_where=base.get("where"),
                to_where=end.get("where"))


def _monotonic_problem(span: list[dict]) -> str:
    """Why these readings cannot bound a burn: a weekly reset, or a reading below an EARLIER one by more than
    two tolerances (true values never decrease, so every pair, not only neighbours, must satisfy this)."""
    peak = span[0]
    for reading in span[1:]:
        if abs(reading["resets_at"] - span[0]["resets_at"]) > 60:
            return "the weekly window reset inside this window"
        if reading["used_percent"] < peak["used_percent"] - 2 * TOLERANCE_PCT:
            return (f"the weekly percentage decreased by more than {2 * TOLERANCE_PCT:g} points inside one "
                    f"weekly window ({peak['used_percent']:g}% then {reading['used_percent']:g}%)")
        peak = reading if reading["used_percent"] > peak["used_percent"] else peak
    return ""


def feature_totals(rows: list[dict]) -> dict[str, float]:
    """Token counts per (model, token class), the fit's own features (``codex_usage_burn_calib.features``)."""
    totals: dict[str, float] = {}
    for row in rows:
        for name, count in features(row).items():
            totals[name] = totals.get(name, 0.0) + count
    return totals


def share_bounds(session: dict, account: dict) -> tuple[float, float] | None:
    """(min, max) of the session's share over the (model, class) features the account used; None if none.

    Each feature has a single price, so the session's cost share is a weighted mediant of these shares.
    Pooling one class across models would not be: a model priced 10x higher breaks the bound.
    """
    shares = [session.get(name, 0.0) / count for name, count in account.items() if count > 0]
    if not shares:
        return None
    return min(shares), max(shares)


def verdict(high: float, budget: float) -> str:
    """UNDER or UNKNOWN, never OVER: the server also counts consumption no rollout records (cloud tasks, the
    ChatGPT apps, token-free movement), so no lower bound on a session's share is sound. OVER is the fitted
    path's verdict."""
    return "UNDER" if high <= budget else "UNKNOWN"


def session_bounds(burn: dict, window: dict, budget: float, complete: bool, tokens: tuple[dict, dict]) -> dict:
    """The session family's share of the account burn; ``tokens`` is (family, account) per feature.

    Only complete coverage licenses the share bounds: an unreadable host can hold the family's own children,
    so then the family may account for the whole burn, and the readable shares are shown for information.
    """
    if window.get("measured_session_tokens") is None:
        return dict(verdict="UNKNOWN", reason="the session is not in the readable sources")
    # No readable token in the window while the server moved: the share is unknown, never a proven zero.
    readable = burn["high"] * (share_bounds(*tokens) or (0.0, 1.0))[1]
    high = readable if complete else burn["high"]
    return dict(high=high, if_unreadable_idle=readable, verdict=verdict(high, budget))


def direct_window(points: list[dict], window: dict, hours: int, now: float, budget: float, complete: bool,
                  tokens: tuple[dict, dict], interactive: dict | None = None) -> dict:
    """Session and per-session-average bounds for one window of one account."""
    burn = account_burn(points, hours, now)
    result = dict(hours=hours, account_burn=burn, coverage_complete=complete)
    sessions = window.get("active_sessions")
    if burn["status"] != "DIRECT":
        return dict(result, session=dict(verdict="UNKNOWN"), average=dict(verdict="UNKNOWN"))
    result["session"] = session_bounds(burn, window, budget, complete, tokens)
    if not sessions:
        result["average"] = dict(verdict="UNKNOWN", reason="no active session seen")
        return result
    share = share_bounds(interactive, tokens[1]) if interactive is not None and complete else None
    high = burn["high"] * (share[1] if share else 1.0) / sessions
    result["average"] = dict(sessions=sessions, high=high, verdict=verdict(high, budget))
    return result


def _pump(stream: Iterable[str], lines: queue.Queue) -> None:
    for line in stream:
        lines.put(line)
    lines.put(None)


def _rpc_response(lines: queue.Queue, request_id: int, deadline: float) -> dict:
    """The response with this id; interleaved server notifications are skipped.

    Lines come from a reader thread: ``select()`` on a buffered pipe misses a response that arrived in the
    same read as a notification before it, and then waits for the whole deadline.
    """
    while True:
        try:
            line = lines.get(timeout=max(0.0, deadline - time.time()))
        except queue.Empty:
            raise OSError(f"codex app-server gave no answer to request {request_id} in time") from None
        if line is None:
            raise OSError("codex app-server closed its output")
        message = json.loads(line) if line.strip() else {}
        if message.get("id") == request_id:
            if "error" in message:
                raise OSError(f"codex app-server request {request_id}: {message['error']}")
            return message["result"]


def rate_limits(codex_home: str, codex_bin: str, timeout: float) -> dict:
    """``account/rateLimits/read`` through ``codex app-server`` for one CODEX_HOME. Read-only: never consumes."""
    params = {"excludeResetCreditDetails": True}
    return app_server_read(codex_home, codex_bin, timeout, "account/rateLimits/read", params)


def app_server_read(codex_home: str, codex_bin: str, timeout: float, method: str, params: dict) -> dict:
    """Issue one read-only account or thread request against the selected local Codex profile."""
    env = dict(os.environ, CODEX_HOME=codex_home)
    with tempfile.TemporaryFile(mode="w+") as errors:
        proc = subprocess.Popen([codex_bin, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=errors, text=True, env=env)
        try:
            return _read_calls(proc, timeout, method, params)
        except OSError as exc:
            errors.seek(0)
            tail = errors.read()[-500:].strip()
            raise OSError(f"{exc}; app-server stderr: {tail or '(empty)'}") from exc
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def _read_calls(proc: subprocess.Popen, timeout: float, method: str, params: dict) -> dict:
    deadline, lines = time.time() + timeout, queue.Queue()
    threading.Thread(target=_pump, args=(proc.stdout, lines), daemon=True).start()
    info = {"clientInfo": {"name": "hstack-codex-usage", "title": "hstack", "version": "1"}}
    if method == "thread/goal/get":
        info["capabilities"] = {"experimentalApi": True}
    for request_id, method, params in (
        (1, "initialize", info),
        (2, method, params),
    ):
        proc.stdin.write(json.dumps(dict(jsonrpc="2.0", id=request_id, method=method, params=params)) + "\n")
        proc.stdin.flush()
        result = _rpc_response(lines, request_id, deadline)
        if request_id == 1:
            proc.stdin.write(json.dumps(dict(jsonrpc="2.0", method="initialized")) + "\n")
    return result


def server_point(response: dict, at: float, where: str) -> tuple[str, list[dict]]:
    """``(accountId, weekly points)`` from one ``account/rateLimits/read`` answer."""
    limits = response.get("rateLimits") or {}
    slots = {}
    for slot in ("primary", "secondary"):
        window = limits.get(slot)
        if isinstance(window, dict):
            slots[slot] = dict(window_minutes=window.get("windowDurationMins"),
                               used_percent=window.get("usedPercent"), resets_at=window.get("resetsAt"))
    return str(response.get("accountId") or ""), weekly(dict(rate_limits=slots), at, where)


def add_server_readings(results: list, codex_bin: str, timeout: float) -> None:
    """One live reading per local CODEX_HOME, attached to the configured account the SERVER names.

    Stamped when the answer arrives, after the measurement instant: it is the reading at or after ``now``
    that bounds the window's end (the fitted path keeps only readings at or before ``now``).
    """
    # A local source's ``ssh`` is the empty string in the loaded config (``claude_usage_burn_sources``).
    homes = sorted({os.path.dirname(os.path.expanduser(r.source.root).rstrip("/")) for r in results
                    if not r.source.ssh and r.data is not None})
    if not homes:
        print("codex_usage_burn: no readable local CODEX_HOME; no live server reading taken", file=sys.stderr)
    for home in homes:
        where = f"codex app-server account/rateLimits/read ({home})"
        try:
            answer = rate_limits(home, codex_bin, timeout)
            account, points = server_point(answer, time.time(), where)
        except (OSError, ValueError) as exc:
            print(f"codex_usage_burn: live server reading unavailable for {home}: {exc}", file=sys.stderr)
            continue
        matching = [r for r in results if r.source.account == account and r.data is not None]
        if not matching:
            print(f"codex_usage_burn: {where}: account {account!r} is not configured; reading ignored",
                  file=sys.stderr)
            continue
        matching[0].data["readings"].extend(points)


def readings_by_account(results: list) -> dict:
    """Weekly server readings keyed exactly as ``codex_usage_burn_report.attributed`` keys accounts."""
    found: dict = {}
    for result in results:
        if result.data is not None:
            key = result.source.account or f"unattributed ({result.source.name})"
            found.setdefault(key, []).extend(result.data["readings"])
    return found


def _window_tokens(rows: list[dict], family: set, hours: int, now: float) -> tuple[dict, dict]:
    """(session family, account) token counts per feature, over the same window the report measures."""
    inside = [r for r in rows if now - hours * 3600 < r["at"] <= now]
    return feature_totals([r for r in inside if r["session"] in family]), feature_totals(inside)


def direct_report(results: list, config: object, report: dict, now: float, budget: float) -> dict:
    """Per account and window, the direct upper bounds; complete coverage is what licenses the share bound."""
    points, family = readings_by_account(results), set(report.get("included_sessions") or [])
    rows, _, _ = attributed(results, config, [])  # the report's own dedup and account keys
    return {name: {str(h): direct_window(points.get(name, []), account[str(h)], h, now, budget,
                                         account_complete(report, name),
                                         _window_tokens(rows.get(name, []), family, h, now),
                                         feature_totals([r for r in rows.get(name, [])
                                                         if r.get("root_kind") == "interactive"
                                                         and now - h * 3600 < r["at"] <= now]))
                   for h in (1, 3)}
            for name, account in report["accounts"].items()}


def _used(window: dict) -> bool:
    return any(window["measured_account_tokens"].get(c, 0) for c in CLASSES)


def direct_exit(direct: dict, report: dict, fitted_code: int) -> int:
    """The fitted code when it is definitive; else the session's direct verdicts on every account in use.

    Only with complete coverage: an account whose sources are ALL unreadable never reaches the report, and
    it may hold this session's children, so incomplete coverage exits 2 whatever the shown bounds say.
    """
    if fitted_code != 2 or not report.get("token_coverage_complete"):
        return fitted_code
    verdicts = [direct[name][h]["session"]["verdict"] for name, account in report["accounts"].items()
                for h in ("1", "3") if _used(account[h]) or direct[name][h]["account_burn"]["status"] == "DIRECT"]
    if "OVER" in verdicts:
        return 1
    return 0 if verdicts and all(v == "UNDER" for v in verdicts) else 2


def _cell(part: dict) -> str:
    if part.get("high") is None:
        return f"UNKNOWN ({part['reason']})" if part.get("reason") else "UNKNOWN"
    idle = part.get("if_unreadable_idle")
    note = f" (<= {idle:.3f} if the unreadable sources were idle)" if idle is not None and idle != part["high"] else ""
    return f"<= {part['high']:.3f} %/h {part['verdict']}{note}"


def direct_text(direct: dict) -> list[str]:
    """The direct section of the text report, one table per account."""
    lines = ["", "Direct server burn (no fit: the server's weekly % counts every host, deleted runners included):"]
    for name, windows in direct.items():
        one, three = windows["1"], windows["3"]
        burns = [w["account_burn"] for w in (one, three)]
        described = [f"{b['low']:.2f}-{b['high']:.2f} %/h ({b['from_pct']:g}->{b['to_pct']:g}%)"
                     if b["status"] == "DIRECT" else f"UNKNOWN ({b['reason']})" for b in burns]
        sessions = [str(w["average"].get("sessions", "?")) for w in (one, three)]
        lines += [f"Account: {name}; account burn 1 h: {described[0]}; 3 h: {described[1]}",
                  "| Measure | Last 1 h | Last 3 h |", "|---|---|---|",
                  f"| Session + children (bounds) | {_cell(one['session'])} | {_cell(three['session'])} |",
                  f"| Average per active interactive session (N={sessions[0]} / {sessions[1]}) | "
                  f"{_cell(one['average'])} | "
                  f"{_cell(three['average'])} |"]
    lines.append("Upper bounds only (each reading within 1 point): the server also counts consumption no rollout "
                 "records, so OVER is the fitted path's verdict. With an unreadable source the exit code stays 2.")
    return lines
