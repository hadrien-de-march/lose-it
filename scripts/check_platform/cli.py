"""``scripts/check-platform``: the CLI. Read-only: it measures nothing new and changes nothing.

    scripts/check-platform                    # every section, human table
    scripts/check-platform --section shards   # one section (repeatable)
    scripts/check-platform --json             # one JSON document
    scripts/check-platform --offline          # caches only: no GitHub call
    scripts/check-platform --live             # also run the configured production fleet reader
    scripts/check-platform --archive          # also publish this run as an archived reading
    scripts/check-platform --kpi              # the KPI table from the archive alone: no GitHub call
    scripts/check-platform --open             # the archive's open rows by owner, oldest first (--owner NAME: one's)
    scripts/check-platform --evolution        # the counts of the last archived readings (--runs N: how many)
    scripts/check-platform --archive-tick     # the scheduled archiver: one guarded, archived full board, then
                                              # the programme-stall ping (one room post per stall)
    scripts/check-platform --print-schedule   # the launchd agent that runs --archive-tick every interval

The sections come from ``check_platform.sections.SECTIONS`` and from the ones the repository declares
(``check_platform.declared_sections``); this file names none.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import deploy_evidence_config
from deploy_evidence_config import EvidenceConfig

from check_platform import api_budget, archive, archive_changes, archive_readers, gate_starvation
from check_platform import gate_starvation_watch, gh_floor_stop, gh_throttle, kpi_config, kpi_schedule, live_reading
from check_platform import machine_watch, main_red_watch, open_rows_ping, programme_ping, session_review_watch
from check_platform import config as board_config
from check_platform.answer_cache import RUN_SAVE_GAP
from check_platform.api_ledger import run_order
from check_platform.context import CACHE_NAME, Context, GhReader, GhRunner, pinned_gh, state_dir
from check_platform.declared_sections import SectionError, board_registry
from check_platform.fail_rows import raised
from check_platform.gh_callers import declare_board_caller
from check_platform.machine_readings import Inputs
from check_platform.machine_disk_watch import board_tick as disk_tick
from check_platform.machine_share_watch import board_tick as share_tick
from check_platform.pool_queue_wait import ledger_of
from check_platform.render import board_payload, render_json, render_table
from check_platform.rows import BOARD_COMMAND, EXIT_UNKNOWN, MeasureError, Row, Status, exit_code, unknown_row
from check_platform.section_clock import SectionClock, SectionDeadline, deadline_row
from check_platform.sections import SECTIONS, Collector

#: The checkout this package sits in; ``scripts/check-platform`` passes the same one when the caller names none.
OWN_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PR_SAMPLE = 10


def known_sections() -> list[str] | None:
    """The names ``--section`` accepts. ``None``, any name, when the rendered config is unusable: the run then
    refuses in :func:`build_context`, naming the defect, instead of calling a declared section unknown."""
    try:
        return list(board_registry(SECTIONS, board_config.load().sections))
    except (board_config.BoardConfigError, SectionError):
        return None


def _parse_args(argv: list[str] | None, names: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="check-platform", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo-root", type=Path, default=OWN_REPO_ROOT)
    parser.add_argument("--section", action="append", choices=names, help="repeatable; default: all")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--offline", action="store_true", help="answer from the board's cache only")
    parser.add_argument("--live", action="store_true", help="also run the configured fleet reader (production)")
    parser.add_argument("--prs", type=int, help=f"merged PR heads the ci section samples (default {DEFAULT_PR_SAMPLE})")
    parser.add_argument("--archive", action="store_true", help="also publish this run as a completed archive reading")
    archive_readers.add_options(parser)
    parser.add_argument("--archive-tick", action="store_true", help="the scheduled archiver: a guarded full "
                        "board, archived, live once a day when kpi.live_from is set; exit 75 when deferred")
    parser.add_argument("--print-schedule", action="store_true", help="print the launchd agent of --archive-tick")
    args = parser.parse_args(argv)
    _refuse_mode_options(parser, args)
    args.prs = DEFAULT_PR_SAMPLE if args.prs is None else args.prs
    return args


def _refuse_mode_options(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Exit 2 on a board option a mode would silently ignore. ``--prs`` is ``None`` until the caller gives it, so its
    default value given explicitly is refused too."""
    modes = [*archive_readers.given(args), *(flag for flag, on in (
        ("--archive-tick", args.archive_tick), ("--print-schedule", args.print_schedule)) if on)]
    board_option = (args.archive or args.section or args.as_json or args.offline or args.live
                    or args.prs is not None)
    if len(modes) > 1 or (modes and board_option):
        parser.error(f"{' and '.join(modes)}: a mode takes no other mode and no --archive, --section, --json, "
                     "--offline, --live or --prs")
    archive_readers.refuse(parser, args, OWN_REPO_ROOT)


