#!/usr/bin/env python3
"""The two budget checks of ``agent_effort_gate.py`` beyond the Fable rate (hstack#4694).

OPERATOR RULING 2026-11-22 ~18:40 Paris, verbatim: "the Fable cap window needs to be adapted to the cap,, indeed
otherwise if the cap is too low, you cannot use it at all. If a run is 3%, a cap of 0.3% should allow a launch every 10
hours. Same logic should apply to yhe overall limit". The Fable sibling refuses at or over the Fable RATE cap; this
module adds, for an Agent LAUNCH (a resume starts no new run):

1. **The Fable run-fit check.** Under the cap, a Fable launch is still refused when its expected run (the sibling's
   median Fable-pool % of this session's own Fable runs over 7 days, 3.38 % below 3 runs) does not fit what the
   window leaves: ``left = (cap - rate) x window``, compared at equality within ``FIT_TOLERANCE_PCT``.
2. **The overall gate.** A launch above medium effort is refused while this session's overall burn (Fable-pool %/h / 2
   + every other model's %/h, operator 2026-11-17) over max(3 h, run / cap) is at or over the general cap its /goal
   states, the run being the median overall % of its subagent runs over 7 days (``GENERAL_RUN_FALLBACK_PCT`` below 3
   runs). A /goal with no general cap: no gate. A burn that cannot be measured refuses, named.

Each refusal names its window and figures. A line ``Budget override: <reason>`` (non-empty) passes either check and is
logged; an empty reason refuses. Both checks read every file through the launch decision's ONE snapshot.
"""

from __future__ import annotations

import math
import os
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

import agent_effort_gate_fable as fable  # a module reference: the tests pin its Fable fit there
from agent_effort_gate_records import Call, Counts, counted, decision_warning, hook_input, merge_counts, present, within
from agent_effort_gate_snapshot import Reader, Snapshot, candidates
from agent_effort_gate_window import FLOOR_HOURS, RUN_LOOKBACK_S, RUN_MIN_SAMPLES, Fit, adaptive_window_s, as_fit
from agent_effort_gate_window import decision_deadline, general_fit, median_run, once_fit, weighted

PREFIX = "hstack/agent-effort-gate"
GATED_TOOL = "Agent"
OVERRIDE_KEY = "Budget override:"
#: MEASURED 2026-11-22 (one session, 11 subagent runs 21:15-02:00 Paris, the fitted formula): the median overall run was
#: 0.131 % of the weekly limit. It stands in while the session has fewer than RUN_MIN_SAMPLES runs in 7 days.
GENERAL_RUN_FALLBACK_PCT = 0.131
#: An idle window sized to one run leaves exactly that run: only IEEE-754 noise may separate the two, in % of the pool.
FIT_TOLERANCE_PCT = 1e-9
#: The cap test of the overall gate, as the Fable sibling's: a rate this close to the cap reads AT it.
AT_CAP_REL_TOL = 1e-12
FABLE, UNNAMED, OTHER = "fable", "unnamed", "other"
POOLS = (FABLE, OTHER, UNNAMED)
FIT_HANDOFF = ("Use opus (medium; hard rows high), or add a line `Budget override: <reason>` for a task that must "
               "run on Fable.")
#: The overall refusal on an unreadable general cap the Fable check of the same verdict already named, with its
#: parse error: that error is shown ONCE in the hook output (#5188), never dropped.
GENERAL_NAMED = "the general cap cannot be used: its /goal parse error is named in the Fable check warning"
HANDOFF = ("Relaunch at medium effort or lower (over budget the effort of new launches goes down first, then the "
           "model), or, for a task that truly needs more, add a line `Budget override: <reason>`.")


