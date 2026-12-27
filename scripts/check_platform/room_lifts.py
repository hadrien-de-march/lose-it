"""``host`` rows ``room_lifts/<room>/<member>``: the heavy lifts of the last 7 days, and how often the real-risk
verdict was right (programme room-handler-tiers, PR 4).

Founders' decision, 2026-12-17: room members are handlers; a heavy lift runs when the budget allows it or on the room
owner's approval, and the gate fires only on a REAL budget risk. These rows check that it does. A member of the
claude-cli run-driver with ``heavy_gate=real_risk`` writes, beside its caps ledger under
``~/.hstack/agent-room-runners/`` (``hstack.agent_room.drivers.claude_lift_log``), ``claude-heavy-<hash>.json``: its
hub, room and name, when its gate was last seen, and each lift that ran with the verdict that admitted it (``run``
without asking, ``risk`` held then approved, ``unreadable``), its estimate, its measured cost and the verdict the
same reading gives with that cost (``after``). The approval ledger ``claude-lifts-<same hash>.json``
(``hstack.agent_room.drivers.claude_approval``) holds each job asked and the room owner's latest answer. This board
imports nothing from hstack, so it reads both files itself; change them together.

One row per member of a room of ``check_platform.room_listeners`` (matched on the ledger's hub and room), read-only,
from local files only (no hub, no GitHub):

- PASS when the verdict was right on at least :data:`RIGHT_SHARE` of the lifts that ran with a measured cost: a held
  lift whose measured cost would not have broken the limit is a FALSE HOLD, a lift run unasked whose measured cost
  broke it is a MISS; WARN below, naming both and the measured cost against the estimate;
- UNMEASURED when no lift ran with a measured cost in 7 days (none ran, or the cost could not be measured): never
  PASS on nothing;
- NA when the member's gate was not seen in 7 days and nothing was asked or run; UNKNOWN when a ledger cannot be read,
  and one UNKNOWN row ``room_lifts`` when the runner folder exists but cannot be listed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from check_platform.context import Context
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status, unknown_row

SECTION = "host"
PLACE = 170
NONE_ROW = "room_lifts"
ROW_PREFIX = "room_lifts/"
#: The driver's ledgers (``hstack.agent_room.runner_state.runner_dir``) and their names.
RUNNER_DIR = Path(".hstack") / "agent-room-runners"
HEAVY_PREFIX, LIFTS_PREFIX = "claude-heavy-", "claude-lifts-"
LOOKBACK = timedelta(days=7)
#: The plan (docs/plans/2026-12-17-room-handler-tiers.md) states no share; 80 % is the programme's own bar.
RIGHT_SHARE = 0.8
#: The approval ledger's decisions (``hstack.agent_room.drivers.claude_approval``).
APPROVE, DROP = "Approve", "Drop"
GRADED = ("run", "risk")
TARGET = (f"the real-risk verdict right on at least {RIGHT_SHARE:.0%} of the heavy lifts that ran in 7 d, judged on "
          "their measured cost against the estimate")
ACTION = ("re-measure the member's lift estimate: set `heavy_job_percent` (with `heavy_job_basis`) in its member "
          "config to the measured cost of its recent lifts")
#: An UNMEASURED row must name its next step too (``Row`` refuses one without an action).
UNMEASURED_ACTION = ("nothing to fix until a lift runs. Grading needs a measured cost and a readable verdict before "
                     "and after the lift: if the cost was measured, read why the verdict was unreadable (the runner "
                     "log names the gauge hold); if the cost is missing, check that `claude_usage_burn.py gauge "
                     "--json` prints `weights` and `general.effective_tokens_per_percent`")


@dataclass
class Tally:
    """One member's 7 days: jobs asked, approved and dropped; lifts run (unasked), graded, right, false holds,
    misses; and the measured cost and the estimate of the graded lifts, in % of the weekly limit."""

    asked: int = 0
    approved: int = 0
    dropped: int = 0
    ran: int = 0
    unasked: int = 0
    graded: int = 0
    right: int = 0
    false_holds: int = 0
    misses: int = 0
    measured: float = 0.0
    estimated: float = 0.0
    evidence: list[str] = field(default_factory=list)


def _json(path: Path) -> dict[str, object]:
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {path}", f"cannot read {path}: {type(exc).__name__}: {exc}") from exc
    if not isinstance(raw, dict):
        raise MeasureError(f"read {path}", f"{path} is not a JSON object")
    return raw


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _within(at: object, now: datetime, where: Path) -> bool:
    stamp = _number(at)
    if stamp is None:
        raise MeasureError(f"read {where}", f"{where}: an entry's time is not a number: {at!r}")
    return now.timestamp() - stamp <= LOOKBACK.total_seconds()


def count_runs(tally: Tally, runs: object, now: datetime, where: Path) -> None:
    """The lifts that ran in 7 days; only a lift with a measured cost and a verdict on both sides is graded."""
    if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs):
        raise MeasureError(f"read {where}", f"{where}: runs is not a list of objects")
    for run in runs:
        if not _within(run.get("at"), now, where):
            continue
        tally.ran += 1
        tally.unasked += run.get("verdict") == "run"
        measured, estimate = _number(run.get("measured")), _number(run.get("estimate"))
        if measured is None or estimate is None or run.get("verdict") not in GRADED or run.get("after") not in GRADED:
            continue
        tally.graded += 1
        tally.right += run["verdict"] == run["after"]
        tally.false_holds += run["verdict"] == "risk" and run["after"] == "run"
        tally.misses += run["verdict"] == "run" and run["after"] == "risk"
        tally.measured += measured
        tally.estimated += estimate


def count_asks(tally: Tally, path: Path, now: datetime) -> None:
    """The jobs asked in 7 days and the room owner's latest answer to each (the approval ledger, when it exists)."""
    if not path.exists():
        return
    for job, ask in _json(path).items():
        if not isinstance(ask, dict):
            raise MeasureError(f"read {path}", f"{path}: job {job} is not an object")
        if _within(ask.get("asked_at"), now, path):
            tally.asked += 1
            tally.approved += ask.get("decision") == APPROVE
            tally.dropped += ask.get("decision") == DROP
    tally.evidence.append(str(path))