def collect_sections(ctx: Context, names: list[str], registry: dict[str, Collector] | None = None,
                     clock: SectionClock | None = None) -> dict[str, list[Row]]:
    """Run each section, timed and bounded by ``clock`` (hstack#6443); one that raises, returns nothing or runs past
    its deadline is ONE UNKNOWN row, never a crash, and the next section runs. The call ledger's own section runs
    last (``api_ledger.run_order``) and keeps its place in the answer."""
    registry = board_registry(SECTIONS, ctx.board.sections) if registry is None else registry
    clock = SectionClock(ctx.board.section_deadline_seconds) if clock is None else clock
    out: dict[str, list[Row]] = {}
    for name in run_order(names):
        try:
            with clock.section(name), api_budget.booked(ctx.gh, name):
                rows = registry[name](ctx)
            if not rows:
                raise RuntimeError(f"section {name} produced no row, so it proved nothing")
        except SectionDeadline as exc:
            rows = [deadline_row(name, exc)]
        except Exception as exc:  # noqa: BLE001 - reported loudly as an UNKNOWN row, never swallowed
            rows = [unknown_row(f"{name}_section", name, "the section runs", exc)]
        api_budget.note_rows(ctx.gh, name, rows)
        out[name] = rows
    shown = raised(ctx.board.fail_rows, live_reading.carried(ctx, {name: out[name] for name in names}))
    # Last: it compares every section's rows, as the board shows and archives them.
    return archive_changes.added(ctx, shown)


def not_ready(ctx: Context) -> str:
    """Why this run must not start, else ``""``: its answers could not be saved (founders' decision 2026-12-23,
    hstack#7309: a run that is not ready is not launched)."""
    try:
        ctx.gh.prepare()
    except (OSError, MeasureError) as exc:
        return f"check-platform: not started, its answers cannot be saved in {state_dir(ctx.board, ctx.home)}: {exc}"
    return ""


def save_answers(ctx: Context) -> bool:
    """Save the answers the run still holds back; ``False``, with the cause on stderr, when they cannot be saved."""
    try:
        ctx.gh.flush()
    except (OSError, MeasureError) as exc:
        print(f"check-platform: the answers of this run were NOT saved in {state_dir(ctx.board, ctx.home)}, so "
              f"the next run reads them again: {exc}", file=sys.stderr)
        return False
    return True


def measured(ctx: Context, names: list[str], clock: SectionClock) -> tuple[dict[str, list[Row]], bool]:
    """The sections, and whether the run's answers are saved: they are also saved when a signal ended the sections.

    A failed save costs the board no row, but it fails the run (founders' decision 2026-12-23, hstack#7309)."""
    try:
        with clock.on_signals():
            sections = collect_sections(ctx, names, clock=clock)
    finally:
        saved = save_answers(ctx)
    return sections, saved


def _pin_refusal(repo: str) -> str:
    """Freeze the ``gh`` account for this process; the refusal text when it cannot be resolved, else ``""``.

    ``~/.config/gh/hosts.yml`` is shared by every project on a host, so an
    un-pinned read answers as whichever account a peer made active. The scripts
    group's ``pin_gh_token`` resolves the repository owner's account and
    exports its token for every ``gh`` child, the reused helpers included.
    """
    try:
        from codex_own_pr._gh_account import GhAccountPinError, pin_gh_token  # noqa: PLC0415 - optional group
    except ModuleNotFoundError as exc:
        if exc.name not in ("codex_own_pr", "codex_own_pr._gh_account"):
            raise
        # The scripts group is not installed here: the deploy-evidence seam alone decides the account.
        return ""
    try:
        pin_gh_token("read the platform board", owner=repo.split("/", 1)[0])
    except GhAccountPinError as exc:
        return str(exc)
    return ""