def general_tokens_per_point(now: float | None = None) -> Fit:
    """Effective tokens per 1 % of the weekly limit, a ``Fit``: the gauge's general fit judged at ``now``
    (``general_fit``). Under an interpreter older than the gauge it cannot be read, named (``GAUGE_MIN_PYTHON``)."""
    if sys.version_info[:2] < fable.GAUGE_MIN_PYTHON:
        raise ValueError(f"the general fit is the burn gauge's, which needs Python >= {fable.GAUGE_MIN_PYTHON[0]}."
                         f"{fable.GAUGE_MIN_PYTHON[1]}, and this hook runs {sys.executable} {sys.version.split()[0]}")
    from claude_usage_burn_model import DEFAULT_STATE_FILE

    return general_fit(Path(DEFAULT_STATE_FILE).expanduser(), now)


def kind_of(call: Call) -> str:
    """Which pool a call burned: Fable, another model, or unknown (it names no model)."""
    return UNNAMED if not call.model else FABLE if FABLE in call.model.lower() else OTHER


class Prices:
    """The two fits an overall figure needs, each read AT MOST ONCE per decision and only when tokens need it, and
    kept (``used``) as the ``Fit`` values every verdict renders (review of 27d3b2c8a)."""

    def __init__(self, fable_fit: Callable[[], Fit | tuple[float, str]],
                 general: Callable[[], Fit | tuple[float, str]]) -> None:
        self.fable, self.general = once_fit(fable_fit), once_fit(general)
        self.used: dict[str, Fit] = {}

    @classmethod
    def at(cls, now: float) -> Prices:
        """One decision's prices: the general calibration read ONCE, and the Fable fit derived from that same read when
        no independent Fable fit exists (#5155), so the two pools are never priced at two readings of one file."""
        general = once_fit(lambda: general_tokens_per_point(now))
        return cls(lambda: fable.fable_tokens_per_point(now, general), general)

    def percent(self, tokens: Mapping[str, float]) -> float:
        """% of the weekly limit: Fable at half its pool rate, other models at the general fit, and a call naming no
        model at the HIGHER of the two (its pool cannot be read, so it is never counted short)."""
        fable_pct = other_pct = 0.0
        if tokens.get(FABLE) or tokens.get(UNNAMED):
            self.used[FABLE] = as_fit(self.fable())
            fable_pct = 1.0 / (2.0 * self.used[FABLE].rate)
        if tokens.get(OTHER) or tokens.get(UNNAMED):
            self.used[OTHER] = as_fit(self.general())
            other_pct = 1.0 / self.used[OTHER].rate
        return (tokens.get(FABLE, 0.0) * fable_pct + tokens.get(OTHER, 0.0) * other_pct
                + tokens.get(UNNAMED, 0.0) * max(fable_pct, other_pct))

    def source(self) -> str:
        """Every fit used, by pool, each as it names itself (``Fit.text``)."""
        return "; ".join(f"{kind}: {fit.text()}" for kind, fit in sorted(self.used.items())) or "no token, no fit read"

    def fallbacks(self) -> tuple[str, ...]:
        """The fits used that are NOT a current week's (an older or expired week, a derivation, the default)."""
        return tuple(f"{kind}: {fit.text()}" for kind, fit in sorted(self.used.items()) if fit.fallback)


def every_call(reader: Reader, path: Path, deadline: float) -> Iterator[Call]:
    """EVERY call of ``path`` (Fable, model-less and other models: ``Pass.others``), from its ONE pass in the
    decision's ``reader``; a pass with any diagnostic is a ``ValueError`` naming them all (``Pass.problems``). The
    deadline is checked before EVERY call yielded, as ``Reader.read`` replays a cached pass (review of 575b7a02f)."""
    within(deadline, path)
    kept = reader.pass_of(path)
    if error := kept.strict():
        raise ValueError(error)
    for calls in (kept.calls, kept.others):
        for call in calls:
            within(deadline, path)
            yield call


def tokens_by_kind(merged: Mapping[tuple[str, str], tuple[str, Counts]]) -> dict[str, float]:
    """The weighted effective tokens of ``merged`` calls per pool (``weighted``, totalled before the weights)."""
    return {kind: weighted(counts for each, counts in merged.values() if each == kind) for kind in POOLS}


