"""Per-model weekly meters beside the general one: the Fable line of gauge, report, calibrate (hstack#4403).

OPERATOR REQUEST 2026-11-15 ~19:05 Paris, relayed by QTP's Platform session: "add measure of Fable burn to the AI usage
API", then "propagate to other sessions and to hstack"; clarified ~19:15 Paris: "the goal of the new formulation is to
monitor Fable weekly limit as well as General weekly limit" and "Fable has a weekly limit as well". The operator's
budget is 0.5 % of each weekly limit per hour.

A meter is a pool with its OWN weekly limit, its own reset instant and its own percent reading. Its burn is the
effective tokens of the calls whose model id matches the meter's declared pattern; its rate (effective tokens per 1%
of ITS limit) is fitted from ITS readings, kept in a state file beside the general one, so the general calibration is
untouched. The line reads like Claude's own Fable gauge on the usage page: % used of Fable's own weekly limit (operator,
2026-11-15, on the #4405 DESIGN_CONFLICT: "Just do the right thing like the Fable gauge in Claude"). The rate comes from
the meter's readings; only while it has none, the declared pool share applied to the general fit stands in, and the
line says which of the two it uses. With neither, the line shows raw effective tokens per hour, never a percent.
To add a family (opus, sonnet, haiku), add a row to ``METERS`` and list it in ``SHOWN_METERS``.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from claude_usage_burn_account import login_calls, login_readings, usable_reading
from claude_usage_burn_calib import WEEK, Reading, compute_calibration, load_readings, opens_a_week, segment_reset
from claude_usage_burn_model import (
    EXIT_OK,
    EXIT_OVER,
    EXIT_UNCALIBRATED,
    BurnError,
    Call,
    JsonObject,
    ScanResult,
    Tally,
    Weights,
)
from claude_usage_burn_owner import own_calls
from claude_usage_burn_report import _n
from claude_usage_burn_runway import runway_json
from claude_usage_burn_scan import paris_label, scan
from claude_usage_burn_split import Split, record_split, split_of
from claude_usage_burn_who import login_account, namer


@dataclass(frozen=True)
class MeterSpec:
    """A model family: the fragment its model ids contain, and its pool's share of the general weekly limit."""

    pattern: str
    pool_share: float | None  # None: no declared share, so no derived fit (a ``calibrate --meter`` fit only)


#: meter name -> spec. Fable's pool is "up to 50 % of your weekly limit" (claude.ai Settings > Usage, 2026-11-15),
#: so one Fable-pool point is 0.5 x the general tokens per point until a Fable reading fits it directly.
METERS: dict[str, MeterSpec] = {
    "fable": MeterSpec("fable", 0.5), "opus": MeterSpec("opus", None),
    "sonnet": MeterSpec("sonnet", None), "haiku": MeterSpec("haiku", None),
}
#: The meters printed beside the general one. Only Fable has its own weekly limit today.
SHOWN_METERS: tuple[str, ...] = ("fable",)


def meter_matches(meter: str, model: str) -> bool:
    return METERS[meter].pattern in model.lower()


def meter_tally(calls: Iterable[Call], meter: str) -> Tally:
    """The tally of the calls of ``meter``'s models only."""
    tally = Tally()
    for call in calls:
        if meter_matches(meter, call.model):
            tally.add(call)
    return tally


def refuse_incomplete(result: ScanResult, span: str) -> None:
    """A partial delta never becomes a reading, which nothing corrects later: no uncounted record and no partial tail
    (a last line still being written, which may hold usage). The one rule of every command that records a reading."""
    if result.uncounted() or result.partial_tail:
        raise BurnError(f"{result.uncounted_report(span)}; first error: {result.first_error or 'none'}; "
                        "no reading was recorded from an incomplete scan")


