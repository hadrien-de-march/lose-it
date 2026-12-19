"""Split out of ``hstack_frontend`` to keep both under the size cap (#1489); ``hstack_frontend`` re-
exports these names.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Iterable, Mapping, Sequence

# The dashboard is split across sibling modules (size cap, #1489). Loaded by path (tests, the dashboard
# package's delegate) this directory is not on sys.path yet, so put it there before importing them.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from hstack_frontend_discovery import (  # noqa: E402 -- sibling split of hstack_frontend (#1489)
    _codex_pr_row,
    _collect_claude_blocked_prs,
    _collect_claude_decision_prs_from_logs,
    _daemon_repo_row,
    _extract_latest_decision_headline,
    _listdir_or_record,
    _sorted_by_phase,
)
from hstack_frontend_readers import (  # noqa: E402 -- sibling split of hstack_frontend (#1489)
    _CLAUDE_BLOCKED_REASON_DEFAULT,
    _JSON,
    _LOG_VISIBLE_LINES,
    _age_seconds_from_iso,
    _append_read_error,
    _as_bool,
    _as_int,
    _file_mtime,
    _read_json,
    _read_optional_regular_text,
    _read_text,
    _signal_lines,
)


def collect_codex_repo(prefix: str, state_dir: str) -> _JSON:
    """Snapshot one codex daemon instance."""

    read_errors: list[_JSON] = []
    config = _read_json(os.path.join(state_dir, "config.json"), read_errors=read_errors) or {}
    pulse_payload = _read_json(os.path.join(state_dir, "last_pulse"), read_errors=read_errors) or {}
    pulse_text = str(pulse_payload.get("pulse", ""))
    row = _daemon_repo_row(
        "codex",
        prefix,
        os.path.basename(state_dir),
        pid=_read_pid(os.path.join(state_dir, "daemon.pid")),
        all_open=_as_bool(config.get("all_open")),
        watch_refs=_read_codex_watch_refs(state_dir),
        pulse_text=pulse_text,
        pulse_age=_age_seconds_from_iso(pulse_text) if pulse_text else None,
        config=config,
    )
    row["prs"] = _collect_codex_prs(state_dir, read_errors)
    log_text = _read_text(os.path.join(state_dir, "daemon.log"), limit_bytes=200_000)
    row["log_lines"] = _signal_lines(log_text, _LOG_VISIBLE_LINES)
    row["read_errors"] = read_errors
    return row


def _read_pid(path: str) -> int | None:
    """The integer in a pid file; ``None`` when it is missing, empty or not an integer."""
    pid_text = _read_text(path)
    if not pid_text:
        return None
    try:
        return int(pid_text.strip())
    except ValueError:
        return None


def _int_tokens(tokens: Iterable[str]) -> list[int]:
    """Every token that parses as an integer, in order; the rest are skipped."""
    out: list[int] = []
    for token in tokens:
        try:
            out.append(int(token))
        except ValueError:
            continue
    return out


def _read_codex_watch_refs(state_dir: str) -> list[int]:
    watch_refs_raw = _read_text(os.path.join(state_dir, "watch_refs.json")) or "[]"
    try:
        watch_refs_parsed = json.loads(watch_refs_raw)
    except json.JSONDecodeError:
        watch_refs_parsed = []
    return (
        [int(x) for x in watch_refs_parsed if isinstance(x, int)]
        if isinstance(watch_refs_parsed, list)
        else []
    )


def _collect_codex_prs(state_dir: str, read_errors: list[_JSON]) -> list[_JSON]:
    # ``os.listdir(state_dir)`` races against external archive/cleanup —
    # the discover pass enumerates state dirs at request entry, but a
    # concurrent ``state-gc`` (or operator rm -rf) can delete the dir
    # before collect runs. Treat a vanished dir as "no PR rows" and
    # record a read error so the operator sees the cause; pre-fix this
    # raised FileNotFoundError and 500'd the entire ``/api/state``
    # response. hstack state-gc race.
    listing = _listdir_or_record(
        state_dir,
        read_errors,
        "state dir vanished between discover and collect — likely archived or removed concurrently",
    )
    prs: list[_JSON] = []
    for filename in listing:
        if not filename.startswith("pr_") or not filename.endswith(".json"):
            continue
        if filename.startswith("pr_") and "." in filename and not filename.endswith(".json"):
            continue
        row = _codex_pr_row(state_dir, filename, read_errors)
        if row is not None:
            prs.append(row)
    return _sorted_by_phase(prs)


def collect_claude_repo(prefix: str, state_dir: str) -> _JSON:
    """Snapshot one claude daemon directory."""

    read_errors: list[_JSON] = []
    pid = _read_pid(os.path.join(state_dir, "daemon.pid"))
    pulse_text = (_read_text(os.path.join(state_dir, "last_pulse")) or "").strip()
    watch_refs = _int_tokens((_read_text(os.path.join(state_dir, "watch.txt")) or "").replace(",", " ").split())
    active_prs = _read_claude_active_prs(state_dir, read_errors)
    log_path = os.path.join(state_dir, "daemon.log")
    log_text = _read_text(log_path, limit_bytes=200_000)
    decision_log_text = _read_text(log_path)
    decision_prs = _collect_claude_decision_prs_from_logs(
        state_dir, read_errors=read_errors
    )
    blocked_prs = _collect_claude_blocked_prs(decision_log_text, decision_prs)
    row = _daemon_repo_row(
        "claude",
        prefix,
        prefix,
        pid=pid,
        all_open=not watch_refs,  # claude treats empty watch.txt as "drive all"
        watch_refs=watch_refs,
        pulse_text=pulse_text,
        pulse_age=_claude_pulse_age(state_dir, pulse_text),
        config={},
    )
    row["prs"] = _claude_pr_rows(state_dir, active_prs, blocked_prs, read_errors)
    row["active_prs"] = active_prs
    row["log_lines"] = _signal_lines(log_text, _LOG_VISIBLE_LINES)
    row["read_errors"] = read_errors
    return row


def _claude_pulse_age(state_dir: str, pulse_text: str) -> float | None:
    pulse_age = _age_seconds_from_iso(pulse_text) if pulse_text else None
    # Fallback: claude daemons that pre-date last_pulse expose the latest
    # poll loop timestamp only as the mtime of daemon.log.
    if pulse_age is None:
        log_mtime = _file_mtime(os.path.join(state_dir, "daemon.log"))
        if log_mtime is not None:
            pulse_age = max(0.0, time.time() - log_mtime)
    return pulse_age


def _read_claude_active_prs(state_dir: str, read_errors: list[_JSON]) -> list[int]:
    active_dir = os.path.join(state_dir, "active")
    if not os.path.isdir(active_dir):
        return []
    # Same TOCTOU race as the codex collector — defend per site
    # because each ``os.listdir`` can race independently.
    entries = _listdir_or_record(
        active_dir, read_errors, "active dir vanished during collect — treating as zero active PRs"
    )
    return _int_tokens(entries)


def _claude_pr_row(ref: int, *, phase: str, blocked: bool, reason: str) -> _JSON:
    return {
        "pr_number": ref,
        "phase": phase,
        "run_count": 0,
        "failure_count": 0,
        "launch_failure_count": 0,
        "last_exit": 0,
        "blocked_on_user_decision": blocked,
        "blocked_reason": reason,
        "state": "",
        "merge_state": "",
        "head_ref_oid": "",
        "checks_summary": "",
        "next_retry_epoch": 0.0,
    }


def _claude_pr_rows(
    state_dir: str, active_prs: list[int], blocked_prs: set[int], read_errors: list[_JSON]
) -> list[_JSON]:
    """One row per active PR, then one per decision-blocked PR not already active."""
    pr_rows: dict[int, _JSON] = {
        ref: _claude_pr_row(ref, phase="in_progress", blocked=False, reason="") for ref in sorted(set(active_prs))
    }
    for ref in sorted(blocked_prs):
        if ref in pr_rows:
            continue
        reason = _extract_latest_decision_headline(
            _read_text(
                os.path.join(state_dir, f"pr-{ref}.log"),
                limit_bytes=200_000,
                read_errors=read_errors,
                error_prefix="claude blocked child log read failed",
            )
        )
        pr_rows[ref] = _claude_pr_row(
            ref, phase="user_decision", blocked=True, reason=reason or _CLAUDE_BLOCKED_REASON_DEFAULT
        )
    return _sorted_by_phase(pr_rows.values())


def _collect_user_decisions(
    repos: Sequence[Mapping[str, object]], gh_slug: str
) -> list[_JSON]:
    """Cross-repo flatten of every blocked PR into a single banner list.

    Each decision carries ``daemon_live`` reflecting the source repo's
    ``pid_running`` — decisions from dead daemons are noise (the daemon
    can't act on a reply, and the blocked-state record never clears),
    so the UI hides them behind the same "show stale" toggle as the
    daemon-lane filter.
    """

    out: list[_JSON] = []
    for repo in repos:
        if not isinstance(repo, Mapping):
            continue
        prs_obj = repo.get("prs")
        prs: Sequence[object] = prs_obj if isinstance(prs_obj, list) else []
        for pr in prs:
            row = _user_decision_row(repo, pr, gh_slug)
            if row is not None:
                out.append(row)
    out.sort(key=lambda entry: (entry["repo_prefix"], entry["pr_number"]))
    return out


def _user_decision_row(repo: Mapping[str, object], pr: object, gh_slug: str) -> _JSON | None:
    """The banner row for one PR blocked on a user decision; ``None`` for any other PR."""
    if not isinstance(pr, Mapping) or not pr.get("blocked_on_user_decision"):
        return None
    pr_number_raw = pr.get("pr_number")
    try:
        pr_number = int(pr_number_raw) if pr_number_raw is not None else 0
    except (TypeError, ValueError):
        return None
    return {
        "repo_prefix": str(repo.get("repo_prefix") or ""),
        "executor": str(repo.get("executor") or ""),
        "pr_number": pr_number,
        "reason": str(pr.get("blocked_reason") or "user_decision"),
        "url": f"https://github.com/{gh_slug}/pull/{pr_number}"
        if gh_slug
        else "",
        "daemon_live": bool(repo.get("pid_running")),
    }


def _dedupe_user_decisions(decisions: Sequence[Mapping[str, object]]) -> list[_JSON]:
    """Collapse duplicate decision rows from stale daemon state dirs.

    When the same ``(executor, repo_prefix, pr_number)`` triple appears
    across multiple state dirs (e.g. one live + several stale), the
    aggregate's ``daemon_live`` is True iff at least one source was
    live. That way the UI's "hide decisions from dead daemons" filter
    still keeps actionable decisions that happen to have stale copies.
    """

    by_key: dict[tuple[str, str, int], _JSON] = {}
    for decision in decisions:
        executor = str(decision.get("executor") or "")
        repo_prefix = str(decision.get("repo_prefix") or "")
        pr_number = _as_int(decision.get("pr_number"))
        if pr_number <= 0:
            continue
        key = (executor, repo_prefix, pr_number)
        existing = by_key.get(key)
        if existing is None:
            row: _JSON = dict(decision)
            row["duplicate_count"] = 1
            row["daemon_live"] = bool(decision.get("daemon_live"))
            by_key[key] = row
            continue
        _merge_duplicate_decision(existing, decision)
    return sorted(
        by_key.values(),
        key=lambda entry: (
            str(entry.get("repo_prefix") or ""),
            _as_int(entry.get("pr_number")),
        ),
    )


def _merge_duplicate_decision(existing: _JSON, decision: Mapping[str, object]) -> None:
    """Fold a duplicate row into the first one seen: count it, OR its liveness, fill blanks."""
    existing["duplicate_count"] = _as_int(existing.get("duplicate_count"), 1) + 1
    if decision.get("daemon_live"):
        existing["daemon_live"] = True
    if not existing.get("reason") and decision.get("reason"):
        existing["reason"] = str(decision.get("reason") or "")
    if not existing.get("url") and decision.get("url"):
        existing["url"] = str(decision.get("url") or "")


def _guess_gh_slug(repo_prefix: str) -> str:
    """Map a daemon state-dir prefix to a likely GitHub slug.

    Operator's repos all live under ``hadrien-de-march/<name>``. The
    state-dir prefix is e.g. ``hstack-pr-daemon`` or ``loseit-pr-daemon``;
    strip the suffix. KLLM is the only special-case (lower-case state
    dir vs ``lose-it`` repo).
    """

    name = repo_prefix
    if name.endswith("-pr-daemon"):
        name = name[: -len("-pr-daemon")]
    name = name.split("/")[-1]
    # Keep repo names split so hstack's plain-template donor rewrites do
    # not collapse this cross-repo lookup table in consumer renders.
    overrides = {
        "k" + "llm": "Kieu" + "LLM",
        "q" + "tp": "QuantTrading" + "Poule",
        "d" + "s": "Data" + "sight",
    }
    if name.lower() in overrides:
        return f"hadrien-de-march/{overrides[name.lower()]}"
    return f"hadrien-de-march/{name}"


def _worktree_lock_heartbeat_index(
    *, read_errors: list[_JSON] | None = None
) -> dict[str, float]:
    """Return heartbeat mtimes keyed by claimed worktree real path."""

    lock_tmpdir = os.environ.get("HSTACK_WORKTREE_LOCK_TMPDIR") or "/tmp"
    try:
        with os.scandir(lock_tmpdir) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
    except OSError as exc:
        _append_read_error(read_errors, lock_tmpdir, f"worktree lock scan failed: {type(exc).__name__}: {exc}")
        return {}
    out: dict[str, float] = {}
    for entry in entries:
        if not entry.name.startswith("hstack-worktree-") or not entry.name.endswith(".lock"):
            continue
        if not entry.is_dir(follow_symlinks=False):
            continue
        found = _lock_heartbeat(entry.path, read_errors)
        if found is not None:
            out[found[0]] = found[1]
    return out


def _lock_heartbeat(lock_dir: str, read_errors: list[_JSON] | None) -> tuple[str, float] | None:
    """``(real worktree path, heartbeat mtime)`` for one worktree lock dir, when it records both."""
    worktree_path_file = os.path.join(lock_dir, "worktree_path")
    worktree_path = (
        _read_optional_regular_text(
            worktree_path_file,
            read_errors=read_errors,
            error_prefix="worktree lock path read failed",
        )
        or ""
    ).strip()
    if not worktree_path:
        return None
    heartbeat_mtime = _file_mtime(os.path.join(lock_dir, "heartbeat"))
    if heartbeat_mtime is None:
        return None
    return os.path.realpath(worktree_path), heartbeat_mtime


def _worktree_lock_heartbeat_mtime(
    slot_path: str, slot: str, heartbeat_index: Mapping[str, float] | None = None
) -> float | None:
    """Return the heartbeat mtime for the lock that owns ``slot_path``."""

    del slot
    index = heartbeat_index if heartbeat_index is not None else _worktree_lock_heartbeat_index()
    return index.get(os.path.realpath(slot_path))
