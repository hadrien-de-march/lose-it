#!/usr/bin/env python3
"""Content-free Codex rollout reader piped over SSH stdin; stdlib, Python 3.9+.
CLI 0.161.0: cached/reasoning are subsets. Count cumulative deltas, never repeated totals.
"""

import argparse
import hashlib
import json
import math
import os
from datetime import datetime, timezone

FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "cache_write_input_tokens", "reasoning_output_tokens")
WEEK_MINUTES = 10080


def timestamp(value):
    """An offset-bearing ISO instant, in epoch seconds."""
    if not isinstance(value, str):
        raise ValueError("timestamp must be an ISO string with offset")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no offset")
    return parsed.astimezone(timezone.utc).timestamp()  # noqa: UP017


def counts(value):
    """Validated cumulative counters; the optional cache-write field defaults to zero."""
    if not isinstance(value, dict):
        raise ValueError("total_token_usage must be an object")
    result = [value.get(k, 0) for k in FIELDS]
    if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in result):
        raise ValueError("token counters must be nonnegative integers")
    if not all(k in value for k in FIELDS[:3]):
        raise ValueError("missing input/cached/output token counters")
    if result[1] > result[0] or result[4] > result[2]:
        raise ValueError("cached/reasoning subset exceeds input/output")
    return result


def counter_delta(info, total, previous):
    """A measured delta; missing initial baselines or regressions cannot prove usage."""
    if previous is None:
        delta = counts(info.get("last_token_usage"))
        if delta != total:
            raise ValueError("initial cumulative history predates this rollout; baseline coverage UNKNOWN")
    else:
        delta = [n - old for n, old in zip(total, previous)]
    if any(n < 0 for n in delta):
        raise ValueError("cumulative counters decreased; cannot attribute this segment")
    if delta[1] > delta[0] or delta[4] > delta[2]:
        raise ValueError("counter delta has cached/reasoning subset exceeding input/output")
    return delta


def weekly(payload, at, where):
    """Weekly readings in either slot; never confuse a five-hour window with a week."""
    limits = payload.get("rate_limits")
    if limits is None:
        return []
    if not isinstance(limits, dict):
        raise ValueError("rate_limits must be an object or null")
    result = []
    for slot in ("primary", "secondary"):
        window = limits.get(slot)
        if window is None:
            continue
        if not isinstance(window, dict):
            raise ValueError("rate-limit window must be an object")
        if window.get("window_minutes") != WEEK_MINUTES:
            continue
        used, reset = window.get("used_percent"), window.get("resets_at")
        if (isinstance(used, bool) or not isinstance(used, (int, float))
                or not math.isfinite(used) or not 0 <= used <= 100):
            raise ValueError("weekly used_percent must be finite in [0,100]")
        if isinstance(reset, bool) or not isinstance(reset, int) or reset <= at:
            raise ValueError("weekly resets_at must be a future epoch second")
        result.append(dict(at=at, used_percent=used, resets_at=reset, where=where, slot=slot))
    return result


