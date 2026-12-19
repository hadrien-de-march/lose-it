#!/usr/bin/env python3
"""One instant usage reading for Codex, Claude and Grok: ``ai_usage.py now``.

Each provider is read directly (Codex ``codex app-server``, Grok ``grok agent stdio``, Claude's statusline
snapshot or local tokens), in parallel, with no SSH sweep. The burn is reported PER ACTIVE SESSION with N, CI runs
apart, and broken down per session: one committed %/h each, recalibrated on every run (``ai_usage_share``).
``--json`` and ``now_reading()`` return exactly the rows the tables show (``ai_usage_reading``); ``--where``
filters them. Missing evidence is UNKNOWN, never zero.
"""

from __future__ import annotations

import argparse
import functools
import io
import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

import ai_usage_claude
import ai_usage_codex
import ai_usage_grok
import ai_usage_history
import ai_usage_ledger
import ai_usage_share
from ai_usage_common import SCALE_MAX, SCALE_MIN, Options, history_path, unknown_row
from ai_usage_reading import reading, render, select
from claude_usage_burn_model import BurnError, parse_weights, utf8_display

PROVIDERS = {"codex": ai_usage_codex.read, "claude": ai_usage_claude.read, "grok": ai_usage_grok.read}


def _one(name: str, options: Options) -> list[dict]:
    try:
        return PROVIDERS[name](options)
    except Exception as exc:  # noqa: BLE001  one provider's crash must not hide the others; it becomes an UNKNOWN row
        return [unknown_row(name, "-", time.time(), f"{type(exc).__name__}: {exc}")]


def dedupe(rows: list[dict]) -> list[dict]:
    """Two homes of one account give the same window twice: keep the newest reading of each."""
    newest: dict[tuple, dict] = {}
    for row in rows:
        failed = row["kind"] == "unknown"
        key = (row["provider"], row["account"], row["window"], failed, row["note"] if failed else "")
        if key not in newest or row["at"] > newest[key]["at"]:
            newest[key] = row
    return list(newest.values())


def homes_of(rows: list[dict]) -> dict[tuple[str, str], list[str]]:
    """Every local home that answered for an account, so the share burn reads all of that account's transcripts."""
    homes: dict[tuple[str, str], set[str]] = {}
    for row in rows:
        if row.get("home"):
            homes.setdefault((row["provider"], row["account"]), set()).add(row["home"])
    return {key: sorted(value) for key, value in homes.items()}


def read_all(now: float | None = None, options: Options | None = None, history_file: str | None = None,
             budget: float = 0.35, record: bool = True) -> list[dict]:
    """Every provider's rows with burn rates from the history; appends the readable readings when ``record``.

    ``now`` only stamps providers that cannot read a clock themselves; each server reading carries its own time.
    """
    options = options or Options()
    with ThreadPoolExecutor(max_workers=len(options.providers)) as pool:
        raw = [row for part in pool.map(lambda p: _one(p, options), options.providers) for row in part]
    rows, path = dedupe(raw), history_path(history_file)
    ai_usage_history.apply(rows, ai_usage_history.load(path), budget)
    reviews = functools.partial(ai_usage_ledger.ledger_events, options)  # Agent Review CI (hstack#3436)
    ai_usage_share.apply(rows, homes_of(raw), path.parent, time.time() if now is None else now, reviews)
    if record:
        ai_usage_history.append(path, rows)
    return rows


