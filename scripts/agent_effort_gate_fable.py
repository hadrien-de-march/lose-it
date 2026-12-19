#!/usr/bin/env python3
"""The Fable-pool half of ``agent_effort_gate.py``: refuse a Fable launch or resume over the session's Fable cap.

OPERATOR RULING 2026-11-18 (hstack#4581): "and fix it so that they achieve their goal". A Fable launch, or a SendMessage
resume of a Fable subagent, is REFUSED while this session's Fable burn (main and subagent transcripts, weighted and
fitted as ``claude_usage_burn.py gauge`` does) is at or over its cap F: ``CAP_ENV``, else the newest /goal's, else
``DEFAULT_FABLE_CAP``. The burn is averaged over max(``WINDOW_HOURS``, expected run / F), the window that fits one
run under the cap (OPERATOR RULING 2026-11-22, ``agent_effort_gate_window.py``). Fail closed for Fable only: what
cannot be read refuses, named.
"""

from __future__ import annotations

import contextlib
import math
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from agent_effort_gate_records import MTIME_SLACK_S, Call, HookInput, counted, decision_warning, hook_input
from agent_effort_gate_records import Identity, merge_counts, newest, within
from agent_effort_gate_records import meta as _meta
from agent_effort_gate_records import present as _present
from agent_effort_gate_records import text as _text
from agent_effort_gate_records import timestamp as _timestamp  # noqa: F401 -- the instant rule tests read here
from agent_effort_gate_snapshot import Reader, Snapshot, candidates, goal_body, session_snapshot
from agent_effort_gate_window import FLOOR_HOURS, RUN_LOOKBACK_S, Diagnostics, Fit, OnceFit, as_fit, decision_deadline
from agent_effort_gate_window import fable_fit_of, fable_share_target, general_fit, instant, once_fit  # noqa: F401
from agent_effort_gate_window import over_cap_message, settled_run, weighted

