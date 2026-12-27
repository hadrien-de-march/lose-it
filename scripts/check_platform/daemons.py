"""``daemons`` section: each launchd unit the repository declares, graded by its own evidence (hstack#4408).

OPERATOR REQUEST 2026-11-15: the health of these units is on the board, in hstack too.
The trigger: a consumer's merge janitor failed every tick for two days and no board
row noticed. One row per unit of ``check_platform.daemons``; the section is read-only and never loads,
unloads, kicks or restarts a unit.

- ``kind: merge-janitor``: FAIL when the newest finished tick FAILED (its error line, the failure streak and
  when it started) or when the newest finished tick started more than 3 x ``interval_seconds`` ago.
- ``kind: unit``: FAIL on a nonzero ``launchctl print`` last exit code, or when the log's newest result line
  (``result_pattern``) says FAILED or FATAL. A run ended by signal N (``last terminating signal``, no exit line)
  reads as exit 128 + N; a stop by SIGTERM (143) of a unit that runs again now is a restart, not a failure.
  A unit that declares a ``detail_pattern`` leads a FAIL row's value with the newest line matching it since its
  last success (``daemon_logs.detail_since_success``): the CI janitor names the count-race pattern that redded it.

An unreadable log, an absent ``launchctl``, a unit that is not loaded or an answer that does not parse is
UNKNOWN (exit 2): a failed read is never green (operator rule 2026-11-15). No declared unit: one NA row.
"""

from __future__ import annotations

from datetime import timedelta

from check_platform import daemon_logs
from check_platform.config import Daemon
from check_platform.context import Context, expand, guarded
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "daemons"
PLACE = 10
NONE_ROW = "daemons"
ROW_PREFIX = "daemon/"
#: A merge janitor whose newest finished tick is older than this many intervals has stopped ticking.
STALE_INTERVALS = 3
JANITOR_TARGET = f"the newest merge-janitor tick succeeded and started within {STALE_INTERVALS} x its interval"
UNIT_TARGET = "launchctl's last exit code is 0 and the log's newest result line names no FAILED or FATAL"


def _ago(seconds: float) -> str:
    return f"{int(seconds // 60)} min ago" if seconds < 7200 else f"{seconds / 3600:.1f} h ago"


def _failed_janitor(ctx: Context, daemon: Daemon, finished: list[daemon_logs.Tick], truncated: bool) -> Row:
    streak = daemon_logs.failure_streak(finished)
    newest, first = streak[-1], streak[0]
    whole = truncated and len(streak) == len(finished)
    count = f"{'at least ' if whole else ''}{len(streak)} failed tick(s) in a row"
    value = (f"newest tick {ctx.when(newest.started)} FAILED: {newest.error}; {count} since "
             f"{ctx.when(first.started)}")
    return Row(ROW_PREFIX + daemon.label, SECTION, Status.FAIL, value[:VALUE_CHARS], JANITOR_TARGET,
               (daemon.log,), action=f"read the failed ticks in {daemon.log} and fix their cause: the janitor "
                                     "merges nothing while every tick fails")


def _deferred_janitor(ctx: Context, daemon: Daemon, finished: list[daemon_logs.Tick]) -> Row:
    streak = daemon_logs.deferred_streak(finished)
    value = (f"newest tick {ctx.when(streak[-1].started)} deferred ({streak[-1].deferred}); {len(streak)} deferred "
             f"tick(s) in a row since {ctx.when(streak[0].started)}")
    return Row(ROW_PREFIX + daemon.label, SECTION, Status.WARN, value[:VALUE_CHARS], JANITOR_TARGET, (daemon.log,),
               action=f"a spent GitHub bucket put work off until it resets: {daemon.log} says what still merged, "
                      "the gh callers rows say who spends it")


def _janitor_row(ctx: Context, daemon: Daemon) -> Row:
    path = expand(daemon.log, ctx.home)
    tail = daemon_logs.read_tail(path)
    finished = [tick for tick in daemon_logs.janitor_ticks(tail.lines, path) if tick.outcome is not None]
    if not finished:
        raise MeasureError(f"read {path}", "no finished merge-janitor tick (`=== ... merge-janitor tick ... ===` "
                                           "followed by `=== tick OK` or `merge-janitor-tick FAILED`) in its tail")
    newest = finished[-1]
    if newest.outcome == daemon_logs.FAILED:
        return _failed_janitor(ctx, daemon, finished, tail.truncated)
    interval = daemon.interval_seconds or 0
    age = (ctx.now - newest.started).total_seconds()
    seen = f"newest tick OK, started {ctx.when(newest.started)} ({_ago(age)})"
    if age > STALE_INTERVALS * interval:
        bound = timedelta(seconds=STALE_INTERVALS * interval)
        return Row(ROW_PREFIX + daemon.label, SECTION, Status.FAIL, f"{seen}: past {bound} "
                   f"({STALE_INTERVALS} x {interval} s), so it stopped ticking", JANITOR_TARGET, (daemon.log,),
                   action=f"read `launchctl print gui/<uid>/{daemon.label}` and the end of {daemon.log} for why "
                          "the janitor stopped, then reload it with its installer")
    if newest.deferred:
        return _deferred_janitor(ctx, daemon, finished)
    return Row(ROW_PREFIX + daemon.label, SECTION, Status.PASS, f"{seen}; interval {interval} s",
               JANITOR_TARGET, (daemon.log,))


def _unit_row(ctx: Context, daemon: Daemon) -> Row:
    last_exit, running = daemon_logs.launchctl_last_run(daemon.label)
    path = expand(daemon.log, ctx.home)
    lines = daemon_logs.read_tail(path).lines
    result = daemon_logs.newest_result(lines, daemon.result_pattern or "")
    exit_text = "never exited" if last_exit is None else f"last exit code {last_exit}"
    result_text = f"newest result: {result}" if result else f"no line of the log matches /{daemon.result_pattern}/"
    value = f"{exit_text}; {result_text}"[:VALUE_CHARS]
    evidence = (f"launchctl print gui/<uid>/{daemon.label}", daemon.log)
    restarted = last_exit == daemon_logs.STOPPED and running
    failed = (last_exit not in (None, 0) and not restarted) or bool(result and daemon_logs.FAILURE_WORD.search(result))
    if failed:
        detail = daemon_logs.detail_since_success(lines, daemon.result_pattern or "", daemon.detail_pattern) \
            if daemon.detail_pattern else None
        value = f"{detail}; {exit_text}; {result_text}"[:VALUE_CHARS] if detail else value
        return Row(ROW_PREFIX + daemon.label, SECTION, Status.FAIL, value, UNIT_TARGET, evidence,
                   action=f"read the end of {daemon.log} and fix what makes {daemon.label} fail")
    return Row(ROW_PREFIX + daemon.label, SECTION, Status.PASS, value, UNIT_TARGET, evidence)


def _rows(ctx: Context, daemon: Daemon) -> list[Row]:
    if daemon.kind == "merge-janitor":
        return guarded(ROW_PREFIX + daemon.label, SECTION, JANITOR_TARGET, lambda: _janitor_row(ctx, daemon))
    return guarded(ROW_PREFIX + daemon.label, SECTION, UNIT_TARGET, lambda: _unit_row(ctx, daemon))


def collect(ctx: Context) -> list[Row]:
    if not ctx.board.daemons:
        return [Row(NONE_ROW, SECTION, Status.NA, "check_platform.daemons declares no launchd unit", "no target")]
    return [row for daemon in ctx.board.daemons for row in _rows(ctx, daemon)]