def review_identity(row):
    """A workflow job's review, stable across attempts and independent of its runner."""
    values = [row.get(k) for k in ("repo", "pr", "sha", "run_id", "job")]
    if any(not isinstance(v, str) or not v.strip() for v in values):
        return ""
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def review_row(row, where, since=None):
    """Normalize a ledger execution; an explicit cutoff permits expired gap metadata."""
    at, tokens = row["at"], row.get("tokens")
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
        raise ValueError("review timestamp must be finite epoch seconds")
    historical_gap = (since is not None and at < since and "tokens" in row and tokens is None
                      and isinstance(row.get("reason"), str) and bool(row["reason"]))
    values = [None] * 4  # An expired gap supplies ancestry only, never a synthetic zero-token event.
    if not historical_gap:
        if not isinstance(tokens, dict):
            raise ValueError("review usage UNKNOWN: " + str(row.get("reason") or "missing tokens"))
        values = [tokens.get(k, 0) for k in ("input", "cached", "output", "reasoning")]
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in values):
            raise ValueError("review token counters must be nonnegative integers")
        if any(k not in tokens for k in ("input", "cached", "output")) or values[3] > values[2]:
            raise ValueError("review token counters missing or reasoning exceeds output")
    if any(not isinstance(row.get(k, ""), str) for k in ("repo", "model")):
        raise ValueError("review repo/model metadata must be strings")
    identity = review_identity(row)
    event = row.get("event_id") or hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
    if not isinstance(event, str):
        raise ValueError("review event_id must be a string")
    session = row.get("thread_id") or "review:" + event
    if not isinstance(session, str):
        raise ValueError("review thread_id must be a string")
    return dict(at=at, session=session, parent="", cwd="", origin=row.get("repo") or "",
                kind="review", review_id=identity, event_id="review:" + event, where=where,
                model=row.get("model") or "unknown", input=values[0], cache_read=values[1],
                output=values[2], reasoning=values[3], cache_write=0,
                partial=row.get("partial") or "", label=f"review {row.get('repo', '?')}#{row.get('pr', '?')}")


