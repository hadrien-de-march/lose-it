#!/usr/bin/env python3
"""Identify a live hllm keeper's intentional background QoS holds (hstack#4090)."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import TypeGuard

SCHEMA = "hstack-hllm-background-holds/1"
# The keeper rewrites the file every supervisor tick (5 s), but one tick includes its own ps listing, measured at up to
# 60 s under CI load on a shared Mac. A dead keeper fails the pid check and an unload deletes the file, so this bound
# only limits how long a hung supervisor can keep CI held.
MAX_HOLD_AGE_SECONDS = 60.0


def holds_path() -> Path:
    return Path(os.environ.get("HSTACK_HLLM_BACKGROUND_HOLDS", Path.home() / ".hstack/hllm/background-holds.json"))


def _positive_pid(value: object) -> TypeGuard[int]:
    return type(value) is int and 0 < value <= 2**31 - 1


def _validated_pids(state: object, now: float) -> set[int]:
    if not isinstance(state, dict) or state.get("schema") != SCHEMA:
        raise ValueError(f"expected schema {SCHEMA}")
    written = state.get("written_at")
    if not isinstance(written, (int, float)) or isinstance(written, bool) or not math.isfinite(written):
        raise ValueError("written_at must be finite epoch seconds")
    age = now - written
    if not 0 <= age <= MAX_HOLD_AGE_SECONDS:
        raise ValueError(f"stale or future written_at (age {age:.1f}s; allowed 0..{MAX_HOLD_AGE_SECONDS:g}s)")
    keeper = state.get("keeper_pid")
    pids = state.get("pids")
    if not _positive_pid(keeper) or not isinstance(pids, list) or not all(_positive_pid(pid) for pid in pids):
        raise ValueError("keeper_pid and pids must be positive process IDs")
    try:
        os.kill(keeper, 0)
    except ProcessLookupError as exc:
        raise ValueError(f"keeper pid {keeper} is dead") from exc
    except PermissionError:
        pass
    return set(pids)


def is_held(pid: int) -> bool:
    path = holds_path()
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError) as exc:
        print(f"WARNING: hllm holds {path}: {exc}; treating pid {pid} as not held", file=sys.stderr)
        return False
    try:
        return pid in _validated_pids(json.loads(raw), time.time())
    except (OSError, ValueError, OverflowError) as exc:
        print(f"WARNING: hllm holds {path}: {exc}; treating pid {pid} as not held", file=sys.stderr)
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pid", type=int)
    parser.add_argument("label", nargs="?", default="Process")
    args = parser.parse_args()
    if not is_held(args.pid):
        return 1
    print(f"{args.label} held in background QoS by the hllm keeper while a model is loaded: {args.pid} (hstack#4090)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
