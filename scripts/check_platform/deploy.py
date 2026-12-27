"""Section ``deploy``: can a deploy (or a release) be proven on one SHA within the Phase 0 budget?

Target: ``deploy_evidence.phase0_budget_seconds`` (the fleet's directive is
600 s: "deploy should always be able to happen in less than 10mn"). The
duration is read from the sealed attestation ledger the evidence gate writes
(``scripts/deploy_evidence_gate.py`` through ``deploy_evidence_attest.py``),
never guessed: until a check has been SATISFIED on this host the row is
UNMEASURED. A repository without that gate script writes no ledger, so there the
row is NA (hstack#8562).

The fleet row runs ``check_platform.fleet_command`` ONLY under ``--live``,
because such a reader reaches production. A consumer that configures none (the
default) has no fleet to compare, and the row is NA.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from check_platform.context import Context, guarded, parse_instant, run_command
from check_platform.quality import COMMAND as QUALITY_COMMAND
from check_platform.quality import read as read_quality
from check_platform.rows import BOARD_COMMAND, MeasureError, Row, Status
from check_platform.run_links import link_note, links
from check_platform.windows import rule_active

SECTION = "deploy"
PLACE = 10
LEDGER_NAME = "attestations.jsonl"
SATISFIED = "SATISFIED"
GATE = Path("scripts") / "deploy_evidence_gate.py"
GATE_COMMAND = f"python3 {GATE} --sha <sha>"
REPORT_COMMAND = "python3 scripts/deploy_evidence_attest.py --report"
PHASE0_ROW = "deploy_phase0_duration"
WINDOW_ROW = "deploy_fast_platform_window"
GREEN_ROW = "deploy_green_quality_sha"
FLEET_ROW = "deploy_fleet_agree"
TARGET_WINDOW = "base .hstack.yaml fast_platform: true"
TARGET_GREEN = "a first-parent branch SHA whose exact-SHA quality is already green, so Phase 0 reuses it"
TARGET_FLEET = "the configured fleet reader exits 0 (every running unit on one revision)"
FLEET_TIMEOUT_SECONDS = 300.0
STDERR_CHARS = 300
Record = dict[str, object]


def target_phase0(ctx: Context) -> str:
    return f"the newest SATISFIED evidence check took <= {ctx.evidence.phase0_budget_seconds} s (Phase 0 budget)"


def _sealed_records(path: Path) -> tuple[list[Record], int]:
    """``(records whose seal verifies, how many lines do not)``; the seal is the group's own."""
    import deploy_evidence_attest as attest  # lazy: the ledger's own writer, reused for its seal

    try:
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError as exc:
        raise MeasureError(f"read {path}", str(exc)) from exc
    sealed: list[Record] = []
    for line in lines:
        try:
            record: object = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("sha256") == attest.seal(record):
            sealed.append(record)
    return sealed, len(lines) - len(sealed)


def _finished(record: Record) -> datetime:
    check = record.get("check")
    if not isinstance(check, dict):
        raise MeasureError(REPORT_COMMAND, f"the sealed record for {record.get('sha')} has no `check` block")
    return parse_instant(str(check["finished_at"]))


def _phase0_row(ctx: Context) -> Row:
    path, target = ctx.evidence_dir / LEDGER_NAME, target_phase0(ctx)
    if not path.exists() and not (ctx.repo_root / GATE).is_file():
        return Row(PHASE0_ROW, SECTION, Status.NA, f"no {GATE} here: no deploy waits for an evidence check", target)
    if not path.exists():
        return Row(PHASE0_ROW, SECTION, Status.UNMEASURED, f"no attestation ledger at {path}", target, (str(path),),
                   f"nothing to read until an evidence check runs on this host: `{GATE_COMMAND}` writes it")
    sealed, broken = _sealed_records(path)
    if broken:
        return Row(PHASE0_ROW, SECTION, Status.FAIL, f"{broken} ledger line(s) with a broken seal or no JSON",
                   target, (str(path),), f"`{REPORT_COMMAND}` names each one; an edited record proves nothing")
    proven = sorted((record for record in sealed if record.get("verdict") == SATISFIED), key=_finished)
    if not proven:
        return Row(PHASE0_ROW, SECTION, Status.UNMEASURED,
                   f"{len(sealed)} check(s) recorded, none {SATISFIED}", target, (str(path),),
                   f"`{REPORT_COMMAND}` lists them; rerun this board after the next `{GATE_COMMAND}`")
    return _graded_phase0(ctx, proven[-1], len(proven), len(sealed), path)


