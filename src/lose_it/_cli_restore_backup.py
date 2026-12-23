"""``loseit restore-backup``."""

from __future__ import annotations

from datetime import timedelta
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


def _grain_file_rel(grain_path: Path, root: Path) -> str:
    """Relative path under ``root`` for stdout (e.g. ``2016/02.toon``)."""
    try:
        return str(grain_path.relative_to(root))
    except ValueError:
        return str(grain_path)


@app.command(name="restore-backup")
def restore_backup(
    ctx: typer.Context,
    root: Annotated[
        Path,
        typer.Option(
            "--root",
            envvar="LOSEIT_BACKUP_ROOT",
            help=(
                "Backup root directory. Default: same as `backup` "
                "(~/.config/loseit/backup, override via $LOSEIT_BACKUP_ROOT)."
            ),
        ),
    ] = DEFAULT_BACKUP_ROOT,
    grain: Annotated[
        str,
        typer.Option(
            "--grain",
            help="Grain layout to walk. day|week|month (default month).",
        ),
    ] = "month",
    start: Annotated[
        str | None,
        typer.Option(
            "--start",
            help="Earliest grain to restore (YYYY-MM-DD). Default: archive's earliest.",
        ),
    ] = None,
    end: Annotated[
        str | None,
        typer.Option(
            "--end",
            help="Latest grain to restore (YYYY-MM-DD). Default: archive's latest.",
        ),
    ] = None,
    skip_restore_on_nonempty_grain_time_ranges: Annotated[
        bool,
        typer.Option(
            "--skip-restore-on-nonempty-grain-time-ranges",
            help=(
                "Cheap mode (spec §7.2): skip any grain whose server "
                "diary has any entries. Default: off (safe-mode upsert)."
            ),
        ),
    ] = False,
    strict_account: Annotated[
        bool,
        typer.Option(
            "--strict-account/--no-strict-account",
            help=(
                "Refuse to restore from a grain file pinned to a different "
                "account. Default: on (spec §8)."
            ),
        ),
    ] = True,
    sleep_seconds: Annotated[
        float,
        typer.Option(
            "--sleep-seconds",
            help="Seconds between log calls (default 1.0).",
        ),
    ] = 1.0,
    upsert_window_minutes: Annotated[
        float,
        typer.Option(
            "--upsert-window-minutes",
            help="Safe-mode match-key fuzz window in minutes (default 10).",
        ),
    ] = 10.0,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Print the plan and exit. No log_food RPCs sent.",
        ),
    ] = False,
    quiet_skips: Annotated[
        bool,
        typer.Option(
            "--quiet-skips",
            help="Collapse contiguous skip ranges to one line each (cheap mode).",
        ),
    ] = False,
) -> None:
    """Walk grain files in ``root`` and replay missing entries to the server (§3.2)."""
    from lose_it.backup import CheapRestoreGrainReport, SafeRestoreGrainReport

    fmt = _output_format(ctx)
    grain_kind = _parse_grain_kind(grain)
    start_d = _parse_date_str(start, name="--start")
    end_d = _parse_date_str(end, name="--end")
    cheap_mode = skip_restore_on_nonempty_grain_time_ranges

    logger.info(
        "cli.restore_backup: root={r} grain={g} mode={m} dry_run={dr}",
        r=str(root),
        g=grain_kind,
        m="cheap" if cheap_mode else "safe",
        dr=dry_run,
    )

    cheap_reports: list[CheapRestoreGrainReport] = []
    safe_reports: list[SafeRestoreGrainReport] = []

    # --quiet-skips cheap-mode state.
    skip_run_first: CheapRestoreGrainReport | None = None
    skip_run_last: CheapRestoreGrainReport | None = None
    skip_run_days = 0
    skip_run_entries = 0

    def _flush_cheap_skip_run() -> None:
        nonlocal skip_run_first, skip_run_last, skip_run_days, skip_run_entries
        if skip_run_first is None or skip_run_last is None:
            return
        first_label = _grain_file_rel(skip_run_first.grain_path, root)
        last_label = _grain_file_rel(skip_run_last.grain_path, root)
        n_grains = sum(
            1
            for r in cheap_reports
            if r.status == "skip"
            and r.grain_path >= skip_run_first.grain_path
            and r.grain_path <= skip_run_last.grain_path
        )
        typer.echo(
            f"skip      {first_label} .. {last_label}   "
            f"{n_grains} grains complete ({skip_run_days} days scanned, "
            f"{skip_run_entries} entries on disk)"
        )
        skip_run_first = None
        skip_run_last = None
        skip_run_days = 0
        skip_run_entries = 0

    def _stream_cheap(report: CheapRestoreGrainReport) -> None:
        nonlocal skip_run_first, skip_run_last, skip_run_days, skip_run_entries
        cheap_reports.append(report)
        if fmt is not OutputFormat.text:
            return
        label = _grain_file_rel(report.grain_path, root)
        if report.status == "skip":
            if quiet_skips:
                if skip_run_first is None:
                    skip_run_first = report
                skip_run_last = report
                skip_run_days += report.days_scanned
                skip_run_entries += report.entries_in_grain
                return
            hit = report.hit_day.isoformat() if report.hit_day else "?"
            typer.echo(
                f"skip      {label}   {report.days_scanned} days scanned, "
                f"non-empty on {hit} -> skip"
            )
            return
        if quiet_skips and skip_run_first is not None:
            _flush_cheap_skip_run()
        verb = "would log" if dry_run else "to log"
        typer.echo(
            f"restore   {label}   {report.days_scanned} days scanned, all empty  "
            f"({report.entries_in_grain} entries {verb})"
        )

    def _stream_safe(report: SafeRestoreGrainReport) -> None:
        safe_reports.append(report)
        if fmt is not OutputFormat.text:
            return
        label = _grain_file_rel(report.grain_path, root)
        typer.echo(
            f"{label}   {report.days_with_entries} days with entries  [######################]"
        )
        logged_note = (
            f"   (logged {report.entries_logged} new entries)" if report.entries_logged > 0 else ""
        )
        typer.echo(
            f"                 present  {report.entries_present:>2}   "
            f"upsert  {report.days_upserted:>2}   empty  {report.days_empty:>2}"
            f"{logged_note}"
        )

    with _open_loseit(ctx) as li:
        user_id = li.config.user_id or ""
        if fmt is OutputFormat.text:
            typer.echo(f"account:              loseit user_id {user_id}")
            typer.echo(f"backup root:          {root}")
            typer.echo(f"grain:                {grain_kind}")
            if cheap_mode:
                typer.echo(
                    "mode:                 simple (skip grain on first non-empty day in range)"
                )
                typer.echo("")
                typer.echo("scanning server for existing data...")
            else:
                typer.echo("mode:                 safe (upsert by food_id + modified_at ± window)")
                typer.echo("")

        try:
            summary = li.restore_backup(
                root=root,
                grain=grain_kind,
                start=start_d,
                end=end_d,
                strict_account=strict_account,
                skip_restore_on_nonempty_grain_time_ranges=cheap_mode,
                upsert_window=timedelta(minutes=upsert_window_minutes),
                sleep_seconds=sleep_seconds,
                dry_run=dry_run,
                progress=_stream_cheap if cheap_mode else _stream_safe,
            )
        except ValueError as exc:
            _emit_error(fmt, "restore_invalid", str(exc))
            raise typer.Exit(code=2) from exc

    if fmt is OutputFormat.text and cheap_mode and quiet_skips:
        _flush_cheap_skip_run()

    if fmt is not OutputFormat.text:
        envelope: dict[str, Any] = {
            "action": "restore_backup",
            "mode": "cheap" if cheap_mode else "safe",
            "root": str(summary.root),
            "grain": grain_kind,
            "dry_run": dry_run,
            "grains_scanned": summary.grains_scanned,
            "grains_skipped": summary.grains_skipped,
            "grains_restored": summary.grains_restored,
            "entries_logged": summary.entries_logged,
            "days_scanned": summary.days_scanned,
            "days_fully_present": summary.days_fully_present,
            "days_upserted": summary.days_upserted,
            "entries_already_present": summary.entries_already_present,
        }
        if cheap_mode:
            envelope["grains"] = [
                {
                    "path": str(r.grain_path),
                    "status": r.status,
                    "days_scanned": r.days_scanned,
                    "hit_day": r.hit_day.isoformat() if r.hit_day else None,
                    "entries_in_grain": r.entries_in_grain,
                    "entries_logged": r.entries_logged,
                }
                for r in cheap_reports
            ]
        else:
            envelope["grains"] = [
                {
                    "path": str(r.grain_path),
                    "days_with_entries": r.days_with_entries,
                    "days_present": r.days_present,
                    "days_upserted": r.days_upserted,
                    "days_empty": r.days_empty,
                    "entries_present": r.entries_present,
                    "entries_logged": r.entries_logged,
                }
                for r in safe_reports
            ]
        _emit_structured(fmt, envelope)
        return

    # Text-mode summary block.
    typer.echo("")
    typer.echo("summary")
    typer.echo(f"  grains scanned:       {summary.grains_scanned}")
    if cheap_mode:
        typer.echo(f"  grains skipped:       {summary.grains_skipped}")
        typer.echo(f"  grains restored:      {summary.grains_restored}")
        if dry_run:
            typer.echo(
                f"  entries to log:       {sum(r.entries_in_grain for r in cheap_reports if r.status == 'restore')}"
            )
        else:
            typer.echo(f"  entries logged:       {summary.entries_logged}")
    else:
        typer.echo(f"  days scanned:         {summary.days_scanned}")
        typer.echo(f"  days fully present:   {summary.days_fully_present}")
        typer.echo(f"  days upserted:        {summary.days_upserted}")
        typer.echo(f"  entries already present: {summary.entries_already_present}")
        typer.echo(f"  entries logged:       {summary.entries_logged}")
    typer.echo(f"  root:                 {summary.root}")
