#!/usr/bin/env python3
"""Bounded keep-marker intent reads; PR queries happen only in the unlocked survey."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

MAX_BYTES = 65536


def marker_bytes(path: Path) -> tuple[bytes, os.stat_result]:
    """Never follow a symlink or block opening a FIFO disguised as a marker."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{path}: keep marker is not a regular file")
        with os.fdopen(fd, "rb") as stream:
            fd = -1  # The stream now owns the descriptor, including on a read failure.
            content = stream.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise ValueError(f"{path}: keep marker exceeds {MAX_BYTES} bytes")
    finally:
        if fd >= 0:
            os.close(fd)
    return content, info


def intent(content: bytes, path: Path) -> dict:
    fields = {}
    for number, line in enumerate(content.decode("utf-8").splitlines(), 1):
        match = re.fullmatch(r"\s*(until|pr)\s*=\s*(.*?)\s*", line)
        if match is None:
            continue  # Existing human notes are legacy markers, never permission to reap.
        key, value = match.groups()
        if key in fields:
            raise ValueError(f"{path}:{number}: duplicate {key}= field")
        if key == "pr":
            if not re.fullmatch(r"[1-9][0-9]{0,11}", value):
                raise ValueError(f"{path}:{number}: pr= requires a positive PR number")
            fields[key] = int(value)
        else:
            try:
                moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if moment.tzinfo is None:
                    raise ValueError("timezone required")
                fields[key] = moment.timestamp()
            except ValueError as exc:
                raise ValueError(f"{path}:{number}: until= requires a timezone-aware ISO instant: {exc}") from exc
    return fields


def snapshot(path: Path) -> list[dict]:
    with os.scandir(path) as entries:
        names = sorted(entry.name for entry in entries if entry.name.startswith(".") and entry.name.endswith("-keep"))
    result = []
    for name in names:
        marker = path / name
        content, info = marker_bytes(marker)
        result.append(dict(name=name, sha256=hashlib.sha256(content).hexdigest(),
                           mtime_ns=info.st_mtime_ns, fields=intent(content, marker)))
    return result


def pr_state(repo: str, number: int) -> str:
    if not repo:
        raise ValueError(f"pr={number}: repository identity is missing")
    result = subprocess.run(["gh", "pr", "view", str(number), "--repo", repo, "--json", "state"],
                            capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise ValueError(f"{repo} PR #{number}: gh exited {result.returncode}: {result.stderr.strip()}")
    data = json.loads(result.stdout)
    state = data.get("state") if isinstance(data, dict) else None
    if state not in ("OPEN", "CLOSED", "MERGED"):
        raise ValueError(f"{repo} PR #{number}: unreadable PR state {state!r}")
    return state


def decision(marker: dict, repo: str, now: float, days: tuple[int, int], states: dict) -> dict:
    """``days`` is (stale, expire); expire 0 never expires. An EMPTY marker past expire is released (hstack#4478)."""
    stale_days, expire_days = days
    fields = marker["fields"]
    detail = dict(marker=marker["name"], until=fields.get("until"), pr=fields.get("pr"))
    if "until" in fields and fields["until"] <= now:
        return dict(detail, status="released-expired")
    if "pr" in fields:
        number = fields["pr"]
        if number not in states:
            states[number] = pr_state(repo, number)
        detail["pr_state"] = states[number]
        if states[number] in ("CLOSED", "MERGED"):
            return dict(detail, status="released-pr-finished")
    age = max(0, now - marker["mtime_ns"] / 1e9)
    if not fields and expire_days and age >= expire_days * 86400:
        return dict(detail, status="released-empty-expired", age_days=age / 86400)
    status = "keep-marker-stale" if not fields and age >= stale_days * 86400 else "keep-marker"
    return dict(detail, status=status, age_days=age / 86400)


def append_json(path: Path, value: dict) -> None:
    with path.open("a", encoding="utf-8") as output:
        output.write(json.dumps(value) + "\n")
        output.flush()


def verify_survey(path: Path, markers: list[dict], proof: Path) -> None:
    """An edited/replaced/new marker invalidates the pre-lock authorization; no network under the mutex."""
    found = None
    with proof.open(encoding="utf-8") as source:
        for line in source:
            entry = json.loads(line)
            if not isinstance(entry, dict):
                raise ValueError(f"{proof}: malformed survey record")
            if entry.get("path") == str(path):
                found = entry
    if found is None or found.get("markers") != markers:
        raise ValueError(f"{path}: keep-marker intent changed or has no unlocked survey proof; kept")
    at = found.get("at")
    if type(at) not in (int, float) or not math.isfinite(at) or time.time() < at:
        raise ValueError(f"{path}: survey time is missing or the clock moved backwards; kept")


def evaluate(args: argparse.Namespace) -> str:
    markers = snapshot(args.path)
    if args.phase == "cwd":
        verify_survey(args.path, markers, args.proof)
        return ""
    states: dict = {}
    now = time.time()
    days = (args.stale_days, args.expire_days)
    outcomes = [decision(marker, args.repo, now, days, states) for marker in markers]
    for outcome in outcomes:
        append_json(args.report, dict(path=str(args.path), **outcome))
    kept = [item["status"] for item in outcomes if item["status"].startswith("keep-marker")]
    if kept:
        return "keep-marker-stale" if "keep-marker-stale" in kept else "keep-marker"
    append_json(args.proof, dict(path=str(args.path), markers=markers, at=now))
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", type=Path, required=True)
    parser.add_argument("--phase", choices=("full", "cwd"), required=True)
    parser.add_argument("--repo", default="")
    parser.add_argument("--proof", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--stale-days", type=int, default=7)
    parser.add_argument("--expire-days", type=int, default=0, help="0 (default) = an empty marker never expires")
    args = parser.parse_args()
    try:
        if args.stale_days <= 0:
            raise ValueError("--stale-days must be a positive integer")
        if args.expire_days < 0:
            raise ValueError("--expire-days must be 0 (never) or a positive integer")
        reason = evaluate(args)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"{args.path}: keep-marker probe failed: {exc}", file=sys.stderr)
        return 2
    print(reason or "clear")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
