"""``loseit backup``."""

from __future__ import annotations

from datetime import date as _date
from pathlib import Path
from typing import Annotated, Any

import typer

from ._cli_app import app
from ._cli_backup_args import DEFAULT_BACKUP_ROOT, _parse_date_str, _parse_grain_kind
from ._cli_output import (
    OutputFormat,
    _emit_error,
    _emit_structured,
    _output_format,
)
from ._cli_session import open_client as _open_loseit
from ._logging import logger


def _format_grain_label(grain: Any) -> str:
    """Spec §3.1 row label for a :class:`~lose_it.backup.Grain` — e.g.
    ``2016/02.toon`` for month, ``2016/W07.toon`` for week, ``2016/02/15.toon``
    for day. Lives here (not on Grain itself) because it's pure
    presentation.
    """
    if grain.kind == "month":
        return f"{grain.start.year:04d}/{grain.start.month:02d}.toon"
    if grain.kind == "week":
        iso_year, iso_week, _wd = grain.start.isocalendar()
        return f"{iso_year:04d}/W{iso_week:02d}.toon"
    if grain.kind == "day":
        return f"{grain.start.year:04d}/{grain.start.month:02d}/{grain.start.day:02d}.toon"
    return f"{grain.start.isoformat()} ({grain.kind})"


