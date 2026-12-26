#!/usr/bin/env python3
"""Measure this Mac's Claude Code token burn against the operator's %/h budget.

OPERATOR DIRECTIVE 2026-10-21 (at most 0.5% of the weekly limit per hour)
needs a MEASURED burn, not a guessed one. Claude Code records no local reading
of the weekly percentage, so this tool does two things:

1. ``report`` / ``gauge`` sum every assistant ``message.usage`` found in the JSONL
   transcripts under ``~/.claude/projects`` (all projects, all sessions, main
   and subagent files) into an *effective-token* figure, per Paris-time hour.
2. ``calibrate`` turns the operator's own readings of the weekly percentage into
   an exchange rate (effective tokens per 1% weekly), so ``gauge`` can say
   ``X.XX %/h`` against the budget.

Facts the numbers depend on (measured 2026-10-22):

* One API message is written as SEVERAL transcript lines (one per content
  block) sharing ``message.id`` + ``requestId``; the input/cache fields repeat
  and ``output_tokens`` grows as the stream progresses. Lines are therefore
  merged per ``(message.id, requestId)`` taking the field-wise MAXIMUM, or the
  cache columns would be counted about twice.
* ``<synthetic>`` messages (API errors that never reached a model) carry no
  usage and are not calls.
* Each reading is stored with the short name of its account; tokens are converted only between two readings of
  one account in one week.
* The weekly limit is ACCOUNT-wide; this tool only sees THIS Mac. Usage from
  other machines, the web app or the API moves the weekly percentage without
  moving the transcripts, so every calibration is a lower bound on tokens per 1%.
* Claude Code records a limit object (``rateLimitType`` five_hour/seven_day,
  ``status``, ``resetsAt``) ONLY when a limit is hit. The latest one per type is
  reported; it is not a current percentage.

Commands: ``report`` (per hour, per model/project/role, per SESSION with its
subagents rolled up; ``--session`` drills into one session's main context and
every subagent), ``calibrate``, ``gauge`` (verdict on the AVERAGE %/h per active
session, N stated, against the per-session budget: the verdict is never a summed account %/h,
operator ruling 2026-10-22; plus each session's estimated %/h; ``--session``
scores that ONE session, subagents included, against the budget and names its
top consumers, so a session can steer by its
own target) and ``agent-budget`` (cheap poll of ONE subagent's transcript
against an effective-token ceiling, for budgeting spawned agents) and ``agents``
(each subagent of ONE session with the model and effort its launch set, ``default``
when unset, and its effective burn; hstack#4276) and ``audit`` (per session over a window, default today
since 00:00 Paris: main vs subagent burn, the main activity split with its mechanical share from the declared
classifier of ``claude_usage_burn_kinds``, launches by model and effort with the Haiku count, the cold-wake
records; hstack#4315). Every ``gauge`` also ends with an ``account`` line: the account %/h of this Mac's
transcripts and the hours of weekly limit left, by the server's own figure where a status line file holds one, else
by the last recorded reading at that rate, or ``unknown`` with neither.
``windows`` prints the ``sessions`` block of ``report --json`` for several windows ending at one instant (default 1 h
and 3 h) from one read of the transcripts.

Per-model weekly meters (hstack#4403): Fable has its OWN weekly limit, so ``gauge`` prints a ``fable meter`` line
beside the general figure (the session's, or the average per active session), graded against its own budget
(``--fable-budget-percent-per-hour``, default ``--budget-percent-per-hour``); ``gauge --json`` carries both and
``report`` adds the Fable effective tokens. ``calibrate --meter fable`` records Fable's own weekly-percent reading and
rollover instant in a separate state file, like Claude's own Fable gauge (% used of Fable's own weekly limit); only
while no Fable reading exists does the default fit (0.5 x the general fit, Fable's pool being up to 50 % of the weekly
limit) stand in, and the line says which it uses; with neither, it shows raw Fable effective tokens per hour, never a
percent; a ``fable runway`` line gives the hours the limit lasts against the hours to its reset
(declared families: ``claude_usage_burn_meter.METERS``).

Exit codes: 0 ok / UNDER budget, 1 OVER budget (``agent-budget``: at or over the
max), 2 the data cannot be read (unreadable root, no usage in the window,
unreadable or missing transcript, unreadable calibration file, unknown or ambiguous
``--session`` prefix), 3 UNCALIBRATED,
4 ``agent-budget`` WARN (at or above the warn fraction), 64 bad command line. Nothing is ever reported silently:
malformed lines, bad timestamps, bad usage values and merged duplicates are all
COUNTED in the ``scan:`` line.

Transcript CONTENT (prompts, tool output) is never printed; only counts,
session ids, project directory names and session / subagent NAMES. A session is
named, in order, by its transcript's ``custom-title`` then ``agent-name`` line,
the ``name`` in ``~/.claude/sessions/*.json`` (the cross-session peer name:
"Platform", "Execution", ...), then the auto-generated ``ai-title``, else
``<project-dir>/<uuid[:8]>``. A subagent is named by its ``.meta.json``
``description`` or ``agentType``, else its agent id. Names are truncated.

Calibration procedure: read the weekly percentage in Claude Code (``/usage``),
run ``claude_usage_burn.py calibrate --weekly-percent P`` at once, repeat an hour
or more later (more spread = less rounding noise), then ``gauge``. Or import the Claude desktop app's own
samples with ``calibrate --from-desktop-history`` (``desktop_org`` in the sources config names the org; one
transcript scan over the whole span). A reading
LOWER than the previous one is a week reset: a new segment starts and no rate is
computed across it.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from claude_usage_burn_agents import cmd_agents
from claude_usage_burn_args import (
    account_name,
    budget_percent,
    fraction,
    parse_instant,
    percent,
    positive_int,
    positive_number,
)
from claude_usage_burn_audit_cmd import cmd_audit
from claude_usage_burn_budget import parse_budget_args
from claude_usage_burn_budget_cmd import cmd_budget
from claude_usage_burn_cache import install_or_note as install_cache
from claude_usage_burn_cmds import cmd_agent_budget, cmd_calibrate, cmd_gauge, cmd_report
from claude_usage_burn_coldwake import add_threshold_argument
from claude_usage_burn_desktop import DEFAULT_DESKTOP_HISTORY
from claude_usage_burn_meter import METERS
from claude_usage_burn_model import (
    _DESCRIPTION,
    DEFAULT_BUDGET_PERCENT_PER_HOUR,
    DEFAULT_HOURS,
    DEFAULT_ROOT,
    DEFAULT_SESSIONS_DIR,
    DEFAULT_STATE_FILE,
    DEFAULT_WARN_FRACTION,
    EXIT_DATA,
    EXIT_USAGE,
    BurnError,
    Weights,
    parse_weights,
)
from claude_usage_burn_sources import DEFAULT_SOURCES_FILE
from claude_usage_burn_windows import add_hours_argument, cmd_windows

# The gauge's modules sit beside this entry point (split for the fleet size caps, hstack#3317).
sys.path.insert(0, str(Path(__file__).resolve().parent))



class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: error: {message}\n")
        raise SystemExit(EXIT_USAGE)


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--root", default=DEFAULT_ROOT, help="transcript root (default %(default)s)")
    p.add_argument(
        "--weights",
        type=parse_weights,
        default=Weights(),
        help="override effective-token weights, e.g. output=4,cache_read=0.08",
    )


def _names_and_now(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--sessions-dir",
        default=DEFAULT_SESSIONS_DIR,
        help="Claude Code session metadata (peer names) (default %(default)s)",
    )
    p.add_argument(
        "--now",
        type=parse_instant,
        default=None,
        help="reference instant instead of the clock (ISO; naive = Paris time)",
    )


def _add_report(sub: argparse._SubParsersAction[_Parser]) -> None:
    report = sub.add_parser("report", help="token burn per hour, per session, or one session")
    _common(report)
    _names_and_now(report)
    report.add_argument(
        "--hours",
        type=positive_number,
        default=None,
        help=f"window length (default {DEFAULT_HOURS:g}; with --session: the whole transcript)",
    )
    report.add_argument(
        "--session",
        default=None,
        help="drill into ONE session (uuid or unique prefix): main context + one row per subagent",
    )
    report.add_argument("--json", action="store_true", help="machine-readable output")


def _add_whose(calibrate: argparse.ArgumentParser) -> None:
    """Which weekly limit the reading is of: the account, and the general limit or one model family's."""
    calibrate.add_argument(
        "--account",
        type=account_name,
        default=None,
        help="short name of the account the reading is of, never an e-mail address (default: the login in use)",
    )
    calibrate.add_argument(
        "--meter",
        default=None,
        choices=sorted(METERS),
        help="record the reading of that model family's OWN weekly limit (own readings and rollover instants, kept "
        "in <state-file stem>-<meter>); default: the general weekly limit",
    )


