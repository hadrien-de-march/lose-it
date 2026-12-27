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
token). A call counts when it was SENT (a read refused before it was sent never reached GitHub: the refusal count
holds it, the ranking does not; one stopped mid-run is in both), not answered free (a wrapper replay or a 304,
``served_free``) and not outside REST (GraphQL, ``rate_limit``, a local ``gh auth token``: ``outside_rest``); a
paginated line counts ``weight`` calls, as in ``host_gh_callers``.

Each login has an allowance of its own, so a refusal on a user token is laid to the spenders of THAT login where the
lines name it (``bucket``, the name of the login's quota reading in the ledger's folder): on 2026-12-25 three logins
were one ``user`` total, and its top caller spent a login that still had 4,840 of 5,000 calls left. Two tokens of one
account are two names and one allowance: those that refill with GitHub's answer count under the first of them. An App's
token, and so its name, is new every hour: App calls stay one group. A line without a name counts for its credential
only.

The value ends with the user login's running hour: the calls GitHub counted (one free ``rate_limit`` read), those this
ledger holds on that login (the readings that refill at the same second) since that hour began, and the signed
difference. A caller that reaches GitHub without the wrapper, on this host or another one with the same login, shows
only there: on 2026-12-24 one such script made 1,423 calls an hour and no row named it. The difference has other causes
too (a paginated read whose pages were not counted, and the value says how many there are), so the value names none. It
never changes the grade, and a failed read is said in its place. The board's own calls are named like any other caller
here.
"""

from __future__ import annotations

import os
import sys
import time
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from check_platform.context import TTL_LIVE_SECONDS, Context, guarded
from check_platform.gh_callers import USER, credential, ledger_dir, read_calls, spent, uncounted, user_spent, weight
from check_platform.gh_logins import SAME_REFILL_SECONDS, readings
from check_platform.rows import MeasureError, Row, Status

SECTION = "host"
PLACE = 40
ROW = "gh_rest_floor"
WINDOW_SECONDS = 24 * 3600
TOP_CALLERS = 5
#: More than this many refused calls in 24 h is a FAIL, not a WARN.
REFUSAL_FAIL = 10
CRITICAL = "critical"
#: GitHub counts a login's REST calls over a fixed hour that ends at ``reset``.
BUCKET_SECONDS = 3600
CORE = ".resources.core"


def fail_refusals(env: Mapping[str, str]) -> int:
    """``HSTACK_GH_FLOOR_FAIL_REFUSALS`` as a positive integer, else ``REFUSAL_FAIL``; a bad value raises naming it."""
    raw = env.get("HSTACK_GH_FLOOR_FAIL_REFUSALS", "").strip()
    if not raw:
        return REFUSAL_FAIL
    if not (raw.isascii() and raw.isdigit()) or int(raw) < 1:
        raise MeasureError("read HSTACK_GH_FLOOR_FAIL_REFUSALS", f"expected a positive integer, got {raw!r}")
    return int(raw)


def _allowance(call: Mapping[str, object]) -> str:
    """Whose allowance a call spent: its credential, with the login's name on a user token whose line has it."""
    cred, name = credential(call), call.get("bucket")
    return f"{cred} login {name}" if cred == USER and name else cred


def _ranked(calls: list[dict[str, object]], cred: str) -> list[tuple[str, int]]:
    """The callers of ``cred``'s costly REST calls, most first, each with its weighted count; ``cred`` is a credential
    (every login of it) or one login of it (``_allowance``)."""
    counts: Counter[str] = Counter()
    for call in calls:
        if cred in (credential(call), _allowance(call)) and spent(call):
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
    by_cred = Counter(_allowance(call) for call in refused)
    creds = sorted(by_cred, key=lambda name: (-by_cred[name], name)) or [USER]
    parts = [_spenders(calls, cred, by_cred[cred]) for cred in creds]
    head = f"{len(calls)} gh calls in 24 h, {len(refused)} refused by the floor ({len(critical)} critical"
    head += (f", {len(stopped)} stopped mid-run" if stopped else "") + "); "
    value = head + "; ".join(part for part, _ in parts)
    top = (creds[0], parts[0][1])
    if critical or len(refused) > limit:
        return Status.FAIL, value, top
    return (Status.WARN if refused else Status.PASS), value, top


def _unread(detail: str) -> str:
    print(f"check-platform: {ROW}: gh api rate_limit --jq {CORE}: {detail}", file=sys.stderr)
    return f"; GitHub's own count of the user login was not read: {detail}"


