#!/usr/bin/env python3
"""The adaptive burn window of ``agent_effort_gate_fable.py`` (hstack#4692).

OPERATOR RULING 2026-11-22 ~18:40 Paris: the Fable cap's window adapts to the cap, since under a low cap a fixed window
never lets one run through (a 3 % run under a 0.3 % cap is one launch every 10 hours), and the overall limit follows
the same logic. A fixed 3-h window holds 0.9 % of the Fable pool at a 0.3 %/h
cap, less than one run, so the burn is averaged over max(``FLOOR_HOURS``, expected run / cap) instead: the window in
which one expected run fits the cap. 3 % at 0.3 %/h is 10 h, so one run in the last 10 h reads exactly at the cap.

The expected run is the median Fable-pool % of the session's OWN Fable subagent runs over ``RUN_LOOKBACK_S``, each
transcript read in full and each call counted once, as the gauge counts it. Below ``RUN_MIN_SAMPLES`` runs the measured
``FABLE_RUN_FALLBACK_POOL_PCT`` stands in. No cache file is kept: every launch re-reads the transcripts, inside the
hook's deadline.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from agent_effort_gate_records import Call, Counts, Identity, counted, merge_counts, within
from agent_effort_gate_snapshot import Reader, Snapshot, candidates

#: The FLOOR of the window: the budget is a long-term average, never one hot hour (operator 2026-11-13).
FLOOR_HOURS = 3.0
RUN_LOOKBACK_S = 7 * 86400.0
RUN_MIN_SAMPLES = 3
#: MEASURED 2026-11-20: one Fable-medium builder run used 3.38 % of the Fable pool (1.69 % of the weekly limit).
FABLE_RUN_FALLBACK_POOL_PCT = 3.38
FABLE = "fable"
#: The smallest Fable cap the gate measures, in % of the Fable pool per hour. 0 refuses every Fable call, with no burn
#: read; a cap between them refuses as unmeasurable, named, never read through an overflowing window. It keeps every
#: window finite and exactly max(3 h, run / cap): at most about 141 days at the 3.38 % fallback (OPERATOR 2026-11-22:
#: the rule is exact and has no ceiling).
MIN_CAP_PCT_PER_HOUR = 0.001


def adaptive_window_s(expected_pct: float, cap_per_hour: float, pool: str = "Fable") -> float:
    """The averaging window, in seconds, that fits one ``expected_pct`` run under ``cap_per_hour``: exactly
    ``max(FLOOR_HOURS, expected_pct / cap_per_hour)`` hours, with no ceiling. ``ValueError`` for a run that is not a
    finite number >= 0 (0 gives the 3-hour floor), for a cap that is not a finite number >=
    ``MIN_CAP_PCT_PER_HOUR`` and for a run so large that the window overflows: the window is always finite. ``pool``
    names the limit in the errors: ``"Fable"`` (the Fable pool) or ``"overall"`` (the weekly limit, hstack#4694)."""
    unit = "the Fable pool" if pool == "Fable" else "the weekly limit"
    if not (math.isfinite(expected_pct) and expected_pct >= 0):
        raise ValueError(f"the expected {pool} run of {expected_pct!r} % of {unit} is not a finite number >= 0")
    if not (math.isfinite(cap_per_hour) and cap_per_hour >= MIN_CAP_PCT_PER_HOUR):
        raise ValueError(f"the {pool} cap of {cap_per_hour!r} %/h is not a finite number >= {MIN_CAP_PCT_PER_HOUR:g} "
                         f"%/h, the smallest cap the gate measures (a cap of 0 refuses every call it gates)")
    window = max(FLOOR_HOURS * 3600.0, expected_pct / cap_per_hour * 3600.0)
    if not math.isfinite(window):
        raise ValueError(f"the window for a run of {expected_pct!r} % at a cap of {cap_per_hour!r} %/h overflows")
    return window


def fable_share_target(general_cap: float, fable_cap: float) -> float:
    """Fable's target share of the overall, in %: (F / 2) / G (overall = Fable / 2 + non-Fable); 50 % only if F = G."""
    if general_cap <= 0 or fable_cap < 0:
        raise ValueError(f"caps must be general > 0 and Fable >= 0, got G={general_cap!r} F={fable_cap!r}")
    return 100.0 * (fable_cap / 2.0) / general_cap


def over_cap_message(head: str, hours: float, why: str, rate: float, fit: str, cap: float, source: str,
                     general: float | None, handoff: str) -> str:
    """The refusal text of a Fable burn at or over its cap, with Fable's target share when the goal states a G cap."""
    target = (f" With the goal's general cap of {general:g} %/h, Fable's target share of the overall is (F / 2) "
              f"/ G = {fable_share_target(general, cap):.0f} %.") if general and general > 0 else ""
    return (f"{head}: this session's Fable burn over the last {hours:.3g} h ({why}) is {rate!r} "
            f"%/h of the FABLE pool ({fit}), at or over its cap of {cap!r} %/h (from {source}); rate - cap = "
            f"{rate - cap:+.6e} %/h. The Fable pool is "
            f"model-specific: a lower effort does not stop it, only the model does.{target} {handoff} "
            "(Operator rulings 2026-11-18, hstack#4581: each session stays within its goal's Fable budget; "
            "2026-11-22: the Fable cap's window adapts to the cap.)")


def weighted(calls: Iterable[Counts]) -> float:
    """Effective tokens of ``calls``, weighted like the gauge. The integer counters are totalled BEFORE the weights
    apply, once, as the gauge's tally does: weighting each call first rounds differently, and at the cap the last bit
    decides (review of 7fe32cd80)."""
    from claude_usage_burn_model import Weights  # the hook may run where the gauge's modules are absent: named there

    w, listed = Weights(), list(calls)
    i, c, r, o = (sum(call[k] for call in listed) for k in range(4))
    return w.input * i + w.cache_write * c + w.cache_read * r + w.output * o


class Diagnostics(list[str]):
    """The ONE accumulator of a gate decision: every function that learns something appends it AT THE MOMENT it learns
    it (a skipped line, the cap's source), and EVERY exit of the decision renders the whole list (``decision_warning``),
    so a later failure never loses an earlier diagnostic. The unnamed calls share one summary entry."""

    def __init__(self) -> None:
        super().__init__()
        self.unnamed: list[str] = []
        self.routine: list[str] = []
        self.source_note = ("", False)  # (where the cap came from, shown on an allow too): see ``cap_source``
        self._slot = -1
        self.expected_run = math.nan  # the run the window was sized to (``settled_run``): the run-fit check reads it

    def skip_unnamed(self, location: str) -> None:
        """Record one call naming no model, in O(1): its ONE summary entry keeps its place in the list and is written
        when the decision renders (``shown`` / ``unnamed_suffix``), never re-joined per call (review of f55437beb)."""
        self.unnamed.append(location)
        if self._slot < 0:
            self._slot = len(self)
            self.append("")

    def _render_unnamed(self) -> None:
        if self._slot >= 0:
            self[self._slot] = (f"{len(self.unnamed)} call(s) naming no model are not counted as runs, at "
                                f"{', '.join(self.unnamed)}")  # EVERY one, never the first

    def cap_source(self, cap: float, source: str) -> None:
        """Note where the cap came from: an unreadable one always; the DEFAULT only on a refusal (``shown``), because
        a plain allow under the default cap is routine and says nothing."""
        if "is unreadable" in source or source.startswith("the default"):
            self.source_note = (f"the Fable cap of {cap:g} %/h comes from {source}", "is unreadable" in source)

    def shown(self, allowed: bool, source_stated: bool = False) -> list[str]:
        """What the exit renders: everything learned, less the routine notes on an allow, and less the cap's source
        when the refusal itself states it (``source_stated``), so a cap parse error is shown ONCE (#5188)."""
        self._render_unnamed()
        note, always = self.source_note
        first = [note] if note and not source_stated and (always or not allowed) else []
        return [*first, *self] if allowed else [*first, *self, *self.routine]

    def priced(self, what: str, fit: OnceFit) -> None:
        """Name a fit ``what`` was priced at when it is NOT a current-week fit (review of 27d3b2c8a)."""
        if text := fit.fallback():
            self.append(f"{what} was priced at {text}")

    def unnamed_suffix(self) -> str:
        self._render_unnamed()
        return f"; {self[self._slot]}" if self._slot >= 0 else ""


def fable_run_tokens(path: Path, deadline: float = math.inf, reader: Reader | None = None,
                     notes: Diagnostics | None = None, since: float = -math.inf,
                     until: float = math.inf) -> float | None:
    """One subagent transcript's NAMED Fable run, in effective tokens, each call once, from the ``reader``'s ONE pass
    (a complete line that does not decode is a ``ValueError`` naming file and line: never a run counted short, review of
    9f22ebd4d). The run is placed in time by the stamps INSIDE it, never by the file's mtime: its named Fable calls
    stamped before ``until`` (the decision's instant) ARE the run, a sample only when the newest is at or after
    ``since``; a named Fable call with no readable stamp cannot be placed, a ``ValueError`` naming file and line. A call
    naming NO model is no sample (review of b6bca4e85): it is noted in ``notes`` as ``file:line``. ``None`` when no
    named Fable call qualifies; a Fable call with ZERO usage is a run of size 0, never dropped (review of e61ac212c)."""
    run = _Run()
    try:
        for call in (reader or Reader(deadline)).read(path):
            run.add(call, path, notes, until)
    except (OSError, ValueError) as error:  # a later read failure, a timeout included: a qualifying run keeps them
        if run.errors and run.latest >= since:
            raise _with_counters(error, run.errors) from error
        raise
    if run.latest == -math.inf or run.latest < since:
        return None
    if run.errors:
        raise ValueError("; ".join(run.errors))
    return weighted(run.merged.values())


def _with_counters(error: OSError | ValueError, errors: Iterable[str]) -> OSError | ValueError:
    """``error`` of the same type (a ``TimeoutError`` stays one, with its errno and filename) carrying the counter
    errors of a qualifying run first, then its own message (hstack#4717)."""
    counters = "; ".join(errors)
    if isinstance(error, OSError) and error.errno is not None:
        return type(error)(error.errno, f"{counters}; {error.strerror or error}", error.filename)
    return type(error)(f"{counters}; {error}")


class _Run:
    """What ``fable_run_tokens`` accumulates from one transcript: the merged counts, the newest stamp before ``until``
    and the usage errors of its calls, in scope only if the run qualifies. The newest stamp only grows, so a run that
    qualifies at one line still qualifies at the end: a later read failure keeps both diagnostics (hstack#4717)."""

    def __init__(self) -> None:
        self.merged: dict[tuple[str, str], Counts] = {}
        self.latest = -math.inf
        self.errors: dict[str, None] = {}  # EVERY one, in line order (review of 948cb3603)

    def add(self, call: Call, path: Path, notes: Diagnostics | None, until: float) -> None:
        """Count one call: an unnamed one is noted, an untimed one refuses, one stamped before ``until`` joins."""
        if call.model == "":
            if notes is not None:
                notes.skip_unnamed(f"{path}:{call.number}")
            return
        if call.moment is None:
            raise ValueError(f"line {call.number} of {path} is a Fable call with no readable time: its run cannot be "
                             "placed in the 7-day history")
        if call.moment < until:
            self.latest = max(self.latest, call.moment)
            try:
                merge_counts(self.merged, call.key, counted(call))
            except ValueError as error:  # in scope only if the run qualifies: decided by the caller
                self.errors[str(error)] = None


def median_run(sizes: list[float], fallback: float, what: str) -> tuple[float, str]:
    """The median of ``sizes`` (an even count takes the mean of its two middle values, hstack#4774: 1, 1, 3, 3 is 2,
    never the upper 3) and its basis; ``fallback`` below RUN_MIN_SAMPLES."""
    if len(sizes) < RUN_MIN_SAMPLES:
        return fallback, (f"the measured fallback {fallback:g} % (only {len(sizes)} {what} run(s) of this session "
                          f"in 7 days)")
    ordered, half = sorted(sizes), len(sizes) // 2
    median = ordered[half] if len(ordered) % 2 else (ordered[half - 1] + ordered[half]) / 2
    return median, f"the median of this session's {len(ordered)} {what} runs over 7 days"


def run_sizes(runs: Iterable[Path], deadline: float, reader: Reader, notes: Diagnostics,
              since: float = -math.inf, until: float = math.inf) -> list[float]:
    """The size of each run in ``runs`` that qualifies (``fable_run_tokens``), each file read once via ``reader``."""
    sizes: list[float] = []
    for path in runs:
        size = fable_run_tokens(path, deadline, reader, notes, since, until)
        if size is not None:
            sizes.append(size)
    return sizes


def expected_from_sizes(tokens: list[float], note: str,
                        per_point: Callable[[], Fit | tuple[float, str]]) -> tuple[float, str]:
    """The expected run in % of the Fable pool and its basis from the run sizes (``per_point`` is read only when there
    are enough runs to measure: the fallback needs no fit)."""
    median, basis = median_run(tokens, FABLE_RUN_FALLBACK_POOL_PCT, "Fable")  # tokens when >= 3 runs, else the fallback
    if len(tokens) < RUN_MIN_SAMPLES:
        return median, basis + note
    if median == 0:  # 0 at any fit, so none is read (review of f7e90e2c8)
        return 0.0, basis + note
    return median / as_fit(per_point()).rate, basis + note


def expected_fable_run(runs: Iterable[Path], deadline: float,
                       per_point: Callable[[], Fit | tuple[float, str]],
                       limits: Reader | None = None, notes: Diagnostics | None = None,
                       since: float = -math.inf, until: float = math.inf) -> tuple[float, str]:
    """The expected Fable run, in % of the Fable pool, and its basis, over the runs whose newest named Fable call
    before ``until`` is at or after ``since`` (``fable_run_tokens``). ``limits`` is the decision's reader (each file
    read once). The unnamed calls the history skipped are noted in ``notes`` as each is read, and in the basis."""
    diag = notes if notes is not None else Diagnostics()
    sizes = run_sizes(runs, deadline, limits or Reader(deadline), diag, since, until)
    return expected_from_sizes(sizes, diag.unnamed_suffix(), per_point)


def settled_run(snapshot: Snapshot, since: float, until: float, cap: float, deadline: float,
                per_point: Callable[[], Fit | tuple[float, str]], notes: Diagnostics) -> tuple[float, str, float]:
    """(expected run, basis, window hours) with the history and the burn window fixed AGAINST EACH OTHER: the first
    window is provisional, a longer one opens more transcripts, whose qualifying runs join the history and may change
    the median and so the window; repeated until the window needs no unread candidate. Each file is read once and the
    set of read files only grows, so it ends; the deadline is checked at every file (review of 594745d19). The files
    read are kept in ``snapshot.history``: the burn reads them too, and nothing else the decision read for another
    reason (a resume's model lookup, the launch search) joins them unless the same candidate rule selects it. Both
    are keyed by file identity (``Reader.key``), never by path."""
    done: set[Identity | Path] = set()
    sizes: list[float] = []
    fresh = candidates(snapshot, since)
    while True:
        for path in fresh:
            within(deadline, path)
            done.add(key := snapshot.reader.key(path))
            snapshot.history[key] = path
        sizes += run_sizes(fresh, deadline, snapshot.reader, notes, since, until)
        expected, basis = expected_from_sizes(sizes, notes.unnamed_suffix(), per_point)
        hours = adaptive_window_s(expected, cap) / 3600
        fresh = [p for p in candidates(snapshot, until - hours * 3600) if snapshot.reader.key(p) not in done]
        if not fresh:
            notes.expected_run = expected
            return expected, basis, hours


#: How ``general_fit`` names its fallback (review of 575b7a02f).
DEFAULT_GENERAL_FIT_SOURCE = "the default general fit"
CURRENT_WEEK = "current week segment"  # the label ``Calibration.source`` gives a current-week rate


class Fit(NamedTuple):
    """A pricing fit, carried as ONE value from its reading to every verdict that prices with it (review of
    27d3b2c8a): effective tokens per 1 % of its limit, where it comes from, why it is NOT a current-week fit ("" when
    it is: an older or expired week, a derivation, the gauge's default) and the week label of its readings."""
    rate: float
    source: str
    fallback: str = ""
    week: str = ""

    def text(self) -> str:
        """How every message names the fit: its source, and its fallback reason when it has one."""
        return f"{self.source} [NOT a current-week fit: {self.fallback}]" if self.fallback else self.source


def as_fit(value: Fit | tuple[float, str]) -> Fit:
    """A fit reader's value as a ``Fit``: a bare (rate, source) pair (a pinned test fit) is a current-week fit."""
    if isinstance(value, Fit):
        return value
    rate, source = value
    return Fit(rate, source)


def from_week(rate: float, source: str, label: str) -> Fit:
    """A fit read from calibration readings: ``label`` names their week; any but a current week's is a fallback."""
    return Fit(rate, source, "" if label.startswith(CURRENT_WEEK) else label, label)


def instant(now: float | None) -> datetime | None:
    """The decision's ``now`` as the aware instant a calibration judges expiry at (None: no expiry judged)."""
    return None if now is None else datetime.fromtimestamp(now, timezone.utc)


def general_fit(state: Path, now: float | None = None) -> Fit:
    """The gauge's GENERAL fit, effective tokens per 1 % of the weekly limit: the fit of ``state``'s readings judged at
    ``now`` (an older or expired week names itself), else the gauge's default. The Fable meter's fit is derived from
    it, and the overall gate prices every non-Fable call at it (hstack#4694): one expression for both."""
    from claude_usage_burn_calib import compute_calibration, load_readings
    from claude_usage_burn_model import FITTED_TOKENS_PER_PERCENT, Weights
    from claude_usage_burn_who import login_account

    calibration = compute_calibration(load_readings(state), Weights(), instant(now), login_account())
    if calibration.tokens_per_percent:
        return from_week(calibration.tokens_per_percent, f"the general fit of {state} ({calibration.source})",
                         calibration.source)
    return Fit(FITTED_TOKENS_PER_PERCENT, f"{DEFAULT_GENERAL_FIT_SOURCE} of the gauge",
               f"no usable reading in {state}")


def fable_fit_of(rate: float, source: str, general: Fit) -> Fit:
    """The Fable meter's fit as the gauge's ``meter_fit`` gave it: fitted from its own readings (its week named, a
    fallback when it is not the current one), or DERIVED from ``general``, which it then names."""
    if source.startswith("derived:"):
        return Fit(rate, f"{source}; the general fit: {general.text()}", "derived from the general fit", general.week)
    return Fit(rate, source, "" if f"({CURRENT_WEEK}" in source else source, source)


class OnceFit:
    """A lazy reader that calls ``read`` (a gauge fit) AT MOST ONCE and returns that value every time, so one gate
    decision sizes its window and grades its burn with the same fit (review of 2dc352cb0). A failed read is not kept:
    it raises again. ``fallback`` names a fit that was read and is not a current-week fit."""

    def __init__(self, read: Callable[[], Fit | tuple[float, str]]) -> None:
        self.read = read
        self.value: Fit | tuple[float, str] | None = None

    def __call__(self) -> Fit | tuple[float, str]:
        if self.value is None:
            self.value = self.read()
        return self.value

    def fallback(self) -> str:
        """The read fit's text when it is NOT a current-week fit, else "" (also when it was never read)."""
        fit = None if self.value is None else as_fit(self.value)
        return fit.text() if fit is not None and fit.fallback else ""


def once_fit(read: Callable[[], Fit | tuple[float, str]]) -> OnceFit:
    """``read`` behind a ``OnceFit``."""
    return OnceFit(read)


#: THE hook deadline: a hook that times out (30 s) does not block, so every read stops itself first and refuses.
DEADLINE_S = 20.0


def decision_deadline(seconds: float | None = None) -> float:
    """The ONE place a gate decision's deadline is made (review of 27d3b2c8a): the entry point that starts a decision
    calls it once and hands the value to every check, so no sibling starts a second clock. ``seconds``: the shorter
    share of the runway guard, which runs after those checks and only warns when its time is up."""
    return time.monotonic() + (DEADLINE_S if seconds is None else seconds)