def _graded_phase0(ctx: Context, newest: Record, proven: int, recorded: int, path: Path) -> Row:
    check = newest["check"]
    seconds = float(str(check["duration_seconds"])) if isinstance(check, dict) else float("nan")
    value = f"{seconds:.0f}s on {str(newest.get('sha'))[:9]}, finished {ctx.when(_finished(newest))}"
    evidence = (str(path), f"{proven} {SATISFIED} of {recorded} recorded check(s)")
    if seconds <= ctx.evidence.phase0_budget_seconds:
        return Row(PHASE0_ROW, SECTION, Status.PASS, value, target_phase0(ctx), evidence)
    preparation = "" if ctx.evidence.fast_platform else "set fast_platform: true in the base .hstack.yaml through a PR and "
    return Row(PHASE0_ROW, SECTION, Status.FAIL, value, target_phase0(ctx), evidence,
               f"`{REPORT_COMMAND}` shows what that check waited on; {preparation}"
               f"target a SHA `{BOARD_COMMAND} --section deploy` names as already green")


def _window_row(ctx: Context) -> Row:
    if rule_active(ctx):
        return Row(WINDOW_ROW, SECTION, Status.PASS, "fast platform rule ON (.hstack.yaml)",
                   TARGET_WINDOW, ("deploy_evidence_config.json: fast_platform=true",))
    return Row(WINDOW_ROW, SECTION, Status.NA, "fast platform rule OFF (base .hstack.yaml)",
               TARGET_WINDOW, ("Timed window variables are ignored.",))


def _green_row(ctx: Context) -> Row:
    reading = read_quality(ctx)
    exact = reading.exact
    if exact is None:
        # Not FAIL: Phase 0 dispatches the quality-only run itself and waits for it INSIDE the budget.
        return Row(GREEN_ROW, SECTION, Status.WARN,
                   f"none of the newest {reading.examined} first-parent commit(s) has a green exact-SHA quality "
                   "run; the next evidence check must dispatch one and wait for it inside the budget",
                   TARGET_GREEN, (f"tip {reading.tip[:9]}",),
                   f"bank it before the deploy is due: `{QUALITY_COMMAND} --sha {reading.tip}`")
    value = (f"{exact.sha[:9]}: {exact.commits_behind} first-parent commit(s) behind tip {reading.tip[:9]}, "
             f"committed {exact.age_minutes(ctx.now.timestamp())} min ago{link_note(exact.run_url)}")
    return Row(GREEN_ROW, SECTION, Status.PASS, value, TARGET_GREEN, links(exact.run_url))


def _fleet_row(ctx: Context) -> Row:
    command = list(ctx.board.fleet_command)
    if not command:
        return Row(FLEET_ROW, SECTION, Status.NA,
                   "no fleet reader is configured (`check_platform.fleet_command` in .hstack.yaml)", TARGET_FLEET)
    shown = " ".join(command)
    if not ctx.live:
        return Row(FLEET_ROW, SECTION, Status.NA, f"not measured: `{shown}` reaches production, pass --live",
                   TARGET_FLEET)
    if ctx.offline:
        raise MeasureError(f"{BOARD_COMMAND} --offline --live", "the fleet read is live; drop --offline")
    proc = run_command(command, cwd=ctx.repo_root, timeout=FLEET_TIMEOUT_SECONDS)
    headline = (proc.stdout.strip().splitlines() or [proc.stderr.strip()[-200:] or "no output"])[0]
    if proc.returncode == 0:
        return Row(FLEET_ROW, SECTION, Status.PASS, headline, TARGET_FLEET, (shown,))
    stderr = proc.stderr.strip()[-STDERR_CHARS:]
    evidence = (shown, f"stderr: {stderr}") if stderr else (shown,)
    return Row(FLEET_ROW, SECTION, Status.FAIL, f"exit {proc.returncode}: {headline}", TARGET_FLEET, evidence,
               f"read what `{shown}` printed (its stderr is quoted above when it wrote any): fix a reader error "
               "first; when it names units on different revisions, redeploy the ones behind")


def collect(ctx: Context) -> list[Row]:
    return [
        *guarded(PHASE0_ROW, SECTION, target_phase0(ctx), lambda: _phase0_row(ctx)),
        *guarded(WINDOW_ROW, SECTION, TARGET_WINDOW, lambda: _window_row(ctx)),
        *guarded(GREEN_ROW, SECTION, TARGET_GREEN, lambda: _green_row(ctx)),
        *guarded(FLEET_ROW, SECTION, TARGET_FLEET, lambda: _fleet_row(ctx)),
    ]
