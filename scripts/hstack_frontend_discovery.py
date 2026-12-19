"""Split out of ``hstack_frontend`` to keep both under the size cap (#1489); ``hstack_frontend`` re-
exports these names.
"""

from __future__ import annotations

import glob
import json
import os
import re
import sys
from collections.abc import Iterable, Mapping, Sequence

# The dashboard is split across sibling modules (size cap, #1489). Loaded by path (tests, the dashboard
# package's delegate) this directory is not on sys.path yet, so put it there before importing them.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from hstack_frontend_readers import (  # noqa: E402 -- sibling split of hstack_frontend (#1489)
    _CLAUDE_PR_NUMBER_RE,
    _CLAUDE_RETRY_REOPEN_FAILED,
    _CLAUDE_RETRY_REOPENED,
    _CLAUDE_USER_REPLY_SEEN,
    _DECISION_REQUIRED_PREFIX,
    _JSON,
    _append_read_error,
    _as_bool,
    _as_float,
    _as_int,
    _as_str,
    _humanize_age,
    _pid_running,
    _read_json,
    _read_text,
)


def _decode_attempt_fingerprint(raw: str) -> _JSON | None:
    """The codex daemon stores the last attempt's GH snapshot as a JSON string
    inside ``pr_<n>.json``. Parse it back to a dict for the dashboard.
    """

    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _collect_claude_blocked_prs(
    log_text: str | None,
    decision_prs: Sequence[int] = (),
) -> set[int]:
    """Infer USERBLOCKED Claude PRs from the persisted daemon log.

    Claude does not persist per-PR JSON state, so the only durable local
    signal for a blocked PR is the daemon's own poll-loop log. Track the
    latest transition per PR and surface only entries whose most recent
    durable state is blocked.
    """

    blocked_by_pr: dict[int, bool] = {pr: True for pr in decision_prs}
    if not log_text:
        return set(blocked_by_pr)
    for line in log_text.splitlines():
        match = _CLAUDE_PR_NUMBER_RE.search(line)
        if match is None:
            continue
        pr_number = int(match.group(1))
        if _CLAUDE_USER_REPLY_SEEN in line and _CLAUDE_RETRY_REOPENED in line:
            blocked_by_pr[pr_number] = False
            continue
        if (
            "fully USERBLOCKED" in line
            or "fail-CLOSED (USERBLOCKED)" in line
            or "treating the PR as USERBLOCKED" in line
            or "keeping USERBLOCKED" in line
            or "posted fallback USER DECISION REQUIRED comment" in line
            or _CLAUDE_RETRY_REOPEN_FAILED in line
        ):
            blocked_by_pr[pr_number] = True
    return {pr for pr, blocked in blocked_by_pr.items() if blocked}


def _collect_claude_decision_prs_from_logs(
    state_dir: str,
    *,
    read_errors: list[_JSON] | None = None,
) -> set[int]:
    """Find PR child logs whose durable body contains a decision prompt."""

    blocked: set[int] = set()
    try:
        entries = os.listdir(state_dir)
    except OSError as exc:
        _append_read_error(read_errors, state_dir, f"claude child log scan failed: {type(exc).__name__}: {exc}")
        return blocked
    for entry in entries:
        match = re.fullmatch(r"pr-(\d+)\.log", entry)
        if match is None:
            continue
        log_text = _read_text(
            os.path.join(state_dir, entry),
            read_errors=read_errors,
            error_prefix="claude child log read failed",
        )
        if _extract_latest_decision_headline(log_text) is not None:
            blocked.add(int(match.group(1)))
    return blocked


def _extract_latest_decision_headline(text: str | None) -> str | None:
    """Return the latest literal ``USER DECISION REQUIRED:`` headline."""

    if not text:
        return None
    latest: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        while stripped.startswith(">"):
            stripped = stripped[1:].lstrip()
        if stripped.startswith(_DECISION_REQUIRED_PREFIX):
            latest = stripped
    return latest


