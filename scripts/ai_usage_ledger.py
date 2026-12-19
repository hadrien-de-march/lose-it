"""Agent Review usage from the CI usage ledgers, as share-method events (hstack#3436).

`agent-review.sh` runs `codex exec --ephemeral`, which leaves no transcript, so `record_codex_review_usage`
appends each review's token usage to a ledger INSIDE the CODEX_HOME it used,
`<CODEX_HOME>/hstack-review-usage.jsonl`. This module reads those ledgers for one Codex account and turns
each review into a CI event, so a review's cost shows as CI instead of being spread over the sessions.

Where the ledgers are comes from the Codex sources config (`--codex-sources`). Every local and SSH source
there names its `account` and its `root`, `<CODEX_HOME>/sessions`, so its ledger is exactly
`<CODEX_HOME>/hstack-review-usage.jsonl`: nothing about the runner user's home is guessed. A ledger row
also names the `account_home` its review used, and is charged only when that home is one of the account's.
Each ledger file is read once: local files directly, remote ones by `ssh <host> cat` in parallel with a
short timeout. An absent ledger cannot establish whether that home previously ran ephemeral reviews. An unreachable
ledger, or a review without or with partial usage, is a PROBLEM that makes the reading incomplete.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ai_usage_common import CI, Options
from ai_usage_share import CODEX_WEIGHTS, Event
from claude_usage_burn_sources import load_config
from codex_usage_burn_remote import review_row

LEDGER = "hstack-review-usage.jsonl"  # inside the CODEX_HOME the review used
LEDGER_ENV = "HSTACK_AI_USAGE_LEDGER"  # the same override record_codex_review_usage writes to
SSH_TIMEOUT = 10.0  # UNVALIDATED: bounds one remote read; the whole pass is bounded by the slowest host
Ledger = tuple[str, str]  # (ssh host, "" for this machine; ledger path)


def ledger_files(config_path: str, account: str, local_homes: list[str]) -> dict[Ledger, set[str]]:
    """Each ledger that can hold this account's reviews, with the account's CODEX_HOMEs it serves.

    LOCAL ledgers come from ``local_homes``: the homes whose server reading answered with THIS account in this run,
    so a local review is never charged to another account, config or no config (hstack#3459 review). The config
    contributes only this account's SSH sources. This machine's ledger honours the writer's own override."""
    local = os.environ.get(LEDGER_ENV)
    files: dict[Ledger, set[str]] = {}
    for home in local_homes:
        files.setdefault(("", local or f"{home}/{LEDGER}"), set()).add(home)
    path = Path(config_path).expanduser()
    for source in load_config(str(path)).sources if path.is_file() else []:
        if source.account != account or not source.ssh:
            continue
        # A remote `~` is the REMOTE user's home: expanding it here would ask that host for THIS machine's path.
        codex_home = os.path.dirname(source.root.rstrip("/"))
        files.setdefault((source.ssh, f"{codex_home}/{LEDGER}"), set()).add(codex_home)
    return files


def _read(ledger: Ledger, timeout: float) -> str | None:
    """The ledger's text; None ONLY when it provably does not exist (that home never ran a review). Anything else
    -- a permission error on the file or on a directory above it, a dead host -- raises with its cause, because
    `test -f` style probes read "cannot see it" as "not there" (hstack#3459 review)."""
    host, path = ledger
    if not host:
        try:
            return Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
    done = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", host,
                           f"LC_ALL=C cat {remote_path(path)}"],
                          capture_output=True, text=True, timeout=timeout, check=False)
    if done.returncode == 0:
        return done.stdout
    if done.returncode == 1 and done.stderr.strip().endswith("No such file or directory"):
        return None
    raise OSError(f"ssh rc={done.returncode}: {done.stderr.strip()[-200:]}")


def remote_path(path: str) -> str:
    """``path`` for the remote shell: a leading ``~/`` becomes ``"$HOME"/`` so THAT host expands it, and the rest
    is quoted."""
    return '"$HOME"/' + shlex.quote(path[2:]) if path.startswith("~/") else shlex.quote(path)