def effective_span(args: argparse.Namespace, start: datetime, at: datetime, what: str) -> tuple[float, str]:
    """Effective tokens burned from ``start`` (named ``what``) to ``at``, of the meter with ``--meter``, and a note."""
    # Usage only: an empty limit window, so a record carrying a limit alone is never read.
    meter = args.meter
    model = None if meter is None else (lambda name: meter_matches(meter, name))  # its records only (r97)
    result = scan(Path(args.root).expanduser(), start, at, at, model=model)
    refuse_incomplete(result, f"calibration scan of {args.root} from {paris_label(start)} to {paris_label(at)}")
    calls, others, unnamed = own_calls(result.calls, Path(args.root).expanduser(), args.account, namer(args.sources))
    delta = Tally()
    for call in calls:
        delta.add(call)
    if args.meter is not None:
        delta = meter_tally(calls, args.meter)
    since = delta.effective(args.weights)
    note = (
        f"effective tokens since {what} ({paris_label(start)}): {_n(since)} "
        f"over {delta.calls} call(s){' of the meter' if args.meter else ''} of account {args.account} "
        f"({others} call(s) of other accounts left out, "
        f"{unnamed} naming no account counted in); {result.scan_line()}"
    )
    return since, note


def with_week_start_baseline(
    args: argparse.Namespace, readings: Sequence[Reading], reading: Reading
) -> tuple[Reading, str]:
    """``reading`` with the effective tokens since its week began (reset instant minus 7 days), and a note, when it
    opens a week and carries its reset instant: it then pairs with an implicit 0 % reading, so one reading per week
    calibrates (hstack#4560). Any other reading comes back unchanged with no note. A reset instant more than 7 days
    after the reading cannot end the week the reading is in: it is refused for EVERY reading, before the caller
    records anything (hstack#4568, which recorded it with a note); exactly 7 days is the week's first instant."""
    reset = reading.week_resets_at
    if reset is None:
        return reading, ""
    start = reset - WEEK
    if start > reading.at:
        raise BurnError(f"--week-resets-at {paris_label(reset)} is more than 7 days after the reading at "
                        f"{paris_label(reading.at)}: a weekly limit resets within 7 days of any reading, so it cannot "
                        "end the week the reading is in; nothing was recorded")
    if not opens_a_week(readings, reading):
        return reading, ""
    if start == reading.at:
        return reading, (f"no week-start baseline: the reading at {paris_label(reading.at)} is the very start of its "
                         "week, so there is no span to pair with an implicit 0% reading")
    since, note = effective_span(args, start, reading.at, "the start of the week")
    return replace(reading, effective_since_week_start=since), f"{note} (implicit 0% reading at that instant)"


def models_tally(by_model: Mapping[str, Tally], meter: str) -> Tally:
    """The same from a per-model breakdown (a window's ``by_model``)."""
    tally = Tally()
    for model, part in by_model.items():
        if meter_matches(meter, model):
            tally.merge(part)
    return tally


def meter_state_file(state: Path, meter: str) -> Path:
    """The meter's own readings file, beside the general one (``cal.jsonl`` -> ``cal-fable.jsonl``)."""
    return state.with_name(f"{state.stem}-{meter}{state.suffix}")


def meter_fit(state: Path, meter: str, weights: Weights, general_rate: float | None,
              as_of: datetime | None = None) -> tuple[float | None, str]:
    """(effective tokens per 1% of the meter's own limit, where it comes from); a reading fit beats the derivation.
    ``as_of`` is the instant the source label judges an expired week at (the Agent gate's decision; None: unjudged)."""
    readings = load_readings(meter_state_file(state, meter))
    calibration = compute_calibration(readings, weights, as_of, login_account())
    if calibration.tokens_per_percent is not None:
        # Its source says which week the rate is from: an older week's FALLBACK read as a current fit (hstack#4574).
        return calibration.tokens_per_percent, f"fitted from the {meter} readings ({calibration.source})"
    share = METERS[meter].pool_share
    if share is None or general_rate is None:
        return None, ""
    return general_rate * share, (f"derived: {share:g} x the general fit, the {meter} pool being up to "
                                  f"{share * 100:g} % of the weekly limit; a `calibrate --meter {meter}` fit overrides")


