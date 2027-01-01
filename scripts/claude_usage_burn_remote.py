#!/usr/bin/env python3
"""Self-contained transcript reader for ``claude_usage_burn.py budget`` (stdlib only, Python 3.9+).

It is shipped over SSH stdin (``ssh host python3 - --root DIR --since ISO < this file``) so nothing is copied
to the box, and it also runs in-process for the local source. It prints ONE JSON object:

``{"rows": [...], "titles": {session: title}, "files": N, "lines": N, "malformed": N, "malformed_at": [path:line],
"duplicates": N, "partial_tail": N}``

Each row is the token sum of one ``(session, cwd, branch, pr_repo, account, model, bucket)`` key, where
``bucket`` is the epoch second of a 5-minute slot.
Assistant lines usually carry no ``ownerAccountUuid`` (other line types, such as ``bridge-session``, do), so a
call takes the last owner seen above it in its file, else the first owner seen anywhere in the file. A subagent's
own file names no owner: its calls take the one their SESSION's file had named by then, else the first it names.
Dedupe follows ``claude_usage_burn_scan``: one API call spans several lines sharing ``message.id`` +
``requestId``; the field-wise maximum is kept.
Transcript CONTENT is never read into the output: only ids, paths, titles and counts.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

BUCKET_SECONDS = 300
MTIME_SLACK_SECONDS = 60
SYNTHETIC_MODEL = "<synthetic>"
TITLE_FIELDS = {"custom-title": "customTitle", "agent-name": "agentName", "ai-title": "aiTitle"}
TITLE_RANK = {"custom-title": 0, "agent-name": 1, "ai-title": 2}
USAGE_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def parse_ts(value: object) -> float | None:
    """UTC epoch seconds of an ISO timestamp with an offset, else None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).timestamp()  # noqa: UP017 (datetime.UTC needs Python 3.11)


def usage_counts(usage):
    """(input, cache_write, cache_read, output), or None when no known key or a bad value."""
    if not isinstance(usage, dict) or not any(key in usage for key in USAGE_KEYS):
        return None
    counts = []
    for key in USAGE_KEYS:
        value = usage.get(key)
        if value is None:
            value = 0
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        counts.append(value)
    return tuple(counts)


def _str(value):
    return value if isinstance(value, str) else ""


def call_attrs(obj, message, session_hint):
    """The attribution fields of one assistant line."""
    return (
        _str(obj.get("sessionId")) or session_hint,
        _str(obj.get("cwd")),
        _str(obj.get("gitBranch")),
        _str(obj.get("prRepository")),
        _str(obj.get("ownerAccountUuid")),
        _str(message.get("model")) or "unknown",
    )


def dedupe_key(message, obj, path, lineno):
    msg_id, req_id, uuid = message.get("id"), obj.get("requestId"), obj.get("uuid")
    if isinstance(msg_id, str) and msg_id:
        request = req_id if isinstance(req_id, str) else ""
        return f"{msg_id}|{request}"
    if isinstance(uuid, str) and uuid:
        return "uuid:" + uuid
    return f"{path}:{lineno}"


def adopt_session_owners(calls: dict[str, tuple[tuple[str, ...], float, tuple[int, ...]]], unnamed: dict[str, str],
                         logins: dict[str, list[tuple[float, str]]]) -> None:
    """Calls of a file that names no owner take their session's at that time. Run it after the last file: a
    subagent's file may be read before its session's. The session is found by its FILE: two projects can hold one
    session id, each with its own logins."""
    for key, session_file in unnamed.items():
        attrs, ts, counts = calls[key]
        named = logins.get(session_file)
        if attrs[4] or not named:
            continue
        owner = ([who for at, who in named if at < ts] or [named[0][1]])[-1]
        calls[key] = (attrs[:4] + (owner,) + attrs[5:], ts, counts)


#: How many malformed ``path:line`` locations a read reports (the count is always complete).
MALFORMED_AT_LIMIT = 5