def account_refusal(evidence: EvidenceConfig, *, offline: bool) -> str:
    """Why no live GitHub read may run, or ``""``.

    A rendered ``repo.github_login`` is pinned per child by the group's seam, and an offline run reads
    nothing; otherwise the owner's mapped account must resolve. The reader refuses EVERY live read on a
    non-empty answer, the reused helpers' included: never the ambient account.
    """
    return "" if offline or evidence.github_login else _pin_refusal(evidence.repo)


def report_failures(rows: list[Row]) -> None:
    """One stderr line per DANGER, FAIL or UNKNOWN row, with its proof and action: a run whose stdout is redirected
    still shows why it exits non-zero and what to do."""
    for row in rows:
        if row.status in (Status.DANGER, Status.FAIL, Status.UNKNOWN):
            proof = "".join(f" | proof: {item}" for item in row.evidence)
            print(f"check-platform: {row.status.value} {row.id}: {row.value}{proof} | ACTION: {row.action}",
                  file=sys.stderr)


def build_context(args: argparse.Namespace, now: datetime) -> Context:
    evidence = deploy_evidence_config.load()
    board = board_config.load()
    offline = bool(args.offline)
    cache = state_dir(board, Path.home()) / CACHE_NAME
    # One throttle-retry budget per board run, shared by the owner runners through the reader (hstack#6443).
    throttle = gh_throttle.ThrottleBudget()
    try:
        board_registry(SECTIONS, board.sections)
        budget = api_budget.CallBudget()  # every call is admitted against the run's ceilings before it is sent (a37)
    except (MeasureError, SectionError) as exc:  # a ceiling variable that is no positive integer, or declared
        # sections that do not fit the built-in ones: named at startup, exit 2
        raise board_config.BoardConfigError(str(exc)) from exc

    def uncount_refused() -> None:
        reader.calls -= 1  # the reader counted the call before its runner refused it

    stop = gh_floor_stop.FloorStop()  # once the quota floor refused one REST read, no further one starts
    runner = gh_floor_stop.stopping_runner(
        api_budget.budgeted_runner(gh_throttle.throttled_runner(pinned_gh(evidence.github_login), throttle),
                                   budget, on_refusal=uncount_refused), stop, on_stop=uncount_refused)
    reader = GhReader(cache, now, offline=offline, runner=runner, refusal=account_refusal(evidence, offline=offline),
                      save_gap=RUN_SAVE_GAP)
    gh_throttle.share(reader, throttle)
    gh_floor_stop.share(reader, stop)
    api_budget.share(reader, budget)
    return Context(repo_root=Path(args.repo_root).resolve(), now=now, gh=reader, evidence=evidence, board=board,
                   offline=offline, live=bool(args.live), pr_sample=int(args.prs))


def archive_run(ctx: Context, sections: dict[str, list[Row]]) -> str:
    """Publish this run as one completed reading; ``""`` or the named reason it could not be archived."""
    try:
        payload = {**board_payload(ctx, sections), "collector_sha": archive.collector_sha(ctx.repo_root)}
        folder = live_reading.place(archive.directory(state_dir(ctx.board, ctx.home)), payload,
                                    list(board_registry(SECTIONS, ctx.board.sections)))
        path = archive.write_archive(folder, payload, datetime.now(UTC))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"check-platform --archive: the run was NOT archived: {exc}"
    print(f"check-platform --archive: archived {path}", file=sys.stderr)
    return ""