@dataclass(frozen=True)
class Figure:
    """One graded line: a pool's burn per hour against its own budget."""

    pool: str
    scope: str
    hours: float
    per_hour: float  # effective tokens per hour (per session for an average)
    rate: float | None
    budget: float
    source: str = ""

    @property
    def percent(self) -> float | None:
        return None if self.rate is None else self.per_hour / self.rate

    @property
    def verdict(self) -> str | None:
        return None if self.percent is None else ("OVER" if self.percent > self.budget else "UNDER")

    def as_json(self) -> JsonObject:
        return {"pool": self.pool, "scope": self.scope, "hours": self.hours, "budget_percent_per_hour": self.budget,
                "calibrated": self.rate is not None, "effective_tokens_per_hour": self.per_hour,
                "effective_tokens_per_percent": self.rate, "rate_source": self.source,
                "percent_per_hour": self.percent,
                "verdict": self.verdict or "UNCALIBRATED"}

    def line(self) -> str:
        head = f"{self.pool} meter ({self.scope})"
        if self.percent is None:
            return (f"{head}: UNCALIBRATED, no {self.pool} weekly-limit fit yet: {_n(self.per_hour)} {self.pool} "
                    f"effective tokens/h over the last {self.hours:g} h; budget {self.budget:.2f} %/h cannot be "
                    f"evaluated (run `calibrate --meter {self.pool} --weekly-percent P --week-resets-at T` twice, "
                    "an hour or more apart, or fit the general limit first)")
        return (f"{head}: {self.percent:.2f} %/h of the {self.pool} weekly limit over the last {self.hours:g} h "
                f"(budget {self.budget:.2f} %/h): {self.verdict} [{self.source}]")


def meter_figures(
    tallies: Mapping[str, Tally], args: argparse.Namespace, hours: float, divisor: int, scope: str,
    general_rate: float | None,
) -> list[Figure]:
    """One figure per shown meter; ``tallies`` maps a meter to its tally over the window."""
    state = Path(args.state_file).expanduser()
    weights: Weights = args.weights
    own: float | None = args.fable_budget_percent_per_hour
    figures = []
    for meter in SHOWN_METERS:
        budget = own if meter == "fable" and own is not None else args.budget_percent_per_hour
        per_hour = tallies[meter].effective(weights) / hours / max(divisor, 1)
        rate, source = meter_fit(state, meter, weights, general_rate)
        figures.append(Figure(meter, scope, hours, per_hour, rate, budget, source))
    return figures


def window_tallies(calls: Iterable[Call]) -> dict[str, Tally]:
    materialised = list(calls)
    return {m: meter_tally(materialised, m) for m in SHOWN_METERS}


def gauge_split(figures: Sequence[Figure], general_tokens: float, general_rate: float | None) -> Split:
    """The Fable / non-Fable split of the overall (hstack#4508) from the Fable figure and the general one."""
    fable = next((f for f in figures if f.pool == "fable"), None)
    if fable is None:
        raise BurnError(f"the pool split needs the fable meter, but SHOWN_METERS is {SHOWN_METERS}")
    return split_of(fable.scope, fable.hours, general_tokens, general_rate, fable.per_hour, fable.percent)


def recorded_split(figures: Sequence[Figure], general_tokens: float, general_rate: float | None,
                   args: argparse.Namespace, session: str | None) -> Split:
    """The gauge's split, also left in the state file the Agent gate reads; ``session`` None is the average."""
    split = gauge_split(figures, general_tokens, general_rate)
    now: datetime | None = args.now
    record_split(split, session, now or datetime.now(UTC))
    return split


def meter_lines(figures: Iterable[Figure], general_tokens: float, general_rate: float | None,
                args: argparse.Namespace, session: str | None = None) -> list[str]:
    """Every meter line, then the pool split; ``general_tokens`` is the general effective tokens per hour."""
    shown = list(figures)
    split = recorded_split(shown, general_tokens, general_rate, args, session)
    return [*(figure.line() for figure in shown), split.line()]


def emit_gauge_json(general: Figure, figures: Iterable[Figure], args: argparse.Namespace,
                    session: str | None = None) -> int:
    """``gauge --json``: the general figure and every meter's, graded each against its own budget, and the split."""
    shown = list(figures)
    weights: Weights = args.weights
    payload: JsonObject = {"general": general.as_json(), "meters": {f.pool: f.as_json() for f in shown},
                           "split": recorded_split(shown, general.per_hour, general.rate, args, session).as_json(),
                           "weights": {"input": weights.input, "cache_write": weights.cache_write,
                                       "cache_read": weights.cache_read, "output": weights.output}}
    if getattr(args, "account_runway", False):  # one more scan of the root: only on request (claude_usage_burn_runway)
        payload["account"] = runway_json(args, general.rate)
    print(json.dumps(payload, indent=2, sort_keys=True))
    if general.verdict is None:
        return EXIT_UNCALIBRATED
    return EXIT_OVER if general.verdict == "OVER" else EXIT_OK


