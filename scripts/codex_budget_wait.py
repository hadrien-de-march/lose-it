#!/usr/bin/env python3
"""Local cooldown watcher for an explicitly authorized Codex operating estimate."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from claude_usage_burn_model import BurnError
from codex_usage_burn_remote import read_root
from codex_usage_burn_report import record_parent, resolve_session, root_session

CLASSES = ("input", "cache_read", "output", "cache_write")
PARIS = ZoneInfo("Europe/Paris")


def number(value: object, name: str) -> float:
    """Require a finite nonnegative JSON number, never a boolean."""
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{name}: expected a finite nonnegative number")
    return float(value)


def coefficients(raw: object) -> dict:
    """Require explicit model/class coefficients in weekly percentage points per token."""
    if not isinstance(raw, dict) or not raw:
        raise ValueError("coefficients: expected a nonempty model mapping")
    result = {}
    for model, classes in raw.items():
        if not isinstance(model, str) or not model.strip() or model.lower() == "unknown":
            raise ValueError(f"coefficients: invalid model {model!r}")
        if not isinstance(classes, dict) or not classes or set(classes) - set(CLASSES):
            raise ValueError(f"coefficients[{model}]: expected input/cache_read/output/cache_write mapping")
        result[model] = {k: number(v, f"coefficient {model}/{k}") for k, v in classes.items()}
        if not any(result[model].values()):
            raise ValueError(f"coefficients[{model}]: at least one coefficient must be positive")
    return result


def load_policy(path: Path) -> dict:
    """Reload authorization, scope, coefficients and reserve at every checkpoint."""
    raw = path.read_bytes()
    p = json.loads(raw)
    if not isinstance(p, dict) or p.get("estimate_authorized") is not True:
        raise ValueError(f"{path}: operating estimate requires explicit operator authorization")
    for key in ("authorization_note", "provenance", "account", "session"):
        if not isinstance(p.get(key), str) or not p[key].strip():
            raise ValueError(f"{path}: {key} must be a nonempty string")
    roots = p.get("roots")
    if not isinstance(roots, list) or not roots or any(not isinstance(r, str) or not r.strip() for r in roots):
        raise ValueError(f"{path}: roots must be a nonempty list of local rollout directories")
    p["roots"] = sorted({str(Path(r).expanduser().resolve()) for r in roots})
    for key in ("hard_cap", "working_limit", "batch_and_checkpoint_reserve"):
        p[key] = number(p.get(key), key)
    if not 0 < p["batch_and_checkpoint_reserve"] <= p["working_limit"] <= p["hard_cap"]:
        raise ValueError(f"{path}: require 0 < reserve <= working_limit <= hard_cap")
    p["coefficients"] = coefficients(p.get("coefficients"))
    p["policy_sha256"] = hashlib.sha256(raw).hexdigest()
    return p


def collect(policy: dict, since: float) -> tuple[list, dict, int]:
    """Reuse measured counter deltas and ancestry; reconcile copies across local roots."""
    events, parents, owners, partial = {}, {}, {}, 0
    for root in policy["roots"]:
        try:
            # The operating estimate covers a recorded rollout family. Review
            # ledgers belong to the full account report and its per-review table.
            data = read_root(root, since, include_reviews=False)
        except SystemExit as exc:
            raise ValueError(str(exc)) from exc
        if data["malformed"]:
            raise ValueError(f"{root}: malformed rollout records: {data['malformed_at']}")
        partial += data["partial_tail"]
        for session, meta in data["sessions"].items():
            record_parent(parents, owners, session, policy["account"], meta, root)
        for row in data["rows"]:
            prior = events.get(row["event_id"])
            keys = ("session", "model", "at", "parent", *CLASSES, "reasoning")
            if prior is not None and any(row[k] != prior[k] for k in keys):
                raise ValueError(f"event {row['event_id']}: conflicting copied counters/model/time/ancestry")
            events[row["event_id"]] = row
    for session in parents:
        root_session(session, parents)
    return list(events.values()), parents, partial


def price(row: dict, policy: dict) -> float:
    """Price measured features without counting reasoning output twice."""
    weights = policy["coefficients"].get(row["model"], {})
    missing = [key for key in CLASSES if row[key] and key not in weights]
    if missing:
        raise ValueError(f"{row['session']}: missing coefficient for {row['model']}/{','.join(missing)}")
    return number(math.fsum(row[k] * weights.get(k, 0) for k in CLASSES), "estimated event points")


def admission(policy: dict, rows: list, parents: dict, now: float) -> dict:
    """Estimate the rolling hour and earliest expiry admitting the reserved next batch."""
    family = resolve_session({policy["account"]: rows}, parents, policy["session"])
    selected = [r for r in rows if r["session"] in family]
    if any(r["at"] > now for r in selected):
        raise ValueError("session family has future counter timestamps; cannot estimate the current hour")
    events = sorted((r["at"] + 3600, price(r, policy)) for r in selected if now - 3600 < r["at"] <= now)
    spent = math.fsum(cost for _, cost in events)
    available = policy["working_limit"] - policy["batch_and_checkpoint_reserve"]
    ready_at = now
    if spent > available:
        for index, (expiry, _) in enumerate(events):
            ready_at = expiry
            if math.fsum(cost for _, cost in events[index + 1:]) <= available:
                break
    return dict(
        status="estimated_ready" if spent <= available else "waiting_for_budget",
        estimated_hour_points=spent, next_check_epoch=ready_at,
        measured_family_tokens={k: sum(r[k] for r in selected if now - 3600 < r["at"] <= now) for k in CLASSES},
        included_sessions=sorted(family),
    )


def paris(at: float) -> str:
    """Render an unambiguous Paris timestamp for human-facing receipts."""
    return datetime.fromtimestamp(at, PARIS).isoformat()


def checkpoint(policy: dict) -> dict:
    """Read locally, then timestamp the decision after collection has completed."""
    rows, parents, partial = collect(policy, time.time() - 3600)
    now = time.time()
    decision = admission(policy, rows, parents, now)
    return dict(
        **decision, at_paris=paris(now), predicted_ready_paris=paris(decision["next_check_epoch"]),
        scope="declared local roots and recorded family only", compliance="UNKNOWN",
        review_scope="excluded from local pacing; measured separately by codex_usage_burn budget",
        account=policy["account"], roots=policy["roots"], policy_sha256=policy["policy_sha256"],
        provenance=policy["provenance"], authorization_note=policy["authorization_note"],
        hard_cap=policy["hard_cap"], working_limit=policy["working_limit"],
        batch_and_checkpoint_reserve=policy["batch_and_checkpoint_reserve"], partial_tail=partial, pid=os.getpid(),
    )


def write_state(path: Path, state: dict) -> None:
    """Publish a complete receipt atomically; the process handle establishes liveness."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=path.name + ".", delete=False) as handle:
            temp = Path(handle.name)
            json.dump(state, handle, indent=2)
            handle.write("\n")
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def state_path_allowed(path: Path, policy_path: Path, policy: dict) -> None:
    """Never overwrite the policy or any file inside a measured transcript tree."""
    resolved = path.resolve()
    if resolved == policy_path.resolve() or any(resolved.is_relative_to(Path(r)) for r in policy["roots"]):
        raise ValueError(f"state file {path}: must be outside the policy and rollout roots")