def _summarise_checks(fingerprint: Mapping[str, object] | None) -> str:
    """Render a one-line summary like ``"3/4 SUCCESS, 1 FAILURE"``."""

    if not fingerprint:
        return ""
    checks = fingerprint.get("checks") or []
    if not isinstance(checks, list):
        return ""
    total = len(checks)
    if total == 0:
        return ""
    success = sum(
        1
        for c in checks
        if isinstance(c, dict) and str(c.get("conclusion", "")).upper() == "SUCCESS"
    )
    failure = sum(
        1
        for c in checks
        if isinstance(c, dict)
        and str(c.get("conclusion", "")).upper() in {"FAILURE", "CANCELLED", "TIMED_OUT"}
    )
    in_progress = total - success - failure
    parts = [f"{success}/{total} ok"]
    if failure:
        parts.append(f"{failure} fail")
    if in_progress:
        parts.append(f"{in_progress} pending")
    return ", ".join(parts)


def discover_codex_state_dirs(codex_root: str) -> list[tuple[str, str]]:
    """Find every codex daemon state directory.

    Returns a list of ``(repo_prefix, state_dir)`` tuples. ``repo_prefix``
    is the path segment under ``~/.codex/`` (e.g. ``hstack-pr-daemon``);
    the per-instance digest sub-directory is the leaf.
    """

    out: list[tuple[str, str]] = []
    if not os.path.isdir(codex_root):
        return out
    for top in sorted(glob.glob(os.path.join(codex_root, "*-pr-daemon"))):
        if not os.path.isdir(top):
            continue
        prefix = os.path.basename(top)
        for child in sorted(os.listdir(top)):
            child_path = os.path.join(top, child)
            if not os.path.isdir(child_path):
                continue
            if child == "supervisors":
                continue
            if os.path.isfile(os.path.join(child_path, "last_pulse")):
                out.append((prefix, child_path))
    return out


def discover_claude_state_dirs(claude_root: str) -> list[tuple[str, str]]:
    """Find every claude daemon state directory.

    Claude's layout is flat: ``~/.claude/<repo-prefix>-pr-daemon/`` is
    the state dir itself. Returns ``(repo_prefix, state_dir)``.
    """

    out: list[tuple[str, str]] = []
    if not os.path.isdir(claude_root):
        return out
    for top in sorted(glob.glob(os.path.join(claude_root, "*-pr-daemon"))):
        if not os.path.isdir(top):
            continue
        prefix = os.path.basename(top)
        # A live claude daemon writes daemon.pid; legacy archives don't.
        # Probe for daemon.log to recognise both running and recently-stopped
        # daemons so the dashboard still shows their last activity.
        if not os.path.isfile(os.path.join(top, "daemon.log")):
            continue
        out.append((prefix, top))
    return out


def _codex_supervisors(codex_root: str) -> list[_JSON]:
    """Read every supervisor state file under ``supervisors/``."""

    out: list[_JSON] = []
    if not os.path.isdir(codex_root):
        return out
    for top in sorted(glob.glob(os.path.join(codex_root, "*-pr-daemon"))):
        sup_dir = os.path.join(top, "supervisors")
        if not os.path.isdir(sup_dir):
            continue
        for entry in sorted(os.listdir(sup_dir)):
            if not entry.endswith(".json"):
                continue
            payload = _read_json(os.path.join(sup_dir, entry))
            if payload is None:
                continue
            payload["_supervisor_id"] = entry[:-len(".json")]
            payload["_repo_prefix"] = os.path.basename(top)
            out.append(payload)
    return out


def _codex_pr_read_error_row(pr_number: int, filename: str, read_error: str) -> _JSON:
    return {
        "pr_number": pr_number,
        "run_count": 0,
        "failure_count": 0,
        "launch_failure_count": 0,
        "last_exit": 0,
        "blocked_on_user_decision": True,
        "blocked_reason": f"state read error in {filename}: {read_error}",
        "state": "",
        "merge_state": "",
        "head_ref_oid": "",
        "phase": "read_error",
        "checks_summary": "",
        "next_retry_epoch": 0.0,
    }


def _daemon_repo_row(
    executor: str,
    prefix: str,
    instance: str,
    *,
    pid: int | None,
    all_open: bool,
    watch_refs: list[int],
    pulse_text: str,
    pulse_age: float | None,
    config: Mapping[str, object],
) -> _JSON:
    """The leading fields of a daemon repo snapshot, in the order the API has always emitted them."""
    return {
        "executor": executor,
        "repo_prefix": prefix,
        "instance": instance,
        "pid": pid,
        "pid_running": _pid_running(pid) if pid is not None else False,
        "all_open": all_open,
        "watch_refs": watch_refs,
        "last_pulse_iso": pulse_text or None,
        "last_pulse_age_s": pulse_age,
        "last_pulse_human": _humanize_age(pulse_age),
        "repo_root": _as_str(config.get("repo_root")),
        "interval_s": _as_int(config.get("interval")),
        "max_concurrent": _as_int(config.get("max_concurrent_children")),
        "owner_login": _as_str(config.get("owner_login")),
    }