class Reader:
    def __init__(self, since):
        self.since = since
        self.events = {}
        self.readings = []
        self.reading_states = {}
        self.sessions = {}
        self.models = {}
        self.stats = dict(files=0, lines=0, malformed=0, malformed_at=[], partial_tail=0, duplicates=0, replayed_readings=0)

    def bad(self, where, reason):
        self.stats["malformed"] += 1
        if len(self.stats["malformed_at"]) < 5:
            self.stats["malformed_at"].append(where + ": " + reason)

    def parse(self, raw, where):
        if not raw.strip():
            return None
        self.stats["lines"] += 1
        try:
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                raise ValueError("record must be an object")
            return obj
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            if not raw.endswith(b"\n"):
                self.stats["partial_tail"] += 1
            else:
                self.bad(where, str(exc))
        except ValueError as exc:
            self.bad(where, str(exc))
        return None

    def meta(self, payload):
        session = payload.get("id") or payload.get("session_id")
        if not isinstance(session, str) or not session:
            raise ValueError("session_meta has no session id")
        cwd = payload.get("cwd", "")
        git = payload.get("git") or {}
        if not isinstance(cwd, str) or not isinstance(git, dict):
            raise ValueError("session_meta cwd/git has invalid type")
        origin = git.get("repository_url", "")
        if not isinstance(origin, str):
            raise ValueError("git repository_url must be a string")
        parent = parent_of(payload)
        if not isinstance(parent, str):
            raise ValueError("parent_thread_id must be a string")
        if session in self.sessions and self.sessions[session]["parent"] != parent:
            raise ValueError(f"session {session}: conflicting parent identities; ancestry UNKNOWN")
        self.sessions[session] = dict(cwd=cwd, origin=origin, parent=parent, kind=kind_of(payload))
        return session

    def take_readings(self, payload, at, where):
        """Keep first-seen time of consecutive cached snapshots per file/bucket/slot.
        CLI 0.161.0 replayed 28%, then 31% at identical tokens (#3774). This is
        conservative freshness, not a server timestamp; decreases stay visible.
        Live RPC observations use weekly() directly and remain fresh.
        """
        points = weekly(payload, at, where)
        bucket = (payload.get("rate_limits") or {}).get("limit_id")
        if bucket is not None and not isinstance(bucket, str):
            raise ValueError("rate-limit limit_id must be a string or null")
        for point in points:
            key = (bucket, point["slot"])
            state = (point["used_percent"], point["resets_at"])
            if self.reading_states.get(key) == state:
                self.stats["replayed_readings"] += 1
                continue
            self.reading_states[key] = state
            self.readings.append(point)

    def take(self, obj, session, previous, where):
        at = timestamp(obj.get("timestamp"))
        payload = obj["payload"]
        self.take_readings(payload, at, where)
        info = payload.get("info")
        if info is None:
            return previous
        if not session or not isinstance(info, dict):
            raise ValueError("token_count without session_meta or valid info")
        if session not in self.models:
            raise ValueError("token_count missing model identity; percentage UNKNOWN")
        total = counts(info.get("total_token_usage"))
        delta = counter_delta(info, total, previous)
        key = (session, tuple(total))
        if key in self.events:
            self.stats["duplicates"] += 1
        elif at >= self.since and any(delta):
            self.events[key] = dict(
                session=session, at=at, counts=delta, where=where, model=self.models[session],
                event_id=session + ":" + ",".join(map(str, total)), **self.sessions[session],
            )
        return total

    def read_meta(self, path):
        """Ancestry outlives token windows: read old rollout headers without scanning their histories."""
        with open(path, "rb") as handle:
            for lineno, raw in enumerate(handle, 1):
                if not raw.strip():
                    continue
                where = f"{path}:{lineno}"
                obj = self.parse(raw, where)
                try:
                    if obj is None:
                        return
                    if obj.get("type") != "session_meta":
                        raise ValueError("old rollout has no complete initial session_meta; ancestry UNKNOWN")
                    self.meta(obj.get("payload"))
                except (ValueError, TypeError, AttributeError) as exc:
                    self.bad(where, str(exc))
                return

    def set_model(self, session, payload):
        self.models.pop(session, None)
        model = payload.get("model") if isinstance(payload, dict) else None
        if not isinstance(model, str) or not model.strip() or model.lower() == "unknown":
            raise ValueError("turn_context missing model identity: model must be a known nonempty string")
        self.models[session] = model

    def read_file(self, path):
        self.stats["files"] += 1
        session, previous = "", None
        self.reading_states = {}
        with open(path, "rb") as handle:
            for lineno, raw in enumerate(handle, 1):
                where = f"{path}:{lineno}"
                obj = self.parse(raw, where)
                if obj is None:
                    continue
                try:
                    payload = obj.get("payload")
                    if obj.get("type") == "session_meta":
                        session = self.meta(payload)
                        self.models.pop(session, None)
                    elif obj.get("type") == "turn_context":
                        self.set_model(session, payload)
                    elif (
                        obj.get("type") == "event_msg"
                        and isinstance(payload, dict)
                        and payload.get("type") == "token_count"
                    ):
                        previous = self.take(obj, session, previous, where)
                except (ValueError, TypeError, AttributeError) as exc:
                    self.bad(where, str(exc))

    def review_record(self, raw, where):
        before = self.stats["partial_tail"]
        row = self.parse(raw, where)
        if self.stats["partial_tail"] > before:
            pending = self.stats.setdefault("pending_review_tail", [])
            if len(pending) < 5:
                pending.append(where)
        return row

    def read_reviews(self, home):
        self.stats["historical_review_gaps"] = 0
        path = os.environ.get("HSTACK_AI_USAGE_LEDGER") or os.path.join(home, "hstack-review-usage.jsonl")
        try:
            handle = open(path, "rb")
        except FileNotFoundError:
            self.stats["review_ledger"] = "absent"
            return
        self.stats["review_ledger"] = "read"
        with handle:
            for lineno, raw in enumerate(handle, 1):
                where = f"{path}:{lineno}"
                row = self.review_record(raw, where)
                if row is None:
                    continue
                try:
                    charged_home = row.get("account_home")
                    if not isinstance(charged_home, str) or not charged_home:
                        raise ValueError("review account_home UNKNOWN")
                    if os.path.realpath(os.path.expanduser(charged_home)) != os.path.realpath(home):
                        continue
                    event = review_row(row, where, self.since)
                    self.stats["historical_review_gaps"] += int(event["input"] is None)
                    self.take_review(event)
                except (ValueError, TypeError, KeyError) as exc:
                    self.bad(where, str(exc))

    def take_review(self, event):
        if event["at"] >= self.since and (event["partial"] or not event["review_id"]):
            self.bad(event["where"], event["partial"] or "review identity UNKNOWN")
        key = event["event_id"]
        prior = self.events.get(key)
        if prior is not None:
            if {k: v for k, v in prior.items() if k != "where"} != {k: v for k, v in event.items() if k != "where"}:
                raise ValueError("conflicting duplicate review execution")
            self.stats["duplicates"] += 1
            return
        for prior_key, prior in list(self.events.items()):
            if event["input"] is not None and prior["session"] == event["session"] and prior.get("kind") != "review":
                del self.events[prior_key]  # the ledger already contains this parent execution's usage
        keys = ("cwd", "origin", "parent", "kind", "review_id", "label")
        self.sessions[event["session"]] = {k: event[k] for k in keys}
        self.sessions[event["session"]].update(execution_id=event["event_id"], usage_measured=event["input"] is not None)
        if event["at"] >= self.since:
            self.events[key] = event

    def output(self):
        rows = []
        for event in self.events.values():
            raw = event.pop("counts", None)
            if raw is not None:
                event.update(input=raw[0] - raw[1], cache_read=raw[1], output=raw[2],
                             cache_write=raw[3], reasoning=raw[4])
            rows.append(event)
        return dict(rows=rows, readings=self.readings, sessions=self.sessions, **self.stats)