def _add_calibrate(sub: argparse._SubParsersAction[_Parser]) -> None:
    calibrate = sub.add_parser("calibrate", help="record a weekly-percent reading")
    _common(calibrate)
    calibrate.add_argument(
        "--weekly-percent", type=percent, default=None, help="required without --from-desktop-history"
    )
    calibrate.add_argument(
        "--at",
        type=parse_instant,
        default=None,
        help="instant of the reading (ISO; naive = Paris time; default now)",
    )
    calibrate.add_argument(
        "--week-resets-at",
        type=parse_instant,
        default=None,
        help="when the weekly limit next resets, as the usage view shows it (ISO; naive = Paris time); "
        "a later reading starts a new calibration week",
    )
    calibrate.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    _add_whose(calibrate)
    calibrate.add_argument(
        "--from-desktop-history",
        action="store_true",
        help="import the Claude desktop app's weekly-percent samples of the sources config's 'desktop_org' as "
        "readings (one transcript scan; a drop in the percent is a rollover, never fitted across)",
    )
    calibrate.add_argument("--desktop-history", default=DEFAULT_DESKTOP_HISTORY, help="(default %(default)s)")
    calibrate.add_argument("--sources", default=DEFAULT_SOURCES_FILE, help="sources config (default %(default)s)")