def _machine_watches(evidence: EvidenceConfig, board: board_config.BoardConfig, repo_root: Path,
                     runner: GhRunner) -> tuple[int, int, int]:
    """The exits of the machine use watch (``machine_watch.py``), of the CI disk watch (``machine_disk_watch.py``)
    and of the machine share watch (``machine_share_watch.py``): offline, all read stored measures only."""
    folder, now = state_dir(board, Path.home()), datetime.now(UTC)
    reader = GhReader(folder / CACHE_NAME, now, offline=True, runner=runner)
    ctx = Context(repo_root=Path(repo_root).resolve(), now=now, gh=reader, evidence=evidence, board=board,
                  offline=True)
    stored = Inputs(ctx.repo_root, ctx.home, now, ctx.cost_dir)
    used = machine_watch.board_tick(folder, stored, board.room_listeners)
    return used, disk_tick(folder, stored, board.room_listeners), share_tick(folder, ctx, board.room_listeners)


def archive_tick(now: datetime, evidence: EvidenceConfig, board: board_config.BoardConfig,
                 settings: kpi_config.KpiSettings, runner: GhRunner) -> int:
    """The scheduled reading itself, live once a day where ``live_from`` is set; then, there only, the sections whose
    live reading failed once more."""
    folder, names = archive.directory(state_dir(board, Path.home())), list(board_registry(SECTIONS, board.sections))

    def live_run() -> Callable[[], int] | None:
        readings = archive.readings_of(folder, evidence.repo)
        due = live_reading.due(readings, settings.live_from, board.timezone, now, names)
        return (lambda: main(["--archive", "--live"])) if due else None

    def then() -> int:
        asked = settings.live_from is not None
        return live_reading.read_again(folder, evidence.repo, board.timezone, now, names, main) if asked else 0

    return kpi_schedule.locked_tick(
        folder, now, settings, board.timezone, account_refusal(evidence, offline=False),
        lambda: kpi_schedule.read_quota(runner), lambda: main(["--archive"]), names, live_run=live_run,
        then=then)


def tick_main(now: datetime, repo_root: Path) -> int:
    """``--archive-tick``: 0 when one reading was archived, 75 when deferred, 2 on a config or archive failure; then
    the programme-stall ping (``programme_ping.py``, row a4) and the starvation watch (``gate_starvation_watch.py``,
    row a31, and ``ci_fixed_runner_idle``), then the main-red watch (``main_red_watch.py``, row n3b), the watch
    on the audit of session reviews (``session_review_watch.py``) and the three machine watches
    (:func:`_machine_watches`, row a33), last the daily notice of new open rows (``open_rows_ping.py``), unless the
    archive deferred. The exit is the first FAILURE in that order; a deferral (75) of one never hides a failure of the
    next."""
    try:
        evidence, board, settings = deploy_evidence_config.load(), board_config.load(), kpi_config.load()
        runner = pinned_gh(evidence.github_login)
        code = archive_tick(now, evidence, board, settings, runner)
    except (deploy_evidence_config.EvidenceConfigError, board_config.BoardConfigError, OSError, ValueError,
            KeyError, TypeError) as exc:
        print(f"check-platform --archive-tick: FAILED: {exc}", file=sys.stderr)
        return EXIT_UNKNOWN
    if code == kpi_schedule.EXIT_DEFERRED:
        # A deferral (quiet window, quota floor, an account pin that does not resolve) holds for the ping too: it
        # must not call GitHub on credentials the archive just refused (hstack#6471).
        return code
    ping = programme_ping.board_tick(state_dir(board, Path.home()), datetime.now(UTC), Path(repo_root).resolve(),
                                     evidence.repo, evidence.branch, board.room_listeners, runner,
                                     dict(board.programme_ping_owners))
    watch = gate_starvation_watch.board_tick(state_dir(board, Path.home()), datetime.now(UTC), board.gate_starvation,
                                             board.room_listeners, Path.home(), gate_starvation.when_in(board.timezone),
                                             ledger_of(board, evidence.repo))
    red = main_red_watch.board_tick(state_dir(board, Path.home()), datetime.now(UTC), Path(repo_root).resolve(),
                                    evidence.repo, board.room_listeners, runner,
                                    gate_starvation.when_in(board.timezone))
    audit = session_review_watch.board_tick(state_dir(board, Path.home()), datetime.now(UTC), evidence.repo, board,
                                            Path(repo_root))
    machines = _machine_watches(evidence, board, repo_root, runner)
    told = open_rows_ping.board_tick(state_dir(board, Path.home()), datetime.now(UTC), evidence.repo, board)
    for watched in (ping, watch, red, audit, *machines, told):
        code = programme_ping.after_archive(code, watched)
    return code


