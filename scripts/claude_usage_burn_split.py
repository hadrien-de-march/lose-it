"""The Fable / non-Fable split of the overall weekly limit, printed on every gauge (hstack#4508).

OPERATOR 2026-11-17 ~20:35-20:40 Paris, verbatim: "your logic is flawed, if both are equal you need tio launch the
same overall effort in Fable and Opus in terms of weekly overall limit", "remember overall = Fable/2+NonFableModels".

overall %/h of the weekly limit = Fable-pool %/h / 2 + non-Fable (Opus, Sonnet, Haiku) %/h, and the two halves should
be about equal. Fable's share of the overall above the balanced band sends new launches to the strongest non-Fable
model (Opus, high); below it, Fable takes the hard rows. Both inputs are figures the gauge already computed, never a
second scan: the Fable meter's %/h of its own pool, and the general tokens minus the Fable tokens at the general fit.

Every gauge also leaves its split in a small state file, ``$HSTACK_AGENT_AUDIT_DIR/pool-split.json`` (default
``~/.hstack/agent-audit``): the session's own under ``sessions.<id>``, the average per active session under
``average``. The Agent gate (``scripts/agent_effort_gate.py``) reads it on every launch instead of scanning transcripts.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from claude_usage_burn_model import JsonObject
from claude_usage_burn_report import _n

#: The operator's routing line, Fable's share of the overall in %: above it the next launch goes to Opus (high),
#: below it Fable takes the hard rows. The advice on every split line follows this line, inside the band too.
ROUTING_THRESHOLD = 50.0
#: Fable's share, in %, inside which the verdict reads ``balanced``: +-5 points around ``ROUTING_THRESHOLD`` keep one
#: hour's noise (a single long call) from raising the Agent gate's warning; the band never changes the routing advice.
BALANCED_BAND: tuple[float, float] = (45.0, 55.0)
# The two verdicts the Agent gate warns on; scripts/agent_effort_gate.py keeps an identical copy (it runs under
# `python3 -I` and cannot import this module), pinned equal by tests/test_pool_split_constants_parity.py.
FABLE_HEAVY = "Fable-heavy"
NON_FABLE_HEAVY = "non-Fable-heavy"
BALANCED = "balanced"
NO_ACTIVITY = "no activity"
UNCALIBRATED = "UNCALIBRATED"
#: The state file the Agent gate reads. scripts/agent_effort_gate.py keeps identical copies of these two names and
#: of the default directory (``audit_dir()`` there, ``split_state_file()`` here), pinned equal by
#: tests/test_pool_split_constants_parity.py.
AUDIT_DIR_ENV = "HSTACK_AGENT_AUDIT_DIR"
SPLIT_STATE_NAME = "pool-split.json"
#: How long a gauge waits for another gauge's read-merge-replace before it skips its own write (hstack#4525):
#: a gauge never blocks for long on a cache, and the next gauge records the split again.
LOCK_TIMEOUT_SECONDS = 2.0
LOCK_POLL_SECONDS = 0.02
#: A session entry older than this is dropped on the next write, so the file stays small across many sessions.
SESSION_ENTRY_KEEP = timedelta(days=1)
#: What each graded verdict asks of the next launch (the operator's rule, hstack#4508).
ADVICE: dict[str, str] = {
    FABLE_HEAVY: "new launches go to the strongest non-Fable model (Opus, high)",
    NON_FABLE_HEAVY: "Fable takes the hard rows",
    BALANCED: "keep both pools level",
}


def routing_advice(verdict: str, share: float | None) -> str | None:
    """What the next launch should be: the verdict's advice, and inside the band the side of the 50 % line."""
    if verdict not in ADVICE or share is None:
        return None
    if verdict != BALANCED or share == ROUTING_THRESHOLD:
        return ADVICE[verdict]
    side = "above" if share > ROUTING_THRESHOLD else "below"
    rule = ADVICE[FABLE_HEAVY] if share > ROUTING_THRESHOLD else ADVICE[NON_FABLE_HEAVY]
    return f"{side} the {ROUTING_THRESHOLD:g} % routing line: {rule}"


def share_verdict(share: float) -> str:
    """``balanced`` inside ``BALANCED_BAND``, else which pool carries more than its half of the overall."""
    low, high = BALANCED_BAND
    if share > high:
        return FABLE_HEAVY
    return NON_FABLE_HEAVY if share < low else BALANCED


