"""Global options, read before every subcommand."""

from __future__ import annotations

import enum
from pathlib import Path
from typing import Annotated

import typer

from ._cli_app import app
from ._cli_output import (
    OutputFormat,
)
from ._cli_version import _version_callback
from ._logging import configure as _configure_logging
from ._logging import logger


class LogLevel(enum.StrEnum):
    """Verbosity levels accepted by ``--log-level``.

    ``trace`` is the loudest: every GWT-RPC request and response — full
    headers, cookies, and bodies — is dumped to the sink. Use it to
    reverse-engineer the API or to capture a session for offline replay.
    """

    trace = "trace"
    debug = "debug"
    info = "info"
    success = "success"
    warning = "warning"
    error = "error"
    critical = "critical"


@app.callback()
def _root(
    ctx: typer.Context,
    version_flag: Annotated[
        bool,
        typer.Option(
            "--version",
            help="Show version, repo URL, license, and disclaimer; then exit.",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
    output: Annotated[
        OutputFormat,
        typer.Option(
            "--output",
            "-o",
            help="Output format. `text` (default) is human-friendly; "
            "`json` emits a script-friendly JSON document on stdout; "
            "`toon` emits the same data as Token-Oriented Object Notation, "
            "a compact JSON-equivalent that uses ~40-60% fewer LLM tokens.",
        ),
    ] = OutputFormat.text,
    config_file: Annotated[
        Path | None,
        typer.Option(
            "--config-file",
            help=(
                "Path to the YAML config file. Default: "
                "~/.config/loseit/config.yaml. Also overridable via "
                "LOSEIT_CONFIG_FILE."
            ),
        ),
    ] = None,
    user_id: Annotated[
        str | None,
        typer.Option(
            "--user-id",
            help='Override LOSEIT_USER_ID / YAML "user_id".',
        ),
    ] = None,
    user_name: Annotated[
        str | None,
        typer.Option(
            "--user-name",
            help='Override LOSEIT_USER_NAME / YAML "user_name".',
        ),
    ] = None,
    hours_from_gmt: Annotated[
        int | None,
        typer.Option(
            "--hours-from-gmt",
            help='Override LOSEIT_HOURS_FROM_GMT / YAML "hours_from_gmt".',
        ),
    ] = None,
    policy_hash: Annotated[
        str | None,
        typer.Option(
            "--policy-hash",
            help='Override LOSEIT_POLICY_HASH / YAML "policy_hash".',
        ),
    ] = None,
    strong_name: Annotated[
        str | None,
        typer.Option(
            "--strong-name",
            help='Override LOSEIT_STRONG_NAME / YAML "strong_name".',
        ),
    ] = None,
    log_level: Annotated[
        LogLevel | None,
        typer.Option(
            "--log-level",
            help=(
                "Verbosity for logs emitted on stderr. Default: muted. "
                "`trace` dumps every GWT-RPC request + response, including "
                "headers, cookies, and full payloads — useful for mapping "
                "the API surface. `debug` keeps one-liners per call; `info` "
                "logs high-level CLI events only."
            ),
            envvar="LOSEIT_LOG_LEVEL",
        ),
    ] = None,
    log_file: Annotated[
        Path | None,
        typer.Option(
            "--log-file",
            help=(
                "Write a full TRACE-level log of the session to this file. "
                "Captures every request and response payload regardless of "
                "the console --log-level — designed for offline analysis "
                "and reverse-engineering."
            ),
            envvar="LOSEIT_LOG_FILE",
        ),
    ] = None,
    log_headers: Annotated[
        bool,
        typer.Option(
            "--log-headers/--no-log-headers",
            help=(
                "Include the request/response header + cookie sections in "
                "TRACE-level HTTP dumps. Off by default to save space — the "
                "JWT cookie alone is ~600 bytes per call. Turn on when "
                "investigating a header-/cookie-specific issue."
            ),
            envvar="LOSEIT_LOG_HEADERS",
        ),
    ] = False,
) -> None:
    """Set up the per-invocation context.

    The global config flags here form the highest-priority layer
    (CLI > env > YAML > defaults). Only flags the user explicitly passes
    are forwarded to ``Config.from_env`` so that unset flags do not shadow
    lower-priority sources.
    """
    _configure_logging(
        level=log_level.value if log_level is not None else None,
        log_file=log_file,
        log_headers=log_headers,
    )
    if log_level is not None or log_file is not None:
        logger.debug(
            "cli invoked: command={cmd!r} log_level={lvl} log_file={lf}",
            cmd=ctx.invoked_subcommand,
            lvl=log_level.value if log_level else None,
            lf=str(log_file) if log_file else None,
        )
    ctx.ensure_object(dict)
    ctx.obj["output"] = output
    ctx.obj["config_overrides"] = {
        "config_file": config_file,
        "user_id": user_id,
        "user_name": user_name,
        "hours_from_gmt": hours_from_gmt,
        "policy_hash": policy_hash,
        "strong_name": strong_name,
    }
