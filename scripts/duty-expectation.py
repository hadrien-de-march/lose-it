#!/usr/bin/env python3
"""Which offline runners are EXPECTED, and which are a fault.

A pool that spans a laptop parks that laptop's listeners every evening. A
watchdog that does not know the schedule reports those as capacity loss, every
night, for as long as the schedule stands -- and a watchdog that cries wolf
nightly is one nobody reads on the night the laptop is genuinely dead. That is
the whole reason this exists: not to silence an alert, but to keep the alert
worth reading.

WHY THE RULE IS SCHEDULE-BASED AND NOT PROBE-BASED
--------------------------------------------------
The watchdog runs on whichever host is on duty, and it cannot read the other
host's local files -- which is exactly when it needs the answer. The committed
`host_ci.duty` block is the only description of the pool that every host can
read, so the question "should this listener be running right now?" is answered
from the schedule and the clock, never from the machine.

WHY THE RUNNER NAME IS DECLARED AND NOT DERIVED
-----------------------------------------------
This starts from a GitHub runner NAME (that is what `actions/runners` returns)
and the schedule speaks in DIRECTORY names. Measured on this fleet, both from
their real sources:

    air-hstack-review-1  ==  air-hstack-review-1     (provisioner-created)
    mac-hstack           !=  actions-runner-hstack   (predates the provisioner)

The mapping is not a function of the strings, so a host that needs one declares
it (`runner_names`). A runner this schedule cannot place is reported as
UNKNOWN and left to the caller -- never quietly assumed to be expected, which
would be a way to make a real outage invisible by omitting a line of config.

EXIT STATUS is not a verdict. This prints a classification and exits 0; the
caller decides what is an alert. A refusal (unreadable config, bad clock) exits
non-zero, because a classification this run could not compute must not read as
"nothing was expected to be offline".

WHAT IS DELIBERATELY NOT HERE
-----------------------------
A companion "which classes are merely WAITING for their next window" report was
written and then removed, because it can never fire: the coverage invariant
refuses any schedule in which a class is not accepting somewhere across all 24
hours, so at every instant at least one host serving each class is on duty. A
deep queue is therefore always starvation and never a duty window, and a branch
that cannot be taken is worse than no branch. `tests/test_duty_expectation.py`
proves the impossibility rather than asserting it.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import sys
from dataclasses import dataclass
from pathlib import Path


def _repo_root() -> Path:
    """The directory holding `.hstack.yaml`, found by walking up from this file.

    Not `parent.parent`: this script ships at `templates/scripts/` and is
    symlinked into `scripts/`, and `resolve()` follows the link -- so the fixed
    hop lands in `templates/` and finds neither the config nor the package.
    """
    here = Path(__file__).resolve()
    for candidate in (here, *here.parents):
        if (candidate / ".hstack.yaml").is_file():
            return candidate
    return here.parent.parent


REPO_ROOT = _repo_root()
# PREPENDED, and that direction is deliberate. A CONSUMER has `hstack`
# pip-installed and no `src/hstack`, so this branch never fires for them and the
# installed package is used. Inside a checkout that DOES carry the package, the
# script and the package shipped together and that tree is what this file was
# written against -- appending instead let a stale site-packages copy win, which
# fails with a missing module rather than a wrong answer, but only by luck.
if (REPO_ROOT / "src" / "hstack").is_dir() and str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from hstack.config import load_config  # noqa: E402
from hstack.host_duty import DutyHost, HostDutySchedule  # noqa: E402
from hstack.host_duty_clock import MINUTES_PER_DAY, format_minute  # noqa: E402


def _minute_of_day(when: _dt.datetime) -> int:
    return when.hour * 60 + when.minute


def _load(config: Path) -> HostDutySchedule | None:
    """The duty block, or None when the consumer declares none.

    None is the ordinary case for a single-host pool and means "this tool has
    nothing to say" -- distinct from a config that could not be read at all,
    which `load_config` raises on and this deliberately does not catch.
    """
    return load_config(config).host_ci_duty



def _drain_cutoff(host: DutyHost, minute: int) -> int | None:
    """The minute this host stopped ACCEPTING, when it is inside a drain tail.

    Read off ``accepting_spans`` rather than recomputed from the window and the
    drain: that tuple is the DERIVED answer the verdict itself was taken from,
    and a second computation of it here is a second thing to keep in step with
    how stretches merge across midnight.

    The tail is the stretch whose accepting span ended within
    ``drain_ahead_minutes`` before now, measured on the circle so a window that
    wraps midnight reads the same as one that does not. None when no span fits,
    which is the drain-of-zero case where there is no tail to name.
    """
    # A FRAGMENT BOUNDARY IS NOT AN ENDING. A window that wraps midnight is
    # stored as two spans -- 23:00-03:00 with a 125-minute drain becomes
    # (1380, 1440) and (0, 55) -- and 1440 is where the DAY ends, not where this
    # host stopped accepting. Reading it as a cutoff made the diagnostic say
    # "stopped accepting at 24:00" at 01:00, when the real answer is 00:55
    # (agent-review MEDIUM on hstack#1771). A span whose end is another span's
    # start is a stretch that CONTINUES, so it is skipped and the true ending is
    # found on the far side of midnight.
    #
    # This also gives the 24/7 host the right answer for free: its single span
    # ends where it starts, so nothing is ever an ending and the caller is told
    # there is no drain tail to name -- which is exactly true of a host that
    # never stops accepting.
    starts = {start % MINUTES_PER_DAY for start, _ in host.accepting_spans}
    for _, end in host.accepting_spans:
        if end % MINUTES_PER_DAY in starts:
            continue
        if 0 <= (minute - end) % MINUTES_PER_DAY < host.drain_ahead_minutes:
            return end
    return None


def _off_duty_explanation(name: str, host: DutyHost, windows: str, minute: int) -> str:
    """Why an offline runner is expected -- CLOSED window, or open-but-draining.

    Reporting the raw window alone made the drain case read as a contradiction:
    at 21:30 the message said "off duty (11:00-23:00 UTC)" while the window it
    quoted was plainly still open, so the one number that explains the verdict --
    the cutoff the drain moved it to -- was the number missing (agent-review
    MEDIUM on hstack#1771). The verdict comes from `accepting`, so the message
    says what `accepting` used.
    """
    if not host.on_duty(minute):
        return f"{name} — off duty ({host.host_id}: {windows} UTC); parked, not lost"
    cutoff = _drain_cutoff(host, minute)
    if cutoff is None:
        return (
            f"{name} — not accepting ({host.host_id}: {windows} UTC is open, but the "
            f"schedule places this minute outside every accepting span); parked, not lost"
        )
    return (
        f"{name} — draining ({host.host_id}: its window {windows} UTC is still OPEN, but it "
        f"stopped accepting at {format_minute(cutoff)} UTC, {host.drain_ahead_minutes} min "
        f"ahead of the close, so a job handed over now could be cut off mid-run); "
        f"parked, not lost"
    )


def _cap_parked(
    schedule: HostDutySchedule, names: list[str], minute: int
) -> dict[str, tuple[str, str]]:
    """Offline runner name -> (verdict, explanation), for names in a CAPPED class.

    A class whose ``max_online`` sits BELOW its declared pool is one the
    controller is deliberately keeping partly down, so the listeners the cap
    parks being offline is the schedule working, not capacity lost (hstack#1771
    review, DESIGN_CONFLICT).

    WHICH listeners the cap parks is now RECORDED, not inferred (hstack#1808).
    ``DutyHost.cap_parked`` names them from committed config -- the tail of the
    declared ``runners`` list past ``max_online`` -- and the controller hands the
    same names to the reconciler as the ones to stop. So this reads the decision
    rather than guessing it from who happens to be offline. The distinction is
    the whole fix: an earlier revision excused ``sorted(offline)[:shortfall]``,
    which with pool a/b/c capped at 2, a parked `c` and a failed `a` excused `a`
    and reported `c` (agent-review DESIGN_CONFLICT on hstack#1771, round 12). An
    ordering over the OFFLINE set is a guess about the reconciler; the recorded
    assignment is the reconciler's own instruction, so it excuses `c` and
    reports `a`, whatever order the names arrive in.

    WHEN THE RECORD DOES NOT MATCH THE POOL it is not trusted: if a listener the
    record says is parked is NOT reported offline, something other than the
    planned reconciler moved it (a hand start, a substitution), so the record is
    stale for this class. The verdict then falls back -- loudly, naming the
    contradicting listener -- to the class-level count verdict, which is the
    strongest claim the counts alone support. It never guesses.

    THE BOUNDARY, AND WHY IT IS A PROPERTY RATHER THAN A GAP
    --------------------------------------------------------
    This accounts for the DECLARED cap and nothing else. `_load_adjusted` in
    ``hstack.host_duty_controller`` can also park a listener -- it sheds under
    load pressure down to ``MIN_ONLINE_UNDER_PRESSURE`` -- and a runner shed
    that way is reported here as a FAULT (agent-review DESIGN_CONFLICT on
    hstack#1771, round 11). The shed target is a function of LIVE host load,
    which no committed record can know; asking the host would make this a
    probe, which the classifier promises not to be. `plan_for_host` has no
    caller today, so nothing is shed yet and this boundary costs nothing; the
    day it starts costing something the symptom is a false FAULT on a
    deliberately shed runner, and this note is how that is told from a real one.
    """
    excused: dict[str, tuple[str, str]] = {}
    for (host_id, label_class), offline in _offline_by_class(schedule, names, minute).items():
        host = schedule.host(host_id)
        parked = tuple(host.runners.github_name(entry) for entry in host.cap_parked(label_class))
        # Equality of cap and pool (the whole fleet today) parks nothing and
        # excuses nothing, which a test pins directly. A cap ABOVE the pool is
        # refused at config load, so `parked` is never asked to be negative.
        if not parked:
            continue
        pool = host.runners.size(label_class)
        # `pool - len(parked)` IS the cap: `cap_parked` is the pool past it.
        cap = CapFacts(label_class, host_id, pool - len(parked), pool, parked)
        for name in sorted(offline):
            excused[name] = _cap_verdict(name, cap, offline)
    return excused


def _offline_by_class(
    schedule: HostDutySchedule, names: list[str], minute: int
) -> dict[tuple[str, str], list[str]]:
    """Offline runners on ACCEPTING hosts, grouped by (host, label class).

    Split from `_cap_parked` for the fleet size cap; the grouping is a distinct
    step from deciding how many of each group a cap excuses.
    """
    by_class: dict[tuple[str, str], list[str]] = {}
    for name in names:
        host = schedule.host_of_runner(name)
        if host is None or not host.accepting(minute):
            continue
        label_class = host.runners.class_of(name)
        if label_class is None:  # pragma: no cover - unreachable, see below
            # UNREACHABLE, AND IT FAILS LOUDLY RATHER THAN CONTINUING.
            # `host_of_runner` finds this runner through `directory_for`, and
            # both that and `class_of` delegate to the same `locate` walk, so a
            # None here means those two disagreed about one pool -- the exact
            # drift `locate` was introduced to make impossible. `continue`
            # silently dropped the runner from the cap accounting, which would
            # under-excuse a parked listener and report it as lost capacity: the
            # false alarm this whole PR exists to remove, arrived at through a
            # branch that says nothing (agent-review LOW on hstack#1771).
            raise AssertionError(
                f"{name!r} is owned by host {host.host_id!r} but that host's pool "
                f"reports no class for it. `directory_for` and `class_of` answer "
                f"from one walk, so they cannot disagree unless RunnerPool has been "
                f"changed to answer them separately."
            )
        by_class.setdefault((host.host_id, label_class), []).append(name)
    return by_class


@dataclass(frozen=True)
class CapFacts:
    """One capped class: its declared ceiling and the listeners it parks, by name."""

    label_class: str
    host_id: str
    cap: int
    pool: int
    parked: tuple[str, ...]

    def context(self) -> str:
        return (
            f"the {self.label_class!r} cap on {self.host_id} (max_online {self.cap} of "
            f"{self.pool} declared) parks {', '.join(self.parked)} by design"
        )


def _cap_verdict(name: str, cap: CapFacts, offline: list[str]) -> tuple[str, str]:
    """This runner's verdict inside a capped class.

    Per-runner from the recorded assignment when every parked listener is
    offline, which is what the record predicts. Otherwise the record is
    contradicted by the pool and the verdict falls back to counts.
    """
    unconfirmed = [entry for entry in cap.parked if entry not in offline]
    if unconfirmed:
        return _count_verdict(name, cap, offline, unconfirmed)
    if name in cap.parked:
        return ("expected", f"{name} — {cap.context()}; parked, not lost")
    return ("fault", f"{name} — OFFLINE, and not one of the listeners {cap.context()}, "
                     f"so this is lost capacity, not a park")


def _count_verdict(name: str, cap: CapFacts, offline: list[str],
                   unconfirmed: list[str]) -> tuple[str, str]:
    """The class-level fallback, taken when the recorded assignment is stale.

    The counts still support one claim -- how MANY are lost -- so that is what
    is stated, with the contradiction named first so the fallback is never
    silent. Which listener is which is not claimed in either branch.
    """
    shortfall = len(cap.parked)
    stale = (
        f"WARNING: the recorded cap assignment is STALE for this class — it parks "
        f"{', '.join(unconfirmed)}, which is NOT reported offline, so something other than "
        f"the planned reconciler moved a listener and this falls back to counts"
    )
    if len(offline) <= shortfall:
        return ("expected", f"{name} — {stale}; the cap parks {shortfall} of {cap.pool}, "
                            f"which accounts for all {len(offline)} offline; parked, not lost")
    return ("fault", f"{name} — {stale}; the cap parks {shortfall} of {cap.pool} but "
                     f"{len(offline)} are offline, so {len(offline) - shortfall} of them are "
                     f"LOST CAPACITY. Every member of the class is named as a candidate "
                     f"rather than one being picked; check the class on {cap.host_id}")


def classify_offline(
    schedule: HostDutySchedule | None, names: list[str], minute: int
) -> list[tuple[str, str]]:
    """Each offline runner name -> (verdict, explanation).

    Verdicts: ``expected`` (its host is off duty now, or it is one of the
    listeners its class's ``max_online`` cap parks by name), ``fault`` (lost
    capacity -- its host is accepting and nothing excuses it; or, when the
    recorded cap assignment is contradicted by the pool, its capped class has
    more offline than the cap parks and each member is a candidate),
    ``unknown`` (no host declares it).
    """
    cap_parked = {} if schedule is None else _cap_parked(schedule, names, minute)
    return [_classify_one(schedule, name, cap_parked, minute) for name in names]


def _classify_one(
    schedule: HostDutySchedule | None,
    name: str,
    cap_parked: dict[str, tuple[str, str]],
    minute: int,
) -> tuple[str, str]:
    """One runner's verdict. Split from `classify_offline` for the size cap.

    The order of the branches is the rule: a cap park is checked BEFORE
    `accepting`, because a capped listener is offline inside an accepting
    window by design and the accepting test alone would call it a fault.
    """
    if schedule is None:
        return ("unknown", f"{name} — no host_ci.duty block, so no schedule can excuse it")
    host = schedule.host_of_runner(name)
    if host is None:
        return (
            "unknown",
            f"{name} — no host in host_ci.duty declares this runner, so whether it "
            f"should be running now cannot be established from the committed schedule",
        )
    windows = ", ".join(f"{format_minute(w.start)}-{format_minute(w.end)}" for w in host.windows)
    if name in cap_parked:
        # Already a (verdict, explanation): a capped class can be EXPECTED or
        # FAULT depending on how many of it are down, and only the counts say which.
        return cap_parked[name]
    if host.accepting(minute):
        return (
            "fault",
            f"{name} — OFFLINE during its host's declared duty window "
            f"({host.host_id}: {windows} UTC) beyond what any max_online cap accounts "
            f"for, so this is lost capacity, not a park",
        )
    return ("expected", _off_duty_explanation(name, host, windows, minute))


def _parse_at(value: str | None) -> _dt.datetime:
    if value is None:
        return _dt.datetime.now(_dt.UTC)
    # Refused rather than interpreted, for the reason the windows are: a naive
    # local time here would silently mean something different on each host.
    parsed = _dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise SystemExit(
            f"--at {value!r} carries no timezone. Duty windows are UTC, and a naive time "
            f"would mean a different instant on each host; pass e.g. 2026-08-29T21:30+00:00."
        )
    return parsed.astimezone(_dt.UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=("classify-offline",))
    parser.add_argument("names", nargs="*", help="GitHub runner names (classify-offline)")
    parser.add_argument("--config", default=str(REPO_ROOT / ".hstack.yaml"))
    parser.add_argument("--at", default=None, help="an ISO-8601 instant WITH a timezone")
    args = parser.parse_args(argv)

    when = _parse_at(args.at)
    minute = _minute_of_day(when)
    schedule = _load(Path(args.config))

    names = args.names or [line.strip() for line in sys.stdin.read().splitlines() if line.strip()]
    for verdict, explanation in classify_offline(schedule, names, minute):
        print(f"{verdict} {explanation}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