def _listdir_or_record(path: str, read_errors: list[_JSON], error: str) -> list[str]:
    """Sorted entries of ``path``; ``[]`` plus a recorded ``error`` when the directory vanished."""
    try:
        return sorted(os.listdir(path))
    except FileNotFoundError:
        read_errors.append({"path": path, "error": error})
        return []


def _sorted_by_phase(rows: Iterable[_JSON]) -> list[_JSON]:
    return sorted(
        rows,
        key=lambda entry: (
            _pr_phase_priority(_as_str(entry.get("phase"))),
            _as_int(entry.get("pr_number")),
        ),
    )


def _codex_pr_row(state_dir: str, filename: str, read_errors: list[_JSON]) -> _JSON | None:
    """The row for one ``pr_*.json``: its normalised state, a read-error row, or ``None``."""
    pr_path = os.path.join(state_dir, filename)
    error_count = len(read_errors)
    pr_payload = _read_json(pr_path, read_errors=read_errors, record_read_failure=True)
    match = re.fullmatch(r"pr_(\d+)\.json", filename)
    if pr_payload is None:
        if match is None:
            return None
        read_error = (
            _as_str(read_errors[-1].get("error"))
            if len(read_errors) > error_count
            else "state file unreadable"
        )
        return _codex_pr_read_error_row(int(match.group(1)), filename, read_error)
    pr = _normalise_codex_pr(pr_payload)
    if pr is not None or match is None:
        return pr
    read_error = "state schema error: missing or invalid pr_number"
    read_errors.append({"path": pr_path, "error": read_error})
    return _codex_pr_read_error_row(int(match.group(1)), filename, read_error)


def _normalise_codex_pr(payload: Mapping[str, object]) -> _JSON | None:
    pr_number = _as_int(payload.get("pr_number"), default=-1)
    if pr_number < 0:
        return None
    fingerprint = _decode_attempt_fingerprint(_as_str(payload.get("last_attempt_fingerprint")))
    state = _as_str((fingerprint or {}).get("state"))
    merge_state = _as_str((fingerprint or {}).get("mergeStateStatus"))
    head_oid = _as_str((fingerprint or {}).get("headRefOid"))
    blocked = _as_bool(payload.get("blocked_on_user_decision"))
    blocked_reason = _as_str(payload.get("daemon_block_reason"))
    phase = _derive_codex_phase(state, blocked, payload)
    return {
        "pr_number": pr_number,
        "run_count": _as_int(payload.get("run_count")),
        "failure_count": _as_int(payload.get("failure_count")),
        "launch_failure_count": _as_int(payload.get("launch_failure_count")),
        "last_exit": _as_int(payload.get("last_exit")),
        "blocked_on_user_decision": blocked,
        "blocked_reason": blocked_reason,
        "state": state,
        "merge_state": merge_state,
        "head_ref_oid": head_oid[:7],
        "phase": phase,
        "checks_summary": _summarise_checks(fingerprint),
        "next_retry_epoch": _as_float(payload.get("next_retry_epoch")),
    }


def _derive_codex_phase(state: str, blocked: bool, payload: Mapping[str, object]) -> str:
    """Best-effort phase classification using only what's persisted.

    The real classifier lives in ``_daemon_classify.py`` but its inputs
    aren't all on disk (it consults live ``gh`` snapshots). This MVP
    coarsens to four buckets the operator already recognises.
    """

    if blocked:
        return "user_decision"
    if state in {"MERGED", "CLOSED"}:
        return "done"
    if _as_int(payload.get("failure_count")) > 0:
        return "failing"
    if _as_int(payload.get("run_count")) == 0:
        return "queued"
    return "in_progress"


_PHASE_PRIORITY: dict[str, int] = {
    "user_decision": 0,
    "failing": 1,
    "in_progress": 2,
    "queued": 3,
    "done": 4,
}


def _pr_phase_priority(phase: str) -> int:
    return _PHASE_PRIORITY.get(phase, 5)