def _quota(ctx: Context) -> tuple[int, int, float] | str:
    """``(used, reset, read at)`` of the user login, or what the value says when they were not read (also on stderr).

    The time of the read is kept with the answer: the cache stamps an answer with the board's START, and a call made
    between that and the read is in GitHub's count."""
    def read() -> object:
        return [ctx.gh.json_uncached("rate_limit", jq=CORE), time.time()]

    try:
        answer = ctx.gh.remember(f"{ROW}:quota", TTL_LIVE_SECONDS, read)
    except MeasureError as exc:
        return _unread(exc.detail)
    core, read_at = answer if isinstance(answer, list) else (None, 0.0)
    used, reset = (core.get("used"), core.get("reset")) if isinstance(core, dict) else (None, None)
    if type(used) is not int or type(reset) is not int:
        return _unread(f"rate_limit gave no used and reset integers (answer {type(core).__name__}, used "
                       f"{type(used).__name__}, reset {type(reset).__name__})")
    return used, reset, read_at


def _login_names(root: Path, reset: int) -> tuple[frozenset[str], str]:
    """The names of the logins whose reading refills with GitHub's answer (two tokens of one account are two names),
    and what the value says when a reading of this hour could not be read."""
    found, unread = readings(root, ROW, since=reset - BUCKET_SECONDS)
    names = frozenset(name for name, reading in found.items()
                      if reading.refill is not None and abs(reading.refill - reset) <= SAME_REFILL_SECONDS)
    return names, f" (incomplete: unreadable {', '.join(unread)})" if unread else ""


def _one_allowance(calls: list[dict[str, object]], names: frozenset[str]) -> list[dict[str, object]]:
    """``calls`` with every token of ``names`` under the first of them: a refusal on one is the others' spending too."""
    if len(names) < 2:
        return calls
    return [{**call, "bucket": min(names)} if call.get("bucket") in names else call for call in calls]


def _on_login(hour: list[dict[str, object]], names: frozenset[str]) -> tuple[list[dict[str, object]], str]:
    """``(the calls to hold against GitHub's count, what the value says about the others)``."""
    unnamed = sum(weight(call) for call in hour if not call.get("bucket"))
    counted = f" ({unnamed} calls of this ledger name no login)" if unnamed else ""
    if not any(call.get("bucket") for call in hour):
        return hour, counted
    if not names:
        return hour, f" (every user login counted: no reading here refills with this one){counted}"
    note = f" ({unnamed} more on a user token name no login)" if unnamed else ""
    return [call for call in hour if call.get("bucket") in names], note


def _gap(ctx: Context, calls: list[dict[str, object]], quota: tuple[int, int, float] | str, names: frozenset[str],
         unread: str) -> str:
    """The user login's running hour: used according to GitHub, held by the ledger, and the difference. ``names`` and
    ``unread`` are :func:`_login_names`'s."""
    if isinstance(quota, str):
        return quota
    used, reset, end = quota
    start = reset - BUCKET_SECONDS
    hour, note = _on_login([call for call in calls if user_spent(call) and start <= float(str(call["t"])) <= end],
                           names)
    held, paged = sum(weight(call) for call in hour), sum(1 for call in hour if uncounted(call))
    estimate = f" (estimated: {paged} paginated reads weighed, not counted)" if paged else ""
    since = datetime.fromtimestamp(start, UTC).astimezone(ZoneInfo(ctx.board.timezone)).strftime("%H:%M")
    return (f"; user login since {since}: {used} calls according to GitHub, {held} in this ledger{estimate}, "
            f"difference {used - held:+d}{note}{unread}")


def _row(ctx: Context, root: Path, limit: int, target: str) -> Row:
    evidence = (str(root),)
    paths = sorted(root.glob("ledger-*.jsonl")) if root.is_dir() else []
    if not paths:
        return Row(ROW, SECTION, Status.UNMEASURED, f"no gh call ledger at {root}", target, evidence,
                   action="run `hstack shell-install` so `gh` resolves to .safety-hooks/bin/gh, or point "
                          "HSTACK_GH_QUOTA_DIR at the ledger")
    # GitHub's count first, the ledger after it: a call recorded in between is then on both sides, never a false gap.
    quota = _quota(ctx)
    calls = read_calls(sorted(root.glob("ledger-*.jsonl")), ctx.now.timestamp() - WINDOW_SECONDS)
    names, unread = (frozenset[str](), "") if isinstance(quota, str) else _login_names(root, quota[1])
    gap = _gap(ctx, calls, quota, names, unread)
    if not calls:
        return Row(ROW, SECTION, Status.NA, "no gh call in the last 24 h" + gap, target, evidence)
    status, value, (cred, spender) = _grade(_one_allowance(calls, names), limit)
    value += gap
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