@app.command()
def backup(
    ctx: typer.Context,
    root: Annotated[
        Path,
        typer.Option(
            "--root",
            envvar="LOSEIT_BACKUP_ROOT",
            help=(
                "Backup root directory. Default: "
                "~/.config/loseit/backup (override via $LOSEIT_BACKUP_ROOT). "
                "One grain file per calendar/ISO unit lives under here."
            ),
        ),
    ] = DEFAULT_BACKUP_ROOT,
    grain: Annotated[
        str,
        typer.Option(
            "--grain",
            help="Granularity of grain files. day|week|month (default month).",
        ),
    ] = "month",
    start: Annotated[
        str | None,
        typer.Option(
            "--start",
            help="First date to fetch (YYYY-MM-DD). Default: discover via probe (§5).",
        ),
    ] = None,
    end: Annotated[
        str | None,
        typer.Option(
            "--end",
            help="Last date to fetch (YYYY-MM-DD). Default: today.",
        ),
    ] = None,
    probe_from: Annotated[
        str,
        typer.Option(
            "--probe-from",
            help="Earliest date the start-date probe will consider (default 2015-01-01).",
        ),
    ] = "2015-01-01",
    sleep_seconds: Annotated[
        float,
        typer.Option(
            "--sleep-seconds",
            help="Seconds between per-day fetches (default 1.0).",
        ),
    ] = 1.0,
    resume: Annotated[
        bool,
        typer.Option(
            "--resume/--no-resume",
            help="Skip grain files already recorded on disk (default --resume).",
        ),
    ] = True,
    refresh_foods: Annotated[
        bool,
        typer.Option(
            "--refresh-foods/--no-refresh-foods",
            help="Re-fetch food descriptions even if cached locally (default off).",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Print the plan and exit. No RPCs sent.",
        ),
    ] = False,
    quiet_skips: Annotated[
        bool,
        typer.Option(
            "--quiet-skips",
            help="Collapse contiguous skip ranges to one line each (spec §3.1).",
        ),
    ] = False,
) -> None:
    """Walk the diary, fetch each grain, write one TOON file per grain (§3.1)."""
    from lose_it.backup import FetchStatus, GrainReport

    fmt = _output_format(ctx)
    grain_kind = _parse_grain_kind(grain)
    start_d = _parse_date_str(start, name="--start")
    end_d = _parse_date_str(end, name="--end")
    probe_from_d = _parse_date_str(probe_from, name="--probe-from") or _date(2015, 1, 1)

    logger.info(
        "cli.backup: root={r} grain={g} start={s} end={e} dry_run={dr} quiet_skips={q}",
        r=str(root),
        g=grain_kind,
        s=start,
        e=end,
        dr=dry_run,
        q=quiet_skips,
    )

    # Collect per-grain reports for the (post-loop) summary block. The
    # text-mode CLI also streams a line as each report arrives so the
    # user gets feedback during the run.
    reports: list[GrainReport] = []
    # State for --quiet-skips contiguous-range collapsing.
    skip_run_first: GrainReport | None = None
    skip_run_last: GrainReport | None = None
    skip_run_days_total = 0
    skip_run_entries_total = 0

    def _flush_skip_run() -> None:
        nonlocal skip_run_first, skip_run_last, skip_run_days_total, skip_run_entries_total
        if skip_run_first is None or skip_run_last is None:
            return
        if skip_run_first is skip_run_last:
            label = _format_grain_label(skip_run_first.grain)
            days = (skip_run_first.grain.end - skip_run_first.grain.start).days + 1
            typer.echo(
                f"skip      {label}   complete ({days} days, {skip_run_first.entries} entries)"
            )
        else:
            first_label = _format_grain_label(skip_run_first.grain)
            last_label = _format_grain_label(skip_run_last.grain)
            # Per the spec §3.1 example, count grains in the contiguous run.
            n_grains = sum(
                1
                for r in reports
                if r.status is FetchStatus.skip
                and r.grain.start >= skip_run_first.grain.start
                and r.grain.end <= skip_run_last.grain.end
            )
            typer.echo(
                f"skip      {first_label} .. {last_label}   "
                f"{n_grains} grains complete "
                f"({skip_run_days_total} days, {skip_run_entries_total} entries)"
            )
        skip_run_first = None
        skip_run_last = None
        skip_run_days_total = 0
        skip_run_entries_total = 0

    def _stream(report: GrainReport) -> None:
        """Per-grain progress callback — emits one line in text mode."""
        nonlocal skip_run_first, skip_run_last, skip_run_days_total, skip_run_entries_total
        reports.append(report)
        if fmt is not OutputFormat.text:
            return
        label = _format_grain_label(report.grain)
        days_in_grain = (report.grain.end - report.grain.start).days + 1
        if report.status is FetchStatus.skip:
            if quiet_skips:
                if skip_run_first is None:
                    skip_run_first = report
                skip_run_last = report
                skip_run_days_total += days_in_grain
                skip_run_entries_total += report.entries
                return
            typer.echo(
                f"skip      {label}   complete ({days_in_grain} days, {report.entries} entries)"
            )
            return
        # Non-skip status — flush any pending skip run first.
        if quiet_skips and skip_run_first is not None:
            _flush_skip_run()
        if report.status is FetchStatus.fetch:
            empty = "  (empty month)" if report.entries == 0 and grain_kind == "month" else ""
            typer.echo(
                f"fetch     {label}   {days_in_grain} days  "
                f"[######################]  {report.entries} entries{empty}"
            )
        elif report.status is FetchStatus.fallback:
            typer.echo(
                f"fallback  {label}   succeeded at sub-grain  "
                f"({days_in_grain} days, {report.entries} entries)"
            )

    with _open_loseit(ctx) as li:
        try:
            summary = li.backup(
                root=root,
                grain=grain_kind,
                start=start_d,
                end=end_d,
                probe_from=probe_from_d,
                resume=resume,
                refresh_foods=refresh_foods,
                sleep_seconds=sleep_seconds,
                dry_run=dry_run,
                progress=_stream,
            )
        except ValueError as exc:
            _emit_error(fmt, "backup_invalid", str(exc))
            raise typer.Exit(code=2) from exc

    # Flush any tail skip-run (only matters with --quiet-skips).
    if fmt is OutputFormat.text and quiet_skips:
        _flush_skip_run()

    if fmt is not OutputFormat.text:
        envelope: dict[str, Any] = {
            "action": "backup",
            "root": str(summary.root),
            "grain": grain_kind,
            "dry_run": dry_run,
            "months_total": summary.months_total,
            "months_skipped": summary.months_skipped,
            "months_partial": summary.months_partial,
            "months_fetched": summary.months_fetched,
            "months_fell_back": summary.months_fell_back,
            "days_fetched": summary.days_fetched,
            "days_with_entries": summary.days_with_entries,
            "new_foods_described": summary.new_foods_described,
            "foods_redescribed_today": summary.foods_redescribed_today,
            "archive_size_bytes": summary.archive_size_bytes,
            "grains": [
                {
                    "kind": r.grain.kind,
                    "start": r.grain.start.isoformat(),
                    "end": r.grain.end.isoformat(),
                    "status": r.status.value if hasattr(r.status, "value") else str(r.status),
                    "days_with_entries": r.days_with_entries,
                    "entries": r.entries,
                }
                for r in reports
            ],
        }
        _emit_structured(fmt, envelope)
        return

    # Text mode summary block (spec §3.1).
    typer.echo("")
    if dry_run:
        typer.echo("plan")
        typer.echo(
            f"  range:              {start or 'discovered'} -> "
            f"{end or 'today'}  ({summary.months_total} grains)"
        )
        typer.echo(f"  grain:              {grain_kind}")
        typer.echo(f"  already on disk:    {summary.months_skipped}  (skip)")
        typer.echo(f"  partial on disk:    {summary.months_partial}  (partial)")
        typer.echo(f"  no file yet:        {summary.months_fetched}  (fetch)")
        typer.echo(f"  root:               {summary.root}")
        typer.echo("no RPCs sent.")
        return

    typer.echo("summary")
    typer.echo(f"  months total:        {summary.months_total}")
    typer.echo(f"  months skipped:      {summary.months_skipped}")
    typer.echo(f"  months partial:      {summary.months_partial}")
    typer.echo(f"  months fetched:      {summary.months_fetched}")
    typer.echo(f"  months fell back:    {summary.months_fell_back}")
    typer.echo(f"  days fetched:        {summary.days_fetched}")
    typer.echo(f"  days with entries:   {summary.days_with_entries}")
    typer.echo(
        f"  unique foods:        {summary.new_foods_described} new, "
        f"{summary.foods_redescribed_today} re-described today"
    )
    typer.echo(f"  root:                {summary.root}")