@dataclass(frozen=True)
class Split:
    """Both halves of the overall burn over one gauge window, for one scope (a session, or the per-session average)."""

    scope: str
    hours: float
    fable_tokens: float  # Fable effective tokens per hour (per session for an average)
    non_fable_tokens: float  # the other models' effective tokens per hour
    fable_half: float | None  # Fable-pool %/h / 2, in overall %/h; None without a fit
    non_fable: float | None  # non-Fable %/h of the overall weekly limit; None without a general fit

    @property
    def overall(self) -> float | None:
        if self.fable_half is None or self.non_fable is None:
            return None
        return self.fable_half + self.non_fable

    @property
    def share(self) -> float | None:
        """Fable's share of the overall in %; None without a fit or when nothing burned (never a division by 0)."""
        overall = self.overall
        if overall is None or self.fable_half is None or overall <= 0:
            return None
        return 100.0 * self.fable_half / overall

    @property
    def verdict(self) -> str:
        if self.fable_tokens <= 0 and self.non_fable_tokens <= 0:
            return NO_ACTIVITY
        share = self.share
        return UNCALIBRATED if share is None else share_verdict(share)

    def as_json(self) -> JsonObject:
        return {"scope": self.scope, "hours": self.hours, "calibrated": self.overall is not None,
                "fable_effective_tokens_per_hour": self.fable_tokens,
                "non_fable_effective_tokens_per_hour": self.non_fable_tokens,
                "fable_half_percent_per_hour": self.fable_half, "non_fable_percent_per_hour": self.non_fable,
                "overall_percent_per_hour": self.overall, "fable_share_percent": self.share,
                "balanced_band_percent": list(BALANCED_BAND), "routing_threshold_percent": ROUTING_THRESHOLD,
                "verdict": self.verdict, "advice": routing_advice(self.verdict, self.share)}

    def line(self) -> str:
        head, window = f"pool split ({self.scope})", f"over the last {self.hours:g} h"
        verdict = self.verdict
        if verdict == NO_ACTIVITY:
            return f"{head}: no Fable and no non-Fable activity {window}; no share to grade"
        if verdict == UNCALIBRATED:
            return (f"{head}: UNCALIBRATED, no weekly-limit fit: Fable {_n(self.fable_tokens)} and non-Fable "
                    f"{_n(self.non_fable_tokens)} effective tokens/h {window}; the share cannot be evaluated")
        low, high = BALANCED_BAND
        return (f"{head}: Fable/2 {self.fable_half:.2f} %/h + non-Fable {self.non_fable:.2f} %/h = overall "
                f"{self.overall:.2f} %/h of the weekly limit {window}; Fable share {self.share:.0f} % (balanced "
                f"{low:g}-{high:g} %): {verdict} -> {routing_advice(verdict, self.share)}")


def split_of(scope: str, hours: float, general_tokens: float, general_rate: float | None, fable_tokens: float,
             fable_percent: float | None) -> Split:
    """The split from the gauge's own figures: per-hour effective tokens, the general fit, the Fable meter's %/h.

    Non-Fable is the general total minus the Fable tokens, priced at the general fit; the Fable half is the Fable
    meter's %/h of its own pool divided by 2, as the operator's formula states it.
    """
    non_fable_tokens = max(general_tokens - fable_tokens, 0.0)
    non_fable = None if general_rate is None else non_fable_tokens / general_rate
    fable_half = None if fable_percent is None else fable_percent / 2.0
    return Split(scope, hours, fable_tokens, non_fable_tokens, fable_half, non_fable)


def split_state_file() -> Path:
    """``$HSTACK_AGENT_AUDIT_DIR/pool-split.json``, by default under ``~/.hstack/agent-audit`` (never a repo)."""
    directory = os.environ.get(AUDIT_DIR_ENV) or str(Path.home() / ".hstack" / "agent-audit")
    return Path(directory) / SPLIT_STATE_NAME


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _recent(entry: object, at: datetime) -> bool:
    """A session entry worth keeping: a dict whose ``window_end`` is within ``SESSION_ENTRY_KEEP`` of ``at``."""
    if not isinstance(entry, dict) or not isinstance(entry.get("window_end"), str):
        return False
    try:
        end = datetime.fromisoformat(str(entry["window_end"]))
    except ValueError:
        return False
    return end.tzinfo is not None and at - end <= SESSION_ENTRY_KEEP


def merged_state(previous: object, split: Split, session: str | None, at: datetime) -> JsonObject:
    """``previous`` state with this split in place: under ``sessions.<id>``, or ``average`` when ``session`` is None.

    Anything unreadable in ``previous`` is dropped rather than kept: the file is a cache of the last gauges.
    """
    old = previous if isinstance(previous, dict) else {}
    sessions_old = old.get("sessions")
    sessions = {str(key): value for key, value in (sessions_old.items() if isinstance(sessions_old, dict) else [])
                if _recent(value, at)}
    entry: JsonObject = {**split.as_json(), "window_end": _stamp(at)}
    average = old.get("average") if isinstance(old.get("average"), dict) else None
    if session is None:
        average = entry
    else:
        sessions[session] = entry
    return {"average": average, "sessions": sessions}


def lock_file(target: Path) -> Path:
    """The sibling every gauge flocks around its read-merge-replace of ``target`` (``pool-split.json.lock``)."""
    return target.with_name(f"{target.name}.lock")


@contextmanager
def state_lock(target: Path, timeout: float | None = None) -> Iterator[bool]:
    """Hold an exclusive ``flock`` on ``lock_file(target)``; yield False if another gauge holds it past ``timeout``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + (LOCK_TIMEOUT_SECONDS if timeout is None else timeout)
    with lock_file(target).open("a", encoding="utf-8") as handle:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(LOCK_POLL_SECONDS)
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_previous(target: Path) -> object:
    """The recorded state, ``{}`` when there is none; an unreadable one is replaced, with one stderr note (#4517)."""
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        print(f"pool split: {target} is unreadable ({type(error).__name__}: {error}); this gauge's split replaces "
              "it, so the entries it held are lost", file=sys.stderr)
        return {}


def record_split(split: Split, session: str | None, at: datetime, path: Path | None = None) -> None:
    """Leave ``split`` for the Agent gate under the state lock; a failure is one stderr note, never a failed gauge."""
    target = path or split_state_file()
    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        with state_lock(target) as held:
            if not held:
                print(f"pool split: {lock_file(target)} stayed locked by another gauge for {LOCK_TIMEOUT_SECONDS:g} s; "
                      "this split is not recorded (the next gauge records it)", file=sys.stderr)
                return
            state = merged_state(read_previous(target), split, session, at)
            temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
            os.replace(temporary, target)  # atomic: the gate never reads a half-written file
    except OSError as error:
        print(f"pool split: could not record the split for the Agent gate in {target}: {error}", file=sys.stderr)