def positive(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be finite and positive")
    return parsed


def tokens_per_percent(value: str) -> float:
    """``--claude-tokens-per-percent`` validated where it enters: finite, between SCALE_MIN and SCALE_MAX."""
    parsed = positive(value)
    if not SCALE_MIN <= parsed <= SCALE_MAX:
        raise argparse.ArgumentTypeError(f"must be between {SCALE_MIN:g} and {SCALE_MAX:g} tokens per weekly % (real "
                                         "fits are millions; drop it to use the repo fit)")
    return parsed


def weights_text(text: str) -> str:
    """``--claude-weights`` validated where it enters, by ``parse_weights`` (finite, 0 or >= MIN_WEIGHT)."""
    if text:
        parse_weights(text)
    return text


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    now = result.add_subparsers(dest="command", required=True).add_parser("now", help="read every provider now")
    now.add_argument("--json", action="store_true", help="exactly the rows the tables show, as JSON")
    now.add_argument("--where", action="append", default=[], metavar="FIELD=VALUE",
                     help="keep only the reading rows matching every FIELD=VALUE (e.g. level=session, provider=codex)")
    now.add_argument("--tz", help="IANA zone for times (default: the local zone)")
    now.add_argument("--budget", type=positive, default=0.35, help="%%/h to compare upper bounds with")
    now.add_argument("--history", help="readings history file (env HSTACK_AI_USAGE_HISTORY)")
    now.add_argument("--no-record", action="store_true", help="do not append this reading to the history")
    now.add_argument("--providers", default="codex,claude,grok", help="comma-separated subset")
    now.add_argument("--timeout", type=positive, default=20.0)
    now.add_argument("--codex-sources", default=Options.codex_sources)
    now.add_argument("--grok-sources", default=Options.grok_sources)
    now.add_argument("--claude-statusline-file", help="JSON written by a Claude Code statusLine command")
    now.add_argument("--claude-account", default="claude")
    now.add_argument("--claude-tokens-per-percent", type=tokens_per_percent,
                     help="calibration; absent = the live fit from a fresh weekly reading when one is usable, "
                          "else the repo fit (default weights only)")
    now.add_argument("--claude-weights", default="", type=weights_text,
                     help="e.g. input=1,cache_write=1,cache_read=0.0135,output=5")
    return result


def options_of(args: argparse.Namespace) -> Options:
    names = tuple(n for n in args.providers.split(",") if n)
    unknown = [n for n in names if n not in PROVIDERS]
    if unknown or not names:
        raise BurnError(f"--providers: unknown {unknown or 'empty list'}; choose from {sorted(PROVIDERS)}")
    extra = dict(claude_statusline=args.claude_statusline_file) if args.claude_statusline_file else {}
    return Options(timeout=args.timeout, codex_sources=args.codex_sources, grok_sources=args.grok_sources,
                   claude_account=args.claude_account, claude_tokens_per_percent=args.claude_tokens_per_percent,
                   claude_weights=args.claude_weights, providers=names, **extra)


def now_reading(options: Options | None = None, history_file: str | None = None, budget: float = 0.35,
                record: bool = True, where: tuple[str, ...] = ()) -> list[dict]:
    """The API: exactly the reading `now` shows, one flat row per provider account and per session, filtered."""
    return select(reading(read_all(options=options, history_file=history_file, budget=budget, record=record),
                          budget), list(where))


def main(argv: list[str] | None = None) -> int:
    escape_unencodable()
    try:
        args = parser().parse_args(argv)
        zone = ZoneInfo(args.tz) if args.tz else None
        rows = read_all(options=options_of(args), history_file=args.history, budget=args.budget,
                        record=not args.no_record)
        table = reading(rows, args.budget)
        shown = select(table, args.where)
    except (BurnError, OSError, ValueError, KeyError) as exc:
        print(utf8_display(f"ai_usage: INCOMPLETE / UNKNOWN: {type(exc).__name__}: {exc}"), file=sys.stderr)
        return 2
    text = None if args.json else render(shown, zone, args.budget, weekly_read_rows=table)
    print(json.dumps(shown, indent=2) if text is None else utf8_display(text))
    return report_failures(rows)


def escape_unencodable() -> None:
    """stdout and stderr keep their encoding and ESCAPE any character it cannot encode (a path under ``/tmp/café``
    on an ASCII stream), so output never fails to encode."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


def report_failures(rows: list[dict]) -> int:
    """Name every unreadable or partial row on stderr, so a redirected table or JSON still leaves the reason."""
    failed = [r for r in rows if r["kind"] == "unknown" or r.get("incomplete")]
    for row in failed:
        status = "UNKNOWN" if row["kind"] == "unknown" else "INCOMPLETE"
        print(utf8_display(f"ai_usage: {row['provider']} {row['account']}: {status}: {row['note']}"), file=sys.stderr)
    # A WARNING names each cause once (one line per cause; a statusline slot and the weekly selection can name the
    # same malformed reset); the exit is unchanged.
    warnings = dict.fromkeys((row["provider"], row["account"], line) for row in rows
                             for line in str(row.get("warning") or "").split("\n") if line)
    for provider, account, line in warnings:
        print(utf8_display(f"ai_usage: {provider} {account}: WARNING: {line}"), file=sys.stderr)
    return 2 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