def watch(args: argparse.Namespace) -> int:
    """Wait in a real local process; no model calls, network access or goal mutations."""
    deadline, first = time.monotonic() + args.max_wait, True
    while True:
        policy = load_policy(args.policy)
        state_path_allowed(args.state_file, args.policy, policy)
        state = checkpoint(policy)
        ready = state["status"] == "estimated_ready"
        remaining = deadline - time.monotonic()
        if not ready and remaining <= 0:
            state["status"] = "timeout"
        write_state(args.state_file, state)
        if first or ready or remaining <= 0:
            print(json.dumps(state), flush=True)
        if args.once or ready or remaining <= 0:
            return 0 if ready else 1
        first = False
        time.sleep(min(args.interval, remaining, max(0.01, state["next_check_epoch"] - time.time())))


def main(argv: list[str] | None = None) -> int:
    """Exit 0 estimated-ready, 1 waiting/timeout, 2 missing or invalid evidence."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--state-file", required=True, type=Path)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=float, default=60)
    parser.add_argument("--max-wait", type=float, default=7200)
    args = parser.parse_args(argv)
    try:
        if not 0 < number(args.interval, "interval") <= 60 or number(args.max_wait, "max-wait") <= 0:
            raise ValueError("require 0 < interval <= 60 and max-wait > 0")
        return watch(args)
    except (ValueError, OSError, BurnError, OverflowError) as exc:
        print(json.dumps(dict(status="error", compliance="UNKNOWN", error=str(exc))), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