def add_call(merged: dict[tuple[str, str], tuple[str, Counts]], call: Call) -> None:
    """``call`` into ``merged``, max-merged by its gauge key (a call written twice counts once, as the gauge counts).
    A copy naming its model classifies a key an unnamed copy left open, in either order (review of 575b7a02f); two
    copies naming different pools are a ``ValueError`` naming the key."""
    current, counts = kind_of(call), counted(call)
    kind, earlier = merged.get(call.key, (current, counts))
    if kind == UNNAMED:
        kind = current
    elif current not in (UNNAMED, kind):
        raise ValueError(f"call {call.key!r} has copies in two pools, {kind} and {current} (line {call.number})")
    single = {call.key: earlier}
    merge_counts(single, call.key, counts)
    merged[call.key] = (kind, single[call.key])


def run_tokens(calls: Iterable[Call], path: Path, since: float, until: float) -> dict[str, float] | None:
    """One subagent run's tokens per pool: its calls stamped before ``until``, a run only when the newest is at or
    after ``since``, else None. An untimed call cannot be placed: a ``ValueError``; a usage error counts once the run
    qualifies (as ``fable_run_tokens``)."""
    merged: dict[tuple[str, str], tuple[str, Counts]] = {}
    latest, errors = -math.inf, []
    for call in calls:
        if call.moment is None:
            raise ValueError(f"line {call.number} of {path} is a call with no readable time: its run cannot be "
                             "placed in the 7-day history")
        if call.moment < until:
            latest = max(latest, call.moment)
            try:
                add_call(merged, call)
            except ValueError as error:
                errors.append(str(error))
    if latest < since:
        return None
    if errors:
        raise ValueError("; ".join(errors))
    return tokens_by_kind(merged)


def expected_overall_run(snapshot: Snapshot, now: float, deadline: float,
                         prices: Prices) -> tuple[float, str, list[Path]]:
    """The median overall % of this session's subagent runs over 7 days, its basis and the files read for it."""
    since, runs, read = now - RUN_LOOKBACK_S, [], []
    for path in candidates(snapshot, since):
        read.append(path)
        if (run := run_tokens(every_call(snapshot.reader, path, deadline), path, since, now)) is not None:
            runs.append(run)
    sizes = [prices.percent(run) for run in runs] if len(runs) >= RUN_MIN_SAMPLES else [0.0] * len(runs)
    expected, basis = median_run(sizes, GENERAL_RUN_FALLBACK_PCT, "subagent")
    return expected, basis, read


def burn_tokens(snapshot: Snapshot, paths: Iterable[Path], cut: float, until: float,
                deadline: float) -> dict[str, float]:
    """This session's tokens per pool in ``[cut, until)`` over the main transcript, ``paths`` and every candidate, each
    FILE once (keyed by identity, ``Reader.key``) and each call once across files (its gauge key)."""
    files: dict[object, Path] = {snapshot.reader.key(snapshot.main): snapshot.main}
    for path in [*paths, *candidates(snapshot, cut)]:
        files.setdefault(snapshot.reader.key(path), path)
    merged: dict[tuple[str, str], tuple[str, Counts]] = {}
    for path in files.values():
        for call in every_call(snapshot.reader, path, deadline):
            if call.moment is None:
                raise ValueError(f"line {call.number} of {path} is a call with no readable time")
            if cut <= call.moment < until:
                add_call(merged, call)
    return tokens_by_kind(merged)


class GeneralCapError(ValueError):
    """An unreadable general cap: its message points at the Fable check warning when that warning, always in the same
    hook output, already names the parse error (``GENERAL_NAMED``); ``diagnostic`` keeps the full parse error for the
    override audit, which must explain itself alone (#5188 round 3)."""

    def __init__(self, diagnostic: str, already_named: bool) -> None:
        super().__init__(GENERAL_NAMED if already_named else diagnostic)
        self.diagnostic = diagnostic


@dataclass(frozen=True)
class Overall:
    """The overall gate's measurement: the rate and the general cap in %/h of the weekly limit, the window and why."""
    rate: float
    cap: float
    hours: float
    why: str
    fits: str
    fallbacks: tuple[str, ...] = ()

    def at_cap(self) -> bool:
        return self.rate >= self.cap or math.isclose(self.rate, self.cap, rel_tol=AT_CAP_REL_TOL, abs_tol=0.0)

    def figures(self) -> dict[str, object]:
        return {"rate": self.rate, "cap": self.cap, "hours": self.hours}


