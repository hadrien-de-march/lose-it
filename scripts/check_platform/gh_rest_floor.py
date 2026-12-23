"""``host`` row ``gh_rest_floor``: did the gh REST quota floor refuse calls in the last 24 h? (2026-12-08)

On 2026-12-08 ~09:05 Paris a production deploy preflight was refused by the floor (454 of 5000 left, floor 500)
because merge-waiter loops polling every 60 s across sessions had drained the bucket, and nobody could name the
drainers from one place. The ``gh`` safety wrapper already appends one line per call to its hourly ledger
(``gh_quota_ledger.py``, kept 48 h); this row reads the last 24 h of it, the same ledger ``host_gh_callers`` reads
for the last hour.

* NA when the ledger holds no call in 24 h (nothing to grade);
* UNMEASURED when the host has no ledger at all;
* PASS when the floor refused nothing. A refusal is a read refused before it was sent, or one the floor stopped while
  it ran (``stopped_mid_run``: a paginated read or a watch that reached the floor); the value names how many of those;
* WARN when it refused a call in the 24 h;
* FAIL when it refused a ``critical`` call (a merge-gate, CI-capacity or production deploy call), or refused more than
  ``REFUSAL_FAIL`` calls (``HSTACK_GH_FLOOR_FAIL_REFUSALS`` overrides it).

The value names, for each credential the floor refused calls on (``user`` when it refused none), the top
``TOP_CALLERS`` callers of the 24 h by REST calls on THAT credential that could cost quota, with their share, so a
refusal points at who drained the bucket it was refused on (2026-12-09: ranking every call named the CI scalers, whose
GitHub App installation token has its own bucket, as the top caller while all ~2,169 refusals were on the user
token). A call counts when it was SENT (a read refused before it was sent never
reached GitHub: the refusal count holds it, the ranking does not; one stopped mid-run is in both), not answered free (a wrapper replay or a 304,
``served_free``) and not outside REST (GraphQL, ``rate_limit``, a local ``gh auth token``: ``outside_rest``); a
paginated line counts ``weight`` calls, as in ``host_gh_callers``. The board's own calls are named like any other
caller here.
"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from check_platform.context import Context, guarded
from check_platform.gh_callers import USER, credential, ledger_dir, read_calls, spent, weight
from check_platform.rows import MeasureError, Row, Status

SECTION = "host"
ROW = "gh_rest_floor"
WINDOW_SECONDS = 24 * 3600
TOP_CALLERS = 5
#: More than this many refused calls in 24 h is a FAIL, not a WARN.
REFUSAL_FAIL = 10
CRITICAL = "critical"


def fail_refusals(env: Mapping[str, str]) -> int:
    """``HSTACK_GH_FLOOR_FAIL_REFUSALS`` as a positive integer, else ``REFUSAL_FAIL``; a bad value raises naming it."""
    raw = env.get("HSTACK_GH_FLOOR_FAIL_REFUSALS", "").strip()
    if not raw:
        return REFUSAL_FAIL
    if not (raw.isascii() and raw.isdigit()) or int(raw) < 1:
        raise MeasureError("read HSTACK_GH_FLOOR_FAIL_REFUSALS", f"expected a positive integer, got {raw!r}")
    return int(raw)


def _ranked(calls: list[dict[str, object]], cred: str) -> list[tuple[str, int]]:
    """The callers of ``cred``'s costly REST calls, most first, each with its weighted count."""
    counts: Counter[str] = Counter()
    for call in calls:
        if credential(call) == cred and spent(call):
            counts[str(call.get("caller", "?"))] += weight(call)
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def _spenders(calls: list[dict[str, object]], cred: str, refused: int) -> tuple[str, str]:
    """``(the part of the value naming cred's top REST spenders, the top one or "")``."""
    ranked = _ranked(calls, cred)
    total = sum(count for _, count in ranked)
    lead = f"REST spenders on credential {cred}" + (f", {refused} refused there" if refused else "")
    if not total:
        return f"{lead}: none", ""
    return lead + ": " + "; ".join(f"{caller} {count} ({count / total:.0%})"
                                   for caller, count in ranked[:TOP_CALLERS]), ranked[0][0]


def _grade(calls: list[dict[str, object]], limit: int) -> tuple[Status, str, tuple[str, str]]:
    """``(status, value, (the refused credential, its top REST spender or ""))``."""
    stopped = [call for call in calls if call.get("stopped_mid_run") is True]
    refused = [call for call in calls if call.get("refused") is True] + stopped
    critical = [call for call in refused if call.get("class") == CRITICAL]
    by_cred = Counter(credential(call) for call in refused)
    creds = sorted(by_cred, key=lambda name: (-by_cred[name], name)) or [USER]
    parts = [_spenders(calls, cred, by_cred[cred]) for cred in creds]
    head = f"{len(calls)} gh calls in 24 h, {len(refused)} refused by the floor ({len(critical)} critical"
    head += (f", {len(stopped)} stopped mid-run" if stopped else "") + "); "
    value = head + "; ".join(part for part, _ in parts)
    top = (creds[0], parts[0][1])
    if critical or len(refused) > limit:
        return Status.FAIL, value, top
    return (Status.WARN if refused else Status.PASS), value, top


def _row(ctx: Context, root: Path, limit: int, target: str) -> Row:
    evidence = (str(root),)
    paths = sorted(root.glob("ledger-*.jsonl")) if root.is_dir() else []
    if not paths:
        return Row(ROW, SECTION, Status.UNMEASURED, f"no gh call ledger at {root}", target, evidence,
                   action="run `hstack shell-install` so `gh` resolves to .safety-hooks/bin/gh, or point "
                          "HSTACK_GH_QUOTA_DIR at the ledger")
    calls = read_calls(paths, ctx.now.timestamp() - WINDOW_SECONDS)
    if not calls:
        return Row(ROW, SECTION, Status.NA, "no gh call in the last 24 h", target, evidence)
    status, value, (cred, spender) = _grade(calls, limit)
    if status is Status.PASS:
        return Row(ROW, SECTION, status, value, target, evidence)
    return Row(ROW, SECTION, status, value, target, evidence,
               action=f"top REST spender on credential {cred}: {spender or 'none'}: a refused critical call (deploy, "
                      "merge gate, CI capacity) or repeated "
                      "refusals mean the bucket "
                      "was drained: slow the top callers' polling to 60-120 s and give them HSTACK_GH_CALLER; "
                      "`python3 .safety-hooks/bin/gh_quota_ledger.py report --hours 24` lists their classes")


def collect(ctx: Context, env: Mapping[str, str] | None = None) -> list[Row]:
    env = os.environ if env is None else env
    target = (f"no call refused by the gh REST quota floor in 24 h, none of class critical, and at most "
              f"{REFUSAL_FAIL} refusals (HSTACK_GH_FLOOR_FAIL_REFUSALS overrides it)")
    return guarded(ROW, SECTION, target, lambda: _row(ctx, ledger_dir(env, ctx.home), fail_refusals(env), target))