def print_schedule_main(repo_root: Path) -> int:
    """``--print-schedule``: the launchd agent's plist on stdout, for the operator to install. It creates the archive
    directory: launchd opens the agent's log there before the first tick could."""
    try:
        board, settings = board_config.load(), kpi_config.load()
    except board_config.BoardConfigError as exc:
        print(f"check-platform --print-schedule: the rendered config is unusable: {exc}", file=sys.stderr)
        return EXIT_UNKNOWN
    try:
        # The gh that records each call in the call ledger comes first; its folder holds nothing else (hstack#6506).
        shim = Path(repo_root).resolve() / ".safety-hooks" / "gh-only"
        environment = {"PATH": f"{shim}:{kpi_schedule.tick_path(sys.executable, tuple(sys.version_info))}",
                       "GH_CONFIG_DIR": kpi_schedule.daemon_gh_config(Path(repo_root).resolve()),
                       **kpi_schedule.checkout_environment(board.consumers, os.environ)}
    except kpi_schedule.ScheduleError as exc:
        print(f"check-platform --print-schedule: refused: {exc}", file=sys.stderr)
        return EXIT_UNKNOWN
    archive_dir = archive.directory(state_dir(board, Path.home()))
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"check-platform --print-schedule: refused: the agent's log directory {archive_dir} cannot be created: "
              f"{exc}", file=sys.stderr)
        return EXIT_UNKNOWN
    sys.stdout.write(kpi_schedule.schedule_plist(
        kpi_schedule.schedule_label(settings, board.state_dir_env), Path(repo_root).resolve() / BOARD_COMMAND,
        archive_dir, settings.interval_minutes, environment).decode())
    return 0


def _mode_main(args: argparse.Namespace) -> int | None:
    """The exit code of an archive mode (``archive_readers.py``, ``--archive-tick``, ``--print-schedule``), else
    ``None``."""
    if args.archive_tick:
        return tick_main(datetime.now(UTC), args.repo_root)
    if args.print_schedule:
        return print_schedule_main(args.repo_root)
    return archive_readers.main(args, datetime.now(UTC))


def main(argv: list[str] | None = None) -> int:
    # A bulk reader (hstack#3983): its gh children meet the 30 % REST quota floor, not the default 10 %, so one
    # run cannot spend the reserve a merge gate or a CI scaler needs. A class the caller already set wins.
    os.environ.setdefault("HSTACK_GH_CLASS", "bulk")
    # The board's gh calls carry its own caller name, so its host_gh_callers row can show them without grading
    # them (hstack#5396). A caller name the parent already set wins, as for the class.
    declare_board_caller(os.environ)
    args = _parse_args(argv, known_sections())
    mode = _mode_main(args)
    if mode is not None:
        return mode
    try:
        ctx = build_context(args, datetime.now(UTC))
    except (deploy_evidence_config.EvidenceConfigError, board_config.BoardConfigError) as exc:
        print(f"check-platform: cannot start, the rendered config is unusable: {exc}", file=sys.stderr)
        return EXIT_UNKNOWN
    refusal = not_ready(ctx)
    if refusal:
        print(refusal, file=sys.stderr)
        return EXIT_UNKNOWN
    clock = SectionClock(ctx.board.section_deadline_seconds)
    # A repeated --section runs once: a second run would spend its GitHub calls again.
    names = list(dict.fromkeys(args.section or board_registry(SECTIONS, ctx.board.sections)))
    sections, saved = measured(ctx, names, clock)
    print(clock.summary(), file=sys.stderr)
    every = [row for rows in sections.values() for row in rows]
    print(render_json(ctx, sections) if args.as_json else render_table(ctx, sections))
    report_failures(every)
    refusal = archive_run(ctx, sections) if args.archive else ""
    if refusal:
        print(refusal, file=sys.stderr)
    if refusal or not saved:
        return exit_code(every) or EXIT_UNKNOWN
    return exit_code(every)


if __name__ == "__main__":
    raise SystemExit(main())