def kind_of(payload):
    """interactive | exec | subagent | unknown, from session_meta's source and originator."""
    source, originator = payload.get("source"), payload.get("originator")
    if isinstance(source, dict) and "subagent" in source:
        return "subagent"
    if source == "exec" and originator == "codex_exec":
        return "exec"
    if source == "cli" and originator == "codex-tui":
        return "interactive"
    return "unknown"


def parent_of(payload):
    """Reconcile both parent fields observed in current Codex spawned-agent headers."""
    source = payload.get("source")
    subagent = source.get("subagent") if isinstance(source, dict) else None
    declared = []
    if payload.get("parent_thread_id") is not None:
        declared.append(("session_meta", payload["parent_thread_id"]))
    if isinstance(subagent, dict) and "thread_spawn" in subagent:
        spawn = subagent["thread_spawn"]
        declared.append(("thread_spawn", spawn.get("parent_thread_id") if isinstance(spawn, dict) else None))
    for where, parent in declared:
        if not isinstance(parent, str) or not parent.strip():
            raise ValueError(f"{where} requires a nonempty parent_thread_id; ancestry UNKNOWN")
    if len({parent for _, parent in declared}) > 1:
        raise ValueError("conflicting session_meta/thread_spawn parent_thread_id; ancestry UNKNOWN")
    return declared[0][1] if declared else ""


def read_root(root, since, include_reviews=True):
    """Read every recently modified rollout, retaining older counters as delta baselines."""
    reader, errors = Reader(since), []
    if not os.path.isdir(root):
        reader.bad(root, "transcript root is not a readable directory; child coverage UNKNOWN")
    walk = os.walk(root, onerror=errors.append) if os.path.isdir(root) else []
    for folder, dirs, names in walk:
        dirs.sort()
        for name in sorted(names):
            path = os.path.join(folder, name)
            if name.startswith("rollout-") and name.endswith(".jsonl"):
                if os.stat(path).st_mtime >= since - 60:
                    reader.read_file(path)
                else:
                    reader.read_meta(path)
    for error in errors:
        reader.bad(root, f"cannot list transcripts: {error}")
    if include_reviews:
        reader.read_reviews(os.path.dirname(os.path.abspath(root)))
    else:
        reader.stats["review_ledger"] = "outside_local_pacing_scope"
    if not os.path.isdir(root) and reader.stats["review_ledger"] == "absent":
        raise SystemExit(f"codex_usage_burn: transcript root {root} is not a readable directory")
    return reader.output()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--since", required=True)
    args = parser.parse_args(argv)
    print(json.dumps(read_root(os.path.expanduser(args.root), timestamp(args.since))))


if __name__ == "__main__":
    main()