def overall_burn(snapshot: Snapshot, now: float, deadline: float, notes: list[str], prices: Prices | None = None,
                 fable_named: bool = False) -> Overall | None:
    """The overall measurement of the session in ``snapshot``, priced at the decision's ONE ``prices`` (#5155); None
    when its /goal states no general cap. A bad line the main pass deferred refuses a burn it would read; with no burn
    to read (no cap, a cap of 0) it is named in ``notes`` (review of 575b7a02f). An unreadable Fable cap never refuses
    here: it is named in ``notes`` unless the Fable check of the same decision already named every cap parse error
    (``fable_named``); an unreadable general cap then refuses pointing at that warning (``GENERAL_NAMED``)."""
    goals, _, unread = fable.main_pass(snapshot.main, deadline, snapshot)
    caps, unreadable = fable._each_cap(snapshot.main, goals)
    if "general cap is unreadable" in unreadable:  # refused, its parse error named ONCE in the verdict (#5188)
        raise GeneralCapError(unreadable, fable_named)
    if unreadable and not fable_named:  # only the Fable cap is left unreadable: named, never dropped (#5155)
        notes.append(unreadable)
    if unread and caps.general in (None, 0):
        notes.append(unread)
    if caps.general is None:
        return None
    if caps.general == 0:
        return Overall(0.0, 0.0, 0.0, "a general cap of 0 %/h refuses every launch above medium", "no fit read")
    if unread:  # the bad line the main pass deferred: the burn reads every line of the main transcript
        raise ValueError(unread)
    prices = Prices.at(now) if prices is None else prices
    expected, basis, read = expected_overall_run(snapshot, now, deadline, prices)
    hours = adaptive_window_s(expected, caps.general, "overall") / 3600
    rate = prices.percent(burn_tokens(snapshot, read, now - hours * 3600, now, deadline)) / hours
    why = f"the window max({FLOOR_HOURS:g} h, run / cap) that fits one {expected:.3g} % run ({basis}) under the cap"
    return Overall(rate, caps.general, hours, why, prices.source(), prices.fallbacks())


def snapshot_of(transcript: object, deadline: float, now: float) -> tuple[Snapshot | None, str]:
    """The decision's ONE snapshot, or None and why when the session has no /goal to read a general cap from: the hook
    input carries no ``transcript_path`` at all, or its main transcript does not exist. The overall gate then does not
    apply; a Fable launch is refused on this ONE observation of the absent main (``LaunchBudget.verdict``, #5155). A
    ``transcript_path`` that is present but unusable is a ``ValueError`` (``hook_input``): unmeasurable, refused."""
    if transcript is None:
        return None, ""
    snapshot = fable._inventory(hook_input(transcript).transcript(), deadline, now)
    if present(snapshot.main):
        return snapshot, ""
    return None, f"the main transcript {snapshot.main} does not exist"