def charged(account_home: str, homes: set[str]) -> bool:
    """Whether a ledger row's CODEX_HOME is one of the account's. A row records the absolute path the review
    used, so a configured remote ``~/<dir>`` matches it by its ``/<dir>`` suffix: every row in one ledger file
    comes from that one user's home."""
    return account_home in homes or any(
        home.startswith("~/") and account_home.endswith("/" + home[2:]) for home in homes)


def _weight(tokens: dict) -> float:
    w = CODEX_WEIGHTS
    return tokens["input"] * w["input"] + tokens["cached"] * w["cache_read"] + tokens["output"] * w["output"]


def parse(text: str, homes: set[str], where: str, since: float) -> tuple[list[Event], list[str]]:
    """Retain historical execution identity for descendants; the caller filters chargeable events by since."""
    events, problems = [], []
    for lineno, line in enumerate(text.splitlines(keepends=True), 1):
        location = f"{where}:{lineno}"
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row.get("account_home"), str) or not row["account_home"]:
                raise ValueError("account_home UNKNOWN")
            if not charged(row["account_home"], homes):
                continue
            parsed = review_row(row, location)
            if parsed["partial"] or not parsed["review_id"]:
                problems.append(f"{location}: {parsed['partial'] or 'review identity UNKNOWN'}")
            events.append(Event(parsed["at"], _weight(row["tokens"]), parsed["session"], CI, parsed["label"],
                                parsed["review_id"], parsed["event_id"], row["tokens"]))
        except json.JSONDecodeError as exc:
            if line.endswith("\n"):
                problems.append(f"{location}: malformed ledger line: {exc}")
            else:
                problems.append(f"{location}: partial ledger tail; review coverage UNKNOWN until append completes")
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            problems.append(f"{location}: malformed or unmeasured review: {exc}")
    return events, problems


def ledger_events(options: Options, account: str, since: float,
                  local_homes: list[str]) -> tuple[list[Event], list[str], list[str]]:
    """Every review of this account since ``since``, from every ledger its sources point to, read in parallel.

    Returns (events, notices, problems). The notice is the one-line count; every PROBLEM (an unreachable ledger
    with its cause, reviews without or with partial usage, malformed lines) makes the reading incomplete."""
    files = ledger_files(options.codex_sources, account, local_homes)

    def one(item: tuple[Ledger, set[str]]) -> tuple[str, list[Event], list[str]]:
        (host, path), homes = item
        where = f"{host + ':' if host else ''}{path}"
        try:
            text = _read((host, path), SSH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
            cause = " ".join(str(exc).split())[:120]  # one line: an ssh error spans several
            return "unreachable", [], [f"{where} ({type(exc).__name__}: {cause})"]
        if text is None:
            return "absent", [], [f"{where}: ledger absent; historical review coverage UNKNOWN"]
        return "read", *parse(text, homes, where, since)

    events, problems, states = [], [], {"read": 0, "absent": 0, "unreachable": 0}
    with ThreadPoolExecutor(max_workers=max(1, min(16, len(files)))) as pool:
        for state, found, said in pool.map(one, files.items()):
            states[state] += 1
            events += found
            problems += [f"unreachable {said[0]}"] if state == "unreachable" else said
    return deduplicate(events), [summary(states)], problems


def summary(states: dict[str, int]) -> str:
    """The one-line count; each unreachable ledger is named, with its cause, among the problems."""
    return f"review ledgers: {states['read']} read, {states['absent']} absent, {states['unreachable']} unreachable"


def deduplicate(events: list[Event]) -> list[Event]:
    """Copied ledger executions count once; different retries retain distinct event IDs."""
    seen: dict[str, Event] = {}
    for event in events:
        if event.event_id in seen and seen[event.event_id] != event:
            raise ValueError(f"conflicting review execution {event.event_id}; usage UNKNOWN")
        seen[event.event_id] = event
    return list(seen.values())