class Reader:
    def __init__(self, since):
        self.since = since
        self.calls = {}
        self.titles = {}
        self.stats = {"files": 0, "lines": 0, "malformed": 0, "duplicates": 0, "partial_tail": 0, "malformed_at": []}
        self.owner = ""  # last ownerAccountUuid seen in the file being read
        self.pending = []  # call keys of this file still without an owner
        self.session_file = ""  # the transcript of the session that the file being read belongs to
        self.unnamed = {}  # key of a call read before its file named an owner -> that transcript
        self.logins = {}  # file -> [(time of the line above the owner line, owner)], one per change of owner

    def _take_title(self, obj, session_hint):
        kind = obj.get("type")
        text = _str(obj.get(TITLE_FIELDS[kind]))
        session = _str(obj.get("sessionId")) or session_hint
        if not text or not session:
            return
        rank = TITLE_RANK[kind]
        if session not in self.titles or rank < self.titles[session][0]:
            self.titles[session] = (rank, text[:80])

    def _take_call(self, obj, path, lineno, session_hint):
        message = obj.get("message")
        if not isinstance(message, dict) or message.get("model") == SYNTHETIC_MODEL:
            return
        usage, ts = message.get("usage"), parse_ts(obj.get("timestamp"))
        if usage is None or (ts is not None and ts < self.since):
            return
        counts = usage_counts(usage)
        if counts is None or ts is None:
            self._malformed(f"{path}:{lineno}")
            return
        attrs = call_attrs(obj, message, session_hint)
        key = dedupe_key(message, obj, path, lineno)
        if not attrs[4]:
            attrs = attrs[:4] + (self.owner,) + attrs[5:]
            if not self.owner:
                self.pending.append(key)
                self.unnamed[key] = self.session_file
        previous = self.calls.get(key)
        if previous is not None:
            self.stats["duplicates"] += 1
            counts = tuple(max(a, b) for a, b in zip(previous[2], counts))
            ts = min(previous[1], ts)
        self.calls[key] = (attrs, ts, counts)

    def _adopt_first_owner(self, first_owner):
        """Calls above the file's first owner line take that owner (a session has one account)."""
        for key in self.pending:
            attrs, ts, counts = self.calls[key]
            if not attrs[4]:
                self.calls[key] = (attrs[:4] + (first_owner,) + attrs[5:], ts, counts)

    def _parse(self, raw, where):
        """The line's JSON object, or None: blank; an unterminated last line still being appended (partial_tail);
        or malformed, counted with its ``path:line`` (the first MALFORMED_AT_LIMIT kept) so the report can name it."""
        if not raw.strip():
            return None
        self.stats["lines"] += 1
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            return obj
        if not raw.endswith(b"\n"):
            self.stats["partial_tail"] += 1
            return None
        self._malformed(where)
        return None

    def _malformed(self, where):
        self.stats["malformed"] += 1
        if len(self.stats["malformed_at"]) < MALFORMED_AT_LIMIT:
            self.stats["malformed_at"].append(where)

    def read_file(self, path, session_hint, session_file):
        self.stats["files"] += 1
        self.owner, self.pending, self.session_file, first_owner = "", [], session_file, ""
        last = 0.0  # an owner line carries no time of its own: it takes that of the last line that has one
        with open(path, "rb") as handle:
            for lineno, raw in enumerate(handle, 1):
                obj = self._parse(raw, f"{path}:{lineno}")
                if obj is None:
                    continue
                seen = _str(obj.get("ownerAccountUuid"))
                if seen and seen != self.owner:
                    self.logins.setdefault(path, []).append((last, seen))
                    self.owner, first_owner = seen, first_owner or seen
                last = parse_ts(obj.get("timestamp")) or last
                if obj.get("type") == "assistant":
                    self._take_call(obj, path, lineno, session_hint)
                elif obj.get("type") in TITLE_FIELDS:
                    self._take_title(obj, session_hint)
        if first_owner:
            self._adopt_first_owner(first_owner)

    def rows(self):
        buckets = {}
        for attrs, ts, counts in self.calls.values():
            key = attrs + (int(ts // BUCKET_SECONDS) * BUCKET_SECONDS,)
            slot = buckets.setdefault(key, [0, 0, 0, 0, 0])
            for index, value in enumerate(counts):
                slot[index] += value
            slot[4] += 1
        names = ("session", "cwd", "branch", "pr_repo", "account_uuid", "model", "bucket")
        fields = ("input", "cache_write", "cache_read", "output", "calls")
        return [dict(zip(names, key), **dict(zip(fields, slot))) for key, slot in sorted(buckets.items())]


def session_hint_of(root, path):
    """Session id from the file location: ``<project>/<session>.jsonl`` or ``<project>/<session>/subagents/..``."""
    parts = os.path.relpath(path, root).split(os.sep)
    if len(parts) >= 3:
        return parts[1]
    return os.path.splitext(parts[-1])[0]


def session_file_of(root: str, path: str) -> str:
    """The session's own transcript: ``<project>/<session>.jsonl`` for a file under ``<project>/<session>/``, else
    ``path`` itself."""
    parts = os.path.relpath(path, root).split(os.sep)
    return os.path.join(root, parts[0], parts[1] + ".jsonl") if len(parts) >= 3 else path


def read_root(root, since):
    """Read every transcript under ``root`` that can hold a line at or after ``since`` (epoch seconds)."""
    if not os.path.isdir(root):
        raise SystemExit(f"claude_usage_burn_remote: transcript root {root} is not a readable directory")
    reader = Reader(since)
    errors = []
    floor = since - MTIME_SLACK_SECONDS
    for dirpath, _dirs, names in os.walk(root, onerror=errors.append):
        for name in names:
            path = os.path.join(dirpath, name)
            if name.endswith(".jsonl") and os.stat(path).st_mtime >= floor:
                reader.read_file(path, session_hint_of(root, path), session_file_of(root, path))
    if errors:
        raise SystemExit(f"claude_usage_burn_remote: cannot list under {root}: {errors[0]}")
    adopt_session_owners(reader.calls, reader.unnamed, reader.logins)
    return {
        "rows": reader.rows(),
        "titles": {session: title for session, (_rank, title) in reader.titles.items()},
        **reader.stats,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="emit per-bucket Claude token sums as JSON")
    parser.add_argument("--root", required=True)
    parser.add_argument("--since", required=True, help="ISO timestamp with offset; older lines are skipped")
    args = parser.parse_args(argv)
    since = parse_ts(args.since)
    if since is None:
        raise SystemExit(f"claude_usage_burn_remote: --since {args.since!r} is not an ISO timestamp with offset")
    json.dump(read_root(os.path.expanduser(args.root), since), sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