class LaunchBudget:
    """One Agent launch's budget checks, made by the gate: ``run_fit`` (handed to the Fable sibling, which calls it
    under the cap with its own figures) and ``overall``, which runs under the deadline set when the launch's checks
    begin (``fable.DEADLINE_S``), so the Fable check and it together stay inside the hook's timeout. ONE
    ``Budget override:`` reason serves both; each override is appended to ``log`` with ``append`` (the gate's
    ``append_override``) and noted in ``notes`` for the launch's message."""

    def __init__(self, fields: Mapping[str, object], session: object, reason: str | None, log: Path, now: float,
                 append: Callable[[Path, dict[str, object]], None]) -> None:
        self.fields, self.session, self.reason, self.log, self.now = fields, session, reason, log, now
        self.append = append
        self.deadline = decision_deadline()  # THE decision's one deadline: every check below receives it
        self.prices = Prices.at(now)  # THE decision's one calibration read, both checks priced by it (#5155)
        self.notes: list[str] = []

    def overridden(self, gate: str, stated: str, figures: Mapping[str, object], how: str) -> str | None:
        """The refusal ``stated``, or None when a non-empty ``Budget override:`` reason passes it, logged and noted."""
        if not self.reason:
            empty = "" if self.reason is None else f" The `{OVERRIDE_KEY}` line has an empty reason."
            return f"{PREFIX}: {stated}.{empty} {how}"
        entry: dict[str, object] = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "gate": gate,
                                    "session": self.session, "model": self.fields.get("model"),
                                    "effort": self.fields.get("effort"), "reason": self.reason, "refusal": stated}
        entry.update(figures)
        try:
            self.append(self.log, entry)
        except OSError as error:
            return f"{PREFIX}: {stated}, and its budget override could not be logged to {self.log}: {error}"
        self.notes.append(f"{PREFIX}: budget override ({stated}); reason: {self.reason}; logged to {self.log}.")
        return None

    def run_fit(self, expected: float, rate: float, cap: float, hours: float, why: str, fit: str) -> str | None:
        """The run-fit check (hstack#4694): None if one ``expected`` run fits ``(cap - rate) x hours``, else refused,
        printing both sides and the shortfall at six decimals and the fit the burn was priced at (27d3b2c8a)."""
        left = max(0.0, (cap - rate) * hours)
        if expected <= left or math.isclose(expected, left, rel_tol=0.0, abs_tol=FIT_TOLERANCE_PCT):
            return None
        stated = (f"Fable Agent launch refused: a Fable run is expected to use {expected:.6f} % of the Fable pool, but "
                  f"only {left:.6f} % is left of this session's Fable budget over the last {hours:.6f} h ({why}), a "
                  f"shortfall of {expected - left:.6f} %: (cap {cap:.6f} - burn {rate:.6f}) %/h x {hours:.6f} h, the "
                  f"burn priced at {fit}")
        figures: dict[str, object] = {"expected": expected, "left": left, "rate": rate, "cap": cap, "hours": hours}
        return self.overridden("fable_run_fit", stated, figures, FIT_HANDOFF)

    def verdict(self, transcript: object, fable_launch: bool, gated: bool) -> tuple[str | None, str]:
        """The launch's ``(refusal or None, notes)``: the Fable sibling's cap check, with ``run_fit``, for a Fable
        launch, then the overall gate when ``gated`` (above medium effort), both from ONE snapshot (``snapshot_of``), so
        no file is read twice in one decision and the two checks never see two versions of it. Each override's note
        comes first. An empty override reason refuses before anything is read (review of 575b7a02f)."""
        if self.reason == "":
            return (f"{PREFIX}: {GATED_TOOL} launch refused: The `{OVERRIDE_KEY}` line has an empty reason. Give the "
                    "reason on that line, or remove it."), ""
        shared, absent, failure = self.snapshot(transcript)
        if fable_launch and failure is not None:  # never rebuilt: the first error is the one named (575b7a02f)
            return (f"{PREFIX}: Fable {GATED_TOOL} launch refused: the session snapshot for {transcript!r} could not "
                    f"be made ({type(failure).__name__}: {failure}). {fable.HANDOFF}"), ""
        if fable_launch and absent:  # never observed twice: the Fable check needs the main it found absent (#5155)
            return (f"{PREFIX}: Fable {GATED_TOOL} launch refused: its Fable burn could not be measured: {absent}. "
                    f"{fable.HANDOFF}"), ""
        refusal, note = self.fable_check(transcript, shared) if fable_launch else (None, "")
        named = len(shared.reader.partial_notes) if shared is not None and fable_launch else 0  # the Fable check's
        if refusal is None and gated:
            refusal, more = self.overall(transcript, Shared(shared, absent, failure, named, fable_launch))
            note = " ".join(part for part in (note, more) if part)
        return refusal, " ".join(part for part in (*self.notes, note) if part)

    def snapshot(self, transcript: object) -> tuple[Snapshot | None, str, Exception | None]:
        """The decision's ONE snapshot (``snapshot_of``), why it is absent, or the error that stopped it."""
        try:
            shared, absent = snapshot_of(transcript, self.deadline, self.now)
        except Exception as error:  # noqa: BLE001 -- judged by each check: refused, named
            return None, "", error
        return shared, absent, None

    def fable_check(self, transcript: object, shared: Snapshot | None) -> tuple[str | None, str]:
        """The Fable sibling's verdict on this launch; a check that cannot run refuses, named (as ``fable_verdict``)."""
        try:
            return fable.refusal(GATED_TOOL, self.fields, transcript, self.now, os.environ, self.run_fit, shared,
                                 self.deadline, self.prices.fable)
        except Exception as error:  # noqa: BLE001 -- fails CLOSED, whatever stops the check
            return (f"{PREFIX}: {GATED_TOOL} refused: its Fable cap check {fable.__file__} could not be loaded or run "
                    f"({type(error).__name__}: {error}). Use opus (medium; hard rows high)."), ""

    def overall(self, transcript: object, shared: Shared) -> tuple[str | None, str]:
        """``(refusal or None, warning)`` of the overall gate for this launch above medium effort; fails CLOSED."""
        head, notes = f"Agent launch at effort {str(self.fields.get('effort', '')).strip()!r} refused", []
        try:
            if shared.failure is not None:
                raise shared.failure
            snapshot = shared.snapshot
            measured = None if snapshot is None else overall_burn(snapshot, self.now, self.deadline, notes,
                                                                  self.prices, shared.fable_named)
        except Exception as error:  # noqa: BLE001 -- fails CLOSED: whatever stops the measurement refuses, named
            failure = f"{type(error).__name__}: {error}"
            stated = (f"{head}: this session's overall burn, its past runs or its general cap could not be measured "
                      f"from {transcript!r} ({failure})")
            audit = f"ValueError: {error.diagnostic}" if isinstance(error, GeneralCapError) else failure  # in full
            return self.overridden("overall", stated, {"error": audit}, HANDOFF), shared.warning(notes)
        if measured is None or not measured.at_cap():
            notes += [f"the burn was priced at {fit}" for fit in (measured.fallbacks if measured else ())]
            return None, shared.warning(notes)
        return self.overridden("overall", over_message(head, measured), measured.figures(), HANDOFF), \
            shared.warning(notes)