def _add_gauge(sub: argparse._SubParsersAction[_Parser]) -> None:
    gauge = sub.add_parser("gauge", help="compare the recent burn with the %%/h budget")
    _common(gauge)
    _names_and_now(gauge)
    gauge.add_argument("--hours", type=positive_number, default=DEFAULT_HOURS)
    gauge.add_argument(
        "--budget-percent-per-hour", type=budget_percent, default=DEFAULT_BUDGET_PERCENT_PER_HOUR
    )
    gauge.add_argument(
        "--fable-budget-percent-per-hour",
        type=budget_percent,
        default=None,
        help="budget of the Fable weekly limit's own line (default: --budget-percent-per-hour)",
    )
    gauge.add_argument("--json", action="store_true", help="machine-readable general and per-meter figures")
    gauge.add_argument("--account-runway", action="store_true",
                       help="with --json, add the account line's runway as numbers (one more scan of the root)")
    gauge.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    gauge.add_argument(
        "--session",
        default=None,
        help="score ONE session (uuid or unique prefix), subagents included, against the budget",
    )
    add_threshold_argument(gauge)


def _add_agent_budget(sub: argparse._SubParsersAction[_Parser]) -> None:
    agent = sub.add_parser("agent-budget", help="poll ONE subagent's effective tokens against a ceiling")
    _common(agent)
    agent.add_argument("--session", required=True, help="parent session uuid (or unique prefix)")
    agent.add_argument("--agent", required=True, help="subagent id (the agent-<id>.jsonl file)")
    agent.add_argument("--max-effective", type=positive_number, required=True)
    agent.add_argument("--warn-fraction", type=fraction, default=DEFAULT_WARN_FRACTION)


def _add_agents(sub: argparse._SubParsersAction[_Parser]) -> None:
    agents = sub.add_parser("agents", help="each subagent of ONE session: launch model, effort and burn")
    _common(agents)
    agents.add_argument("--session", required=True, help="parent session uuid (or unique prefix)")


def _add_audit(sub: argparse._SubParsersAction[_Parser]) -> None:
    audit = sub.add_parser(
        "audit", help="per session over a window: main vs subagents, mechanical share, launches, cold wakes"
    )
    _common(audit)
    _names_and_now(audit)
    audit.add_argument("--since", type=parse_instant, default=None,
                       help="window start (ISO; naive = Paris time; default today 00:00 Paris)")
    audit.add_argument("--until", type=parse_instant, default=None, help="window end (default now)")
    audit.add_argument("--session", default=None, help="audit ONE session (uuid or unique prefix)")
    audit.add_argument("--top", type=positive_int, default=10, help="sessions shown, biggest first (default 10)")
    audit.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    add_threshold_argument(audit)


def _add_budget(sub: argparse._SubParsersAction[_Parser]) -> None:
    parse_budget_args(sub.add_parser("budget", help="%% of the weekly limit per hour, per account, repo and source"))


def _add_windows(sub: argparse._SubParsersAction[_Parser]) -> None:
    windows = sub.add_parser("windows", help="the sessions of report --json for several windows, from one read")
    _common(windows)
    _names_and_now(windows)
    add_hours_argument(windows)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="claude_usage_burn.py", description=_DESCRIPTION)
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    for add in (_add_report, _add_calibrate, _add_gauge, _add_agent_budget, _add_agents, _add_audit, _add_budget,
                _add_windows):
        add(sub)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    handlers = {
        "report": cmd_report,
        "calibrate": cmd_calibrate,
        "gauge": cmd_gauge,
        "agent-budget": cmd_agent_budget,
        "agents": cmd_agents,
        "audit": cmd_audit,
        "budget": cmd_budget,
        "windows": cmd_windows,
    }
    try:
        return handlers[args.command](args)
    except BurnError as exc:
        sys.stderr.write(f"claude_usage_burn: ERROR: {exc}\n")
        return EXIT_DATA


if __name__ == "__main__":
    installed = install_cache()  # the CLI only: a warm run decodes only what is new; a failure is one stderr note
    if installed is not None:
        installed.listings = {}  # one run is one snapshot: its scans share one listing of the transcripts
    raise SystemExit(main())