def check_meter(name: str | None) -> str | None:
    """A ``--meter`` value must be a declared meter; an unknown one is a named error, never a silent global write."""
    if name is not None and name not in METERS:
        raise BurnError(f"unknown meter {name!r}; declared meters: {sorted(METERS)}")
    return name


def meters_json(tallies: Mapping[str, Tally], weights: Weights) -> JsonObject:
    """``report --json``: each shown meter's tally over the window (effective tokens; no percent without a fit)."""
    return {m: tallies[m].as_json(weights) for m in SHOWN_METERS}


def meters_report_lines(tallies: Mapping[str, Tally], weights: Weights, active: int) -> list[str]:
    """``report``: each shown meter's effective tokens over the window and per active session."""
    return [f"{m} meter (calls of {m} models only): effective {_n(tallies[m].effective(weights))} over "
            f"{tallies[m].calls} call(s), {_n(tallies[m].effective(weights) / max(active, 1))} per active session "
            f"({active}); %/h of the {m} weekly limit and its fit source: see `gauge`"
            for m in SHOWN_METERS]


def _runway_missing(head: str, meter: str, has_readings: bool, why: str) -> str:
    """The unknown line when a runway input is missing: the ``--meter`` command first, then what is wrong."""
    command = f"`calibrate --meter {meter} --weekly-percent P --week-resets-at T`"
    detail = why if has_readings and why else f"no {meter} reading with a rollover instant and a fit is recorded"
    return f"{head}: unknown (record the {meter} meter with {command}; {detail})"


def _runway_line(meter: str, args: argparse.Namespace, general_rate: float | None, tally: Tally, hours: float,
                 end: datetime, uncounted: int) -> str:
    """How long ``meter``'s weekly limit lasts at this Mac's measured Fable rate, against the hours to its reset."""
    head, state, weights = f"{meter} runway", Path(args.state_file).expanduser(), args.weights
    if uncounted:  # the account window's rate would only be a lower bound
        return (f"{head}: unknown ({uncounted} transcript record(s) of the account window could not be counted, so "
                "its Mac-wide rate is only a lower bound)")
    rate, _ = meter_fit(state, meter, weights, general_rate)
    readings = load_readings(meter_state_file(state, meter))
    reading, why = usable_reading(readings, weights, end)
    reset = segment_reset(login_readings(readings)[0])
    if rate is None or reading is None or reset is None:
        return _runway_missing(head, meter, bool(readings), why)
    result = scan(Path(args.root).expanduser(), reading.at, end, reading.at)
    if result.uncounted():
        return (f"{head}: unknown ({result.uncounted()} transcript record(s) since the last reading could not be "
                f"counted, first at {result.uncounted_at}; fix or remove them, then rerun)")
    calls = login_calls(result.calls, Path(args.root).expanduser())
    used = reading.weekly_percent + meter_tally(calls, meter).effective(weights) / rate
    return _runway_text(head, meter, used, tally.effective(weights) / hours / rate, reset, end)


def _runway_text(head: str, meter: str, used: float, per_hour: float, reset: datetime, end: datetime) -> str:
    left = max(100.0 - used, 0.0)
    to_reset = (reset.astimezone(UTC) - end.astimezone(UTC)) / timedelta(hours=1)
    lasts = "no burn measured" if per_hour <= 0 else f"lasts {left / per_hour:.1f} h"
    verdict = "" if per_hour <= 0 else (": RUNS OUT before the reset" if left / per_hour < to_reset
                                         else ": lasts past the reset")
    return (f"{head}: {used:.1f}% of the {meter} weekly limit used, {left:.1f}% left, {to_reset:.1f} h to its reset "
            f"({paris_label(reset)}); at the measured account rate {per_hour:.2f} %/h (this Mac) it {lasts}{verdict}")


def runway_lines(args: argparse.Namespace, general_rate: float | None, by_model: Mapping[str, Tally], hours: float,
                 end: datetime, uncounted: int = 0) -> list[str]:
    """One runway line per shown meter; ``by_model`` is the account window's per-model breakdown."""
    return [_runway_line(m, args, general_rate, models_tally(by_model, m), hours, end, uncounted)
            for m in SHOWN_METERS]