@dataclass(frozen=True)
class Shared:
    """The decision's ONE snapshot as the overall gate receives it: the snapshot (None: no /goal to read), why it is
    absent, the error that stopped it, and how many of its final lines skipped as still being written (#4851) the Fable
    check, run first on the same snapshot, already named: this gate names the others, each line named once."""
    snapshot: Snapshot | None
    absent: str
    failure: Exception | None
    named: int
    fable_named: bool = False  # the Fable check ran on this snapshot and named every cap parse error itself

    def warning(self, notes: list[str]) -> str:
        """The warning: an absent main, ``notes`` (deferred bad lines, a default fit), the unnamed partial lines."""
        partial = self.snapshot.reader.partial_notes[self.named:] if self.snapshot is not None else []
        absent = [f"{self.absent}, so no /goal states a general cap: not gated"] if self.absent else []
        return decision_warning(PREFIX, "overall gate", [*absent, *notes, *partial])


def over_message(head: str, measured: Overall) -> str:
    """The overall gate's refusal at or over its cap, naming the window, the figures and where the cap comes from."""
    if measured.cap == 0:
        return f"{head}: this session's /goal states a general cap of 0 %/h, which refuses every launch above medium"
    return (f"{head}: this session's overall burn (Fable-pool %/h / 2 + every other model's %/h, operator 2026-11-17) "
            f"over the last {measured.hours:.6f} h ({measured.why}) is {measured.rate:.6f} %/h of the weekly limit "
            f"({measured.fits}), at or over the general cap of {measured.cap:.6f} %/h its /goal states (rate - cap = "
            f"{measured.rate - measured.cap:+.6e} %/h)")