def value_of(tally: Tally) -> str:
    counts = (f"7 d: {tally.asked} asked, {tally.approved} approved, {tally.dropped} dropped, {tally.ran} run "
              f"({tally.unasked} unasked)")
    if not tally.graded:
        return (f"{counts}; no lift has both a measured cost and a readable verdict before and after it: "
                "accuracy is unmeasured")
    return (f"{counts}; verdict right {tally.right}/{tally.graded} ({tally.right / tally.graded:.0%}): "
            f"{tally.false_holds} false hold, {tally.misses} miss; measured {tally.measured:.3f} % against an "
            f"estimate of {tally.estimated:.3f} % of the weekly limit")


def grade(row_id: str, tally: Tally, gate_seen: float, now: datetime) -> Row:
    """The row from one member's tally: PASS at the share, WARN below, UNMEASURED with no graded lift."""
    evidence, text = tuple(tally.evidence), value_of(tally)[:VALUE_CHARS]
    if not tally.graded:
        idle = not (tally.asked or tally.ran) and now.timestamp() - gate_seen > LOOKBACK.total_seconds()
        if idle:
            return Row(row_id, SECTION, Status.NA, "heavy_gate not seen in 7 d, no lift asked or run", "no target",
                       evidence)
        return Row(row_id, SECTION, Status.UNMEASURED, text, TARGET, evidence, action=UNMEASURED_ACTION)
    if tally.right / tally.graded >= RIGHT_SHARE:
        return Row(row_id, SECTION, Status.PASS, text, TARGET, evidence)
    return Row(row_id, SECTION, Status.WARN, text, TARGET, evidence, action=ACTION)


@dataclass(frozen=True)
class Ledger:
    """One member's heavy-lift ledger: who it is, where, and what it holds."""

    hub: str
    room: str
    member: str
    path: Path
    body: dict[str, object]


def read_ledger(path: Path) -> Ledger:
    body = _json(path)
    names = [body.get(key) for key in ("hub", "room", "member")]
    if not all(isinstance(name, str) and name for name in names):
        raise MeasureError(f"read {path}", f"{path}: hub, room and member must be non-empty texts")
    return Ledger(str(names[0]).rstrip("/"), str(names[1]), str(names[2]), path, body)


def member_row(ledger: Ledger, now: datetime) -> Row:
    row_id = f"{ROW_PREFIX}{ledger.room}/{ledger.member}"
    try:
        tally = Tally(evidence=[str(ledger.path)])
        count_runs(tally, ledger.body.get("runs"), now, ledger.path)
        lifts = ledger.path.with_name(ledger.path.name.replace(HEAVY_PREFIX, LIFTS_PREFIX, 1))
        count_asks(tally, lifts, now)
        return grade(row_id, tally, _number(ledger.body.get("gate_seen")) or 0.0, now)
    except MeasureError as exc:
        return unknown_row(row_id, SECTION, TARGET, exc)


def _ledger_paths(directory: Path) -> list[Path]:
    """The heavy-lift ledgers in ``directory``; none when it does not exist. A directory that exists but cannot be
    listed raises :class:`MeasureError`: a permission failure never reads as "no member runs the gate"."""
    try:
        names = [entry.name for entry in directory.iterdir()]
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise MeasureError(f"list {directory}", f"cannot list {directory}: {type(exc).__name__}: {exc}") from exc
    return [directory / name for name in sorted(names) if name.startswith(HEAVY_PREFIX) and name.endswith(".json")]


def _ledgers(directory: Path) -> tuple[list[Ledger], list[Row]]:
    """Every heavy-lift ledger on this host; one that cannot be read is an UNKNOWN row (its room is unknown)."""
    found, broken = [], []
    for path in _ledger_paths(directory):
        try:
            found.append(read_ledger(path))
        except MeasureError as exc:
            broken.append(unknown_row(f"{ROW_PREFIX}{path.stem}", SECTION, TARGET, exc))
    return found, broken


def collect(ctx: Context) -> list[Row]:
    rooms = sorted({(item.hub.rstrip("/"), item.room) for item in ctx.board.room_listeners})
    if not rooms:
        return [Row(NONE_ROW, SECTION, Status.NA, "no room declared (check_platform.room_listeners)", "no target")]
    directory = ctx.home / RUNNER_DIR
    try:
        ledgers, rows = _ledgers(directory)
    except MeasureError as exc:  # no room-level NA row: whether a member runs the gate is unknown
        return [unknown_row(NONE_ROW, SECTION, TARGET, exc)]
    for hub, room in rooms:
        mine = [ledger for ledger in ledgers if (ledger.hub, ledger.room) == (hub, room)]
        if not mine:
            rows.append(Row(f"{ROW_PREFIX}{room}", SECTION, Status.NA, f"no member of room {room} runs the claude-cli "
                            f"driver with heavy_gate=real_risk on this host (no {HEAVY_PREFIX}*.json for it under "
                            f"{directory})", "no target"))
        rows += [member_row(ledger, ctx.now) for ledger in sorted(mine, key=lambda item: item.member)]
    return rows