PREFIX = "hstack/agent-effort-gate"
RESUME_TOOL = "SendMessage"
CAP_ENV = "HSTACK_FABLE_BUDGET_PERCENT_PER_HOUR"
DEFAULT_FABLE_CAP = 0.25  # OPERATOR 2026-11-18: the cap (% of the Fable pool per hour) when the /goal states none
WINDOW_HOURS = FLOOR_HOURS  # the FLOOR of the burn window, which adapts to the cap (agent_effort_gate_window.py)
CLOCK_SKEW_S = MTIME_SLACK_S  # the gauge's MTIME_SLACK: the mtime pre-filter's slack (``candidates``)
GAUGE_MIN_PYTHON = (3, 11)  # the burn gauge needs it (datetime.UTC, ISO instants ending in "Z")
FABLE = "fable"
ASSUMED_FABLE = "fable (assumed: a call names no model)"  # decides as Fable, and is said
# A cap is the WHOLE token before its "%" (after "(" or "~"): ".25" and "2e-1" read; "0,25" refuses, never in part.
_PERCENT = r"(?<!\S)[(~]*([^\s%(~]+)\s*%\s*(?:/\s*h\s*)?of\s+(?:the\s+)?"
DECIMAL = re.compile(r"(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
FABLE_CAP_PATTERNS = (
    re.compile(_PERCENT + r"fable\s+(?:weekly\s+(?:limit|budget)|pool)\b", re.I),
    re.compile(_PERCENT + r"weekly\s+limit\s*\(\s*(?:global\s+and\s+fable|fable\s+and\s+global)\s*\)", re.I),
)
GENERAL_CAP_PATTERN = re.compile(_PERCENT + r"(?:general\s+|global\s+)?weekly\s+limit\b", re.I)
SKIP = "names no subagent id, so it resumes no subagent of this session: the Fable cap is not checked"
HANDOFF = ("Use opus (high for reviewed code); for a Fable subagent's remaining work, launch an opus agent handed off "
           "from its PROGRESS.md and commits instead of resuming it.")


if TYPE_CHECKING:  # annotations only: the host's python3 can predate `type | None` at run time
    Goal = tuple[float | None, int, str]  # a /goal command: its instant (None: unreadable), line, arguments
    FitCheck = Callable[[float, float, float, float, str, str], "str | None"]  # (run, rate, cap, hours, why, fit)
    FitRead = Callable[[], "Fit | tuple[float, str]"]  # a fit reader: a ``Fit``, or a pinned (rate, source) pair


@dataclass(frozen=True)
class GoalCaps:
    """The caps a /goal states, in %/h: ``general`` of the weekly limit, ``fable`` of the Fable pool."""
    general: float | None = None
    fable: float | None = None


def _first_cap(patterns: tuple[re.Pattern[str], ...], text: str) -> float | None:
    """The cap of the EARLIEST match across ``patterns``, 0 included (review of 22115ca23: a later Fable-only phrasing
    outranked an earlier joint one); ``ValueError`` for a token that is no finite decimal."""
    matches = [found for pattern in patterns if (found := pattern.search(text))]
    if not matches:
        return None
    token = min(matches, key=lambda found: found.start()).group(1)  # a tie at one position keeps pattern order
    value = float(token) if DECIMAL.fullmatch(token) else math.nan
    if not math.isfinite(value):
        raise ValueError(f"the /goal cap {token[:40]!r} % is not a finite decimal number")
    return value


def goal_caps(text: str) -> GoalCaps:
    """The caps one /goal's ``<command-args>`` state, read as the hook reads them (``_newest_cap``)."""
    goals: list[Goal] = [(None, 1, goal_body(text))]
    both = ((GENERAL_CAP_PATTERN,), FABLE_CAP_PATTERNS)
    return GoalCaps(*(_newest_cap(goals, patterns, "the /goal") for patterns in both))


def main_pass(main: Path, deadline: float = math.inf,
              snapshot: Snapshot | None = None) -> tuple[list[Goal], list[Call], str]:
    """The main transcript's ONE pass (from the decision's ``snapshot``, else its own): its /goal COMMANDS (instant or
    None, line, arguments), its Fable or model-less calls, and the burn's deferred bad-line error, from the same bytes.
    A failed pass, and an undecodable line that may hold a /goal, raise; the first other bad line is deferred."""
    kept = (snapshot.reader if snapshot is not None else Reader(deadline)).pass_of(main)
    if kept.goal_bad or kept.fatal():  # EVERY diagnostic of the pass, never the first (review of 948cb3603)
        raise ValueError(kept.problems())
    return kept.goals, kept.calls, kept.problems()  # the deferred error names every bad line too (round 32)


def _newest_cap(goals: list[Goal], patterns: tuple[re.Pattern[str], ...], where: str) -> float | None:
    """The cap of the CHRONOLOGICALLY newest goal stating one, never the last in the file: the goals at the newest
    instant stating it and every untimed one are read, and ``newest`` refuses when they disagree. Timed goals are sorted
    once, newest first (a filter per distinct time was N squared)."""
    def stating(chosen: list[Goal]) -> list[tuple[float | None, int, float]]:
        return [(at, line, cap) for at, line, body in chosen if (cap := _first_cap(patterns, body)) is not None]

    untimed = stating([goal for goal in goals if goal[0] is None])
    timed = sorted(((at, line, body) for at, line, body in goals if at is not None),
                   key=lambda goal: (-goal[0], goal[1]))
    start = 0
    while start < len(timed):
        end = start
        while end < len(timed) and timed[end][0] == timed[start][0]:
            end += 1
        if group := stating(list(timed[start:end])):
            return newest(group + untimed, where, "goal cap")
        start = end
    return newest(untimed, where, "goal cap")


def _each_cap(main: Path, bodies: list[Goal]) -> tuple[GoalCaps, str]:
    """The caps of ``main``'s /goal commands, each read on its own: one that cannot be read is None, and named."""
    caps, unread = [], []
    for patterns, what in (((GENERAL_CAP_PATTERN,), "general"), (FABLE_CAP_PATTERNS, "Fable")):
        try:
            caps.append(_newest_cap(bodies, patterns, str(main)))
        except ValueError as error:
            caps.append(None)
            unread.append(f"the /goal {what} cap is unreadable ({main}): {error}")
    return GoalCaps(caps[0], caps[1]), "; ".join(unread)


def session_dir(transcript: Path) -> Path:
    """``<project>/<session>`` for a main transcript or for one of its ``<session>/subagents/agent-<id>.jsonl``."""
    return transcript.parent.parent if transcript.parent.name == "subagents" else transcript.with_suffix("")


def session_cap(main: Path, env: Mapping[str, str], deadline: float = math.inf,
                goals: list[Goal] | None = None) -> tuple[float, str, GoalCaps]:
    """(Fable cap, where it comes from, the goal's caps); ``ValueError`` for an override not a finite number >= 0 and,
    with no override, for an unreadable goal Fable cap. A goal cap that does not decide never refuses: it is named.
    The goal caps are read first so an invalid override's error names each unreadable one too (#5194)."""
    caps, unread = _each_cap(main, goals if goals is not None else main_pass(main, deadline)[0])
    note = f" ({unread})" if unread else ""
    raw, value = env.get(CAP_ENV), -1.0
    if raw is not None:  # SET: a blank value is a defect too, never read as absent
        with contextlib.suppress(ValueError):
            value = float(raw)
        if not (math.isfinite(value) and value >= 0):
            raise ValueError(f"${CAP_ENV}={raw!r} is not a finite number >= 0 of % of the Fable pool per hour{note}")
    if raw is not None:  # the override decides
        return value, f"${CAP_ENV}{note}", caps
    if "Fable cap is unreadable" in unread:
        raise ValueError(unread)
    if caps.fable is not None:
        return caps.fable, f"this session's /goal{note}", caps
    return DEFAULT_FABLE_CAP, f"the default (no Fable cap in this session's /goal){note}", caps


def _inventory(transcript: Path, deadline: float = math.inf, now: float | None = None) -> Snapshot:
    """A decision's ONE snapshot (``session_snapshot``): every file the decision reads is read once, through it."""
    folder = session_dir(transcript)  # the main transcript's absence is judged by the pass that reads it
    return session_snapshot(folder.with_suffix(".jsonl"), folder / "subagents", deadline, now)


def _burn_paths(opened: Snapshot, cut: float, deadline: float = math.inf) -> list[Path]:
    """The main transcript, every file the run history read (whatever its mtime: only its calls' own stamps decide) and
    every burn candidate, once each, the main first; linear (review of 594745d19). A file read for another reason only
    (a resume's model lookup, the launch search) joins by the candidate rule alone (review of 039a80f42). Keyed by
    file identity (``Reader.key``), never by path (round 32): one file under two names is read and counted once."""
    key = opened.reader.key
    paths: dict[Identity | Path, Path] = {key(opened.main): opened.main}
    for path in [*opened.history.values(), *candidates(opened, cut)]:
        within(deadline, path)
        paths.setdefault(key(path), path)
    return list(paths.values())


def fable_counts(transcript: Path, cut: float, until: float, deadline: float = math.inf,
                 inventory: Snapshot | None = None) -> dict[tuple[str, str], tuple[int, int, int, int]]:
    """Each Fable call of the session in ``[cut, until)``, the session gauge's window (``until`` itself is out: DECIDED
    on #4586, "Match the gauge"), keyed as the gauge keys it (message and request id, else uuid, else line),
    max-merged, read from ``inventory`` (the decision's snapshot). ``ValueError``: a call with no time/model."""
    merged: dict[tuple[str, str], tuple[int, int, int, int]] = {}
    opened = inventory if inventory is not None else _inventory(transcript, deadline)
    for path in _burn_paths(opened, cut, deadline):
        for call in opened.reader.read(path):
            if call.moment is None:
                what = call.model or "no model"
                raise ValueError(f"line {call.number} of {path} is a call ({what}) with no readable time")
            if not cut <= call.moment < until:
                continue
            if not call.model:
                raise ValueError(f"the call on line {call.number} of {path} names no model: "
                                 "Fable or not cannot be read")
            merge_counts(merged, call.key, counted(call))
    return merged


def fable_tokens_per_point(now: float | None = None, read_general: FitRead | None = None) -> Fit:
    """Effective Fable tokens per 1 % of the Fable pool, a ``Fit``: the gauge's ``meter_fit`` judged at ``now``,
    naming an older week or its derivation (27d3b2c8a), derived from the decision's ONE general read ``read_general``
    when given (#5155). Under an interpreter older than the gauge (macOS 3.9) it cannot be measured: refused, named."""
    if sys.version_info[:2] < GAUGE_MIN_PYTHON:
        raise ValueError(f"the Fable fit is the burn gauge's, which needs Python >= {GAUGE_MIN_PYTHON[0]}."
                         f"{GAUGE_MIN_PYTHON[1]}, and this hook runs {sys.executable} {sys.version.split()[0]}: put a "
                         "newer python3 first on the PATH the hooks run with")
    from claude_usage_burn_meter import meter_fit
    from claude_usage_burn_model import DEFAULT_STATE_FILE, Weights

    state = Path(DEFAULT_STATE_FILE).expanduser()
    general = general_fit(state, now) if read_general is None else as_fit(read_general())
    rate, source = meter_fit(state, FABLE, Weights(), general.rate, instant(now))
    if rate is None or not 0 < rate < math.inf:
        raise ValueError(f"no finite Fable fit > 0 could be derived from {state} (got {rate!r})")
    return fable_fit_of(rate, source, general)


def session_fable_rate(transcript: Path, now: float, deadline: float = math.inf, window_hours: float = WINDOW_HOURS,
                       per_point: FitRead | None = None, inventory: Snapshot | None = None) -> tuple[float, str]:
    """This session's Fable burn over the last ``window_hours`` in % of the Fable pool per hour, and the fit used."""
    tokens = weighted(fable_counts(transcript, now - window_hours * 3600, now, deadline, inventory).values())
    if tokens == 0:  # 0 at any fit, so none is read: the gauge may not even run here (review of e84b0f354)
        return 0.0, "no Fable token in the window, so no fit is read"
    fit = as_fit((per_point or once_fit(lambda: fable_tokens_per_point(now)))())
    return tokens / window_hours / fit.rate, fit.text()


def burn_window(transcript: Path, now: float, cap: float, deadline: float = math.inf,
                per_point: FitRead | None = None, inventory: Snapshot | None = None,
                notes: Diagnostics | None = None) -> tuple[float, str]:
    """(hours, why): max(``WINDOW_HOURS``, expected run / ``cap``), the run being the median of this session's own
    Fable subagent runs over 7 days (hstack#4692), kept in ``notes.expected_run``. A run is placed by the stamps INSIDE
    it, never its file's mtime: its named Fable calls stamped before ``now``, a sample when the newest is at or after
    ``now`` - 7 days (313b220d6)."""
    opened = inventory if inventory is not None else _inventory(transcript, deadline, now)
    since, fit = now - RUN_LOOKBACK_S, per_point or once_fit(lambda: fable_tokens_per_point(now))
    expected, basis, hours = settled_run(opened, since, now, cap, deadline, fit, notes if notes is not None else Diagnostics())
    return hours, (f"the window max({WINDOW_HOURS:g} h, run / cap) that fits one {expected:.3g} % Fable run ({basis}) "
                   f"under the cap")


def fable_refusal(transcript: object, what: str, now: float, env: Mapping[str, str], deadline: float = math.inf,
                  snapshot: Snapshot | None = None, fits: FitCheck | None = None,
                  per_point: OnceFit | None = None) -> tuple[str | None, str]:
    """``(refusal or None, warning)``: refused at or over the cap or unmeasurable, under it by ``fits`` (the run-fit
    check, hstack#4694); warned when a goal cap is unread. The fit is the decision's ONE ``per_point`` (#5155), every
    file read from its ONE ``snapshot``, made INSIDE the guard for a caller that passes none (review of 2d1c9ec1d)."""
    notes, opened = Diagnostics(), snapshot

    def warning(allowed: bool, stated: bool = False) -> str:  # #4851: every exit names each skipped partial line
        notes.extend(opened.reader.partial_notes if opened else ())  # an unverified pass's too (``Reader._stream``)
        return decision_warning(PREFIX, what, notes.shown(allowed, stated))  # stated: the refusal names the source

    try:
        opened = snapshot if snapshot is not None else _inventory(hook_input(transcript).transcript(), deadline, now)
        goals, _, unread = main_pass(opened.main, deadline, opened)  # its ONE pass: cap, launch search and burn
        cap, source, caps = session_cap(opened.main, env, deadline, goals)
        notes.cap_source(cap, source)  # learned here, rendered on EVERY exit below
        if cap == 0:
            return f"{PREFIX}: {what} refused: this session's Fable cap of 0 %/h (from {source}) refuses every Fable " \
                   f"call, with no burn read. {HANDOFF}", warning(False, True)
        if unread:  # the bad line the main pass deferred: the burn reads every line of the main transcript
            raise ValueError(unread)
        shared_fit = once_fit(lambda: fable_tokens_per_point(now)) if per_point is None else per_point  # window, burn
        hours, why = burn_window(opened.main, now, cap, deadline, shared_fit, opened, notes)
        rate, fit = session_fable_rate(opened.main, now, deadline, hours, shared_fit, opened)
    except Exception as error:  # noqa: BLE001 -- fails CLOSED: whatever stops the measurement refuses the call, named
        return (f"{PREFIX}: {what} refused: this session's Fable burn, its past Fable runs or its Fable cap could not "
                f"be measured from {transcript!r} ({type(error).__name__}: {error}). {HANDOFF}"), warning(False)
    # One expected run in a window sized to it reads at the cap: IEEE-754 noise must not let a second through.
    if rate < cap and not math.isclose(rate, cap, rel_tol=1e-12, abs_tol=0.0):
        notes.priced("the Fable burn", shared_fit)  # a fit that is not a current week's names itself on an allow
        unfit = fits(notes.expected_run, rate, cap, hours, why, fit) if fits is not None else None
        return unfit, warning(unfit is None)
    over = over_cap_message(f"{PREFIX}: {what} refused", hours, why, rate, fit, cap, source, caps.general, HANDOFF)
    return over, warning(False, True)  # the message states the cap's source: its parse error is named there


def _launch_model(paths: list[Path], tool_use_id: str, deadline: float, notes: list[str] | None = None,
                  snapshot: Snapshot | None = None) -> str:
    """The launch call's model, from EVERY copy in ANY of ``paths``, each from its ONE pass in the decision's
    ``snapshot``: a copy naming Fable or no model makes it Fable, whatever the order. A bad line is skipped (judged as
    Fable) and noted, also when a failed pass then refuses (review of 75572b136)."""
    reader = snapshot.reader if snapshot is not None else Reader(deadline)
    reader.search(tool_use_id)  # a no-op when the decision fixed it before its first pass
    models: set[str] = set()
    skipped, firsts = 0, []
    try:
        for path in paths:
            kept = reader.pass_of(path)
            skipped += kept.bad_count  # each file's first bad line is named, before a failure refuses
            firsts += [kept.problems()] if kept.bad_count else []  # EVERY bad line of the file (round 32)
            if kept.fatal():  # the refusal names EVERY diagnostic of this file (``Pass.problems``)
                raise ValueError(kept.problems())
            models |= kept.launched
    finally:  # a timeout mid-search still says which lines were skipped before it
        if skipped and notes is not None:
            notes.append(f"{skipped} transcript line(s) could not be read in the launch search (every one, "
                         f"per file: {'; '.join(firsts)})")
    if any(FABLE in model.lower() for model in models):
        return FABLE  # "" is kept for NO launch record (094d1e24c)
    return ASSUMED_FABLE if "" in models else min(models, default="")  # a copy naming no model (fde7815d6)


def resumed_model(transcript: object, agent: object, deadline: float = math.inf,
                  notes: list[str] | None = None, snapshot: Snapshot | None = None) -> str | None:
    """Subagent ``agent``'s model: its meta file's declared model decides before any other lookup; else its newest call,
    else (inherited) its launch call's, each read from the decision's ONE ``snapshot``. None when both its files are
    ABSENT (a peer); an error if one needed is not. ``transcript`` may be the decision's ``HookInput`` (``refusal``
    validates the hook's fields ONCE), else it is validated here."""
    fields = transcript if isinstance(transcript, HookInput) else hook_input(transcript, agent)
    name = fields.agent
    if not name:
        return None
    path = fields.transcript()  # an unusable transcript_path: a ValueError naming it and why
    opened = snapshot if snapshot is not None else _inventory(path, deadline)
    base = session_dir(path) / "subagents" / f"agent-{name}"
    log, meta = base.with_suffix(".jsonl"), _meta(base.with_suffix(".meta.json"))
    declared = _text(meta.get("model")) if meta is not None else ""
    if declared and declared.lower() != "inherit":
        return declared  # neither the log nor the session transcript, nor their errors, can change this
    launch = _text(meta.get("toolUseId")) if meta is not None else ""  # an inherited model is its launch call's
    opened.reader.search(launch)  # before any transcript is read, so every pass keeps the launch call's models
    logged = _present(log)
    ran = _newest_model(log, deadline, notes, opened) if logged else ""
    if ran or (logged or meta is not None) and declared.lower() != "inherit":  # no model and no call: unknown, Fable
        if not ran and notes is not None:
            notes.append(f"agent {name} declares no model and its log holds no call, so it is judged as Fable")
        return ran or FABLE
    if not _present(opened.main):
        raise ValueError(f"the session transcript of {str(path)!r} does not exist, so its subagents cannot be read")
    if meta is None:  # neither file: a peer session or a teammate
        return None
    return _inherited_model(opened, name, launch, deadline, notes)


def _inherited_model(opened: Snapshot, name: str, launch: str, deadline: float, notes: list[str] | None) -> str:
    """The model subagent ``name`` inherited from the call ``launch`` that launched it, searched in every transcript of
    the decision's ``opened`` snapshot (no id: no scan). One nobody can read is judged as Fable: fails closed."""
    files = [opened.main, *opened.subagent_files()] if launch else []
    found = _launch_model(files, launch, deadline, notes, opened) if launch else ""
    if not found and notes is not None:
        notes.append(f"the model agent {name} inherited from launch {launch!r} could not be read, "
                     "so it is judged as Fable")
    return found or FABLE


def _newest_model(path: Path, deadline: float, notes: list[str] | None = None,
                  snapshot: Snapshot | None = None) -> str:
    """The model of ``path``'s CHRONOLOGICALLY newest call ("" with none; one naming no model reads as Fable), chosen
    by ``newest``, from its ONE pass in the decision's ``snapshot``. An unreadable line refuses only when no named call
    follows it; an earlier one is noted."""
    kept = (snapshot.reader if snapshot is not None else Reader(deadline)).pass_of(path)
    if kept.fatal():  # EVERY diagnostic of the pass: the bad lines read before it too (``Pass.problems``)
        raise ValueError(kept.problems())
    last = kept.named[-1][1] if kept.named else 0
    if kept.bad_count and kept.first_bad[0] < last and notes is not None:  # EVERY bad line (``Pass.problems``)
        notes.append(f"{kept.problems()}: skipped, a readable call follows it")
    if kept.bad_count and kept.last_bad[0] > last:
        raise ValueError(f"{kept.last_bad[1]}, after the newest call that names a model (every undecodable line: "
                         f"{kept.problems()})")
    calls = [(at, number, model or ASSUMED_FABLE) for at, number, model in kept.named]
    return newest(calls, str(path), "call", lambda model: FABLE in model.lower(),
                  lambda model: ("1" if model == ASSUMED_FABLE else "0") + model) or ""  # a named model wins a tie


def refusal(tool_name: str, tool_input: object, transcript: object, now: float, env: Mapping[str, str],
            fits: FitCheck | None = None, snapshot: Snapshot | None = None,
            deadline: float | None = None, per_point: OnceFit | None = None) -> tuple[str | None, str]:
    """The gate's entry point, ``(refusal or None, warning)``: for ``RESUME_TOOL`` (any target) or a Fable launch, with
    the launch's run-fit ``fits``, ``snapshot``, ``deadline`` (hstack#4694) and ONE fit ``per_point`` (#5155)."""
    deadline = decision_deadline() if deadline is None else deadline
    if tool_name != RESUME_TOOL:  # its ONE snapshot: the caller's, else made inside fable_refusal's guard
        return fable_refusal(transcript, f"Fable {tool_name} launch", now, env, deadline, snapshot, fits, per_point)
    target = tool_input.get("to") if isinstance(tool_input, dict) else None
    notes: list[str] = []
    snapshot: Snapshot | None = None

    def warning(partial: bool = True) -> str:  # #4851: the skipped partial lines, unless fable_refusal names them
        notes.extend(snapshot.reader.partial_notes if partial and snapshot is not None else ())
        return f"{PREFIX}: WARNING: {RESUME_TOOL} to {target!r}: " + "; ".join(notes) if notes else ""

    try:
        fields = hook_input(transcript, target)  # the decision's ONE validation of the hook's fields
        if not fields.agent:  # a stated skip: no subagent of this session is resumed
            return None, f"{PREFIX}: WARNING: {RESUME_TOOL} to {target!r}: {SKIP}"
        snapshot = _inventory(fields.transcript(), deadline, now)  # the decision's ONE view, made inside the guard
        model = resumed_model(fields, target, deadline, notes, snapshot)
    except Exception as error:  # noqa: BLE001 -- fails CLOSED, as fable_refusal does
        return (f"{PREFIX}: {RESUME_TOOL} to {target!r} refused: whether it resumes a Fable subagent could not be "
                f"read ({type(error).__name__}: {error}). {HANDOFF}"), warning()
    if model == ASSUMED_FABLE:  # a call naming no model was judged as Fable: said on both verdicts (fde7815d6)
        notes.append(f"a call of {target} names no model, so it is judged as Fable")
    if model is None or FABLE not in model.lower():
        return None, warning()
    bad, more = fable_refusal(transcript, f"{RESUME_TOOL} resume of Fable subagent {target}", now, env, deadline,
                              snapshot)
    return bad, " ".join(part for part in (warning(False), more) if part)  # fable_refusal named the partial lines
