"""Sign-in and identity: ``login``, ``check-token``, ``list-profiles``, ``whoami``."""

from __future__ import annotations

import enum
import webbrowser
from pathlib import Path
from typing import Annotated

import typer

from ._cli_app import app
from ._cli_output import (
    OutputFormat,
    _emit_structured,
    _output_format,
)
from ._cli_session import open_client as _open_loseit
from ._logging import logger
from .client import LoseIt
from .core._settings import DEFAULT_CONFIG_FILE
from .core.auth import DEFAULT_TOKEN_FILE

# Lose It! signin URL — surfaced when login fails so the user can re-auth.
_SIGNIN_URL = "https://www.loseit.com/"


class Browser(enum.StrEnum):
    """Browsers we can import the ``liauth`` cookie from.

    CLI-only — Lose It! itself doesn't care which browser sourced the
    cookie; this enum exists so ``--browser`` shows a typed choice list
    in ``--help``.
    """

    chrome = "chrome"
    brave = "brave"


def _open_in_browser(url: str, browser: str) -> bool:
    """Open ``url`` in the named browser; fall back to the system default."""
    import shutil
    import subprocess
    import sys

    if sys.platform == "darwin":
        app_name = {"chrome": "Google Chrome", "brave": "Brave Browser"}.get(browser)
        if app_name:
            try:
                subprocess.run(["open", "-a", app_name, url], check=True)
                return True
            except (subprocess.CalledProcessError, FileNotFoundError):
                pass
    elif shutil.which(browser):
        try:
            subprocess.Popen([browser, url])
            return True
        except OSError:
            pass
    return webbrowser.open(url)


@app.command()
def login(
    ctx: typer.Context,
    browser: Annotated[
        Browser,
        typer.Option(
            "--browser",
            "-b",
            help="Which browser to read the liauth cookie from.",
        ),
    ] = Browser.chrome,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            "-p",
            help=(
                "Read only this browser profile directory (e.g. 'Default' or "
                "'Profile 2') instead of scanning every profile. Targets the "
                "right account and, on macOS, avoids one Keychain prompt per profile."
            ),
        ),
    ] = None,
    token_file: Annotated[
        Path,
        typer.Option(
            "--token-file",
            help="Where to write the imported JWT.",
            envvar="LOSEIT_TOKEN_FILE",
        ),
    ] = DEFAULT_TOKEN_FILE,
    config_file: Annotated[
        Path,
        typer.Option(
            "--write-config-to",
            help="Where to write the resolved YAML config.",
            envvar="LOSEIT_CONFIG_FILE",
        ),
    ] = DEFAULT_CONFIG_FILE,
    user_name_override: Annotated[
        str | None,
        typer.Option(
            "--user-name",
            help="Override the loseit.com username instead of prompting / sniffing cookies.",
        ),
    ] = None,
    write_config: Annotated[
        bool,
        typer.Option(
            "--write-config/--no-write-config",
            help=(
                "After importing the JWT, populate the YAML config file with the "
                "resolved user_id (JWT `sub`), user_name (from JWT/cookies/prompt), "
                "and hours_from_gmt (from the OS timezone). Default: on."
            ),
        ),
    ] = True,
    open_signin: Annotated[
        bool,
        typer.Option(
            "--open/--no-open",
            help="If the cookie is missing/expired, open the Lose It! signin page.",
        ),
    ] = True,
) -> None:
    """Import the liauth JWT *and* populate the YAML config so the CLI is ready to use.

    Assuming you're already logged into loseit.com in the chosen browser,
    this command:

    1. Extracts the ``liauth`` cookie and writes it to ``token_file``.
    2. Sanity-checks the JWT's ``exp`` claim.
    3. Derives ``user_id`` from the JWT ``sub`` claim, looks for a
       ``user_name`` in either the JWT payload or the browser's other
       loseit.com cookies, and computes ``hours_from_gmt`` from the
       system timezone (DST-aware).
    4. Writes those values to the YAML config file (default
       ``~/.config/loseit/config.yaml``) so subsequent commands don't
       need any ``LOSEIT_*`` env vars.

    Pass ``--user-name`` to skip the username sniff/prompt. Pass
    ``--no-write-config`` to import only the token.
    """
    fmt = _output_format(ctx)
    logger.info(
        "cli.login: browser={b} profile={p} token_file={tf} config_file={cf} write_config={wc}",
        b=browser.value,
        p=profile,
        tf=str(token_file),
        cf=str(config_file),
        wc=write_config,
    )

    # Only prompt for a username when running interactively (text mode).
    # In json/toon mode an unresolvable username surfaces as a partial result.
    def _prompt_for_username() -> str | None:
        try:
            return typer.prompt("Lose It! username (the email you sign in with)")
        except (typer.Abort, EOFError):
            return None

    result = LoseIt.login_from_browser(
        browser.value,
        profile=profile,
        token_file=token_file,
        config_file=config_file,
        user_name=user_name_override,
        write_config=write_config,
        prompt_for_username=_prompt_for_username if fmt is OutputFormat.text else None,
    )

    if fmt is not OutputFormat.text:
        _emit_structured(fmt, result.to_dict())
        if result.status != "ok":
            raise typer.Exit(code=1)
        return

    # ── Text rendering ──────────────────────────────────────────────────
    if result.status != "ok":
        typer.secho(f"❌ {result.message}", fg=typer.colors.RED, err=True)
        if result.exp_iso is not None:
            typer.echo(f"   JWT exp: {result.exp_iso}", err=True)
        opened = _open_in_browser(_SIGNIN_URL, browser.value) if open_signin else False
        if opened:
            typer.echo(f"   Opened {_SIGNIN_URL} in {browser.value.title()}.", err=True)
        else:
            typer.echo(f"   Sign in here: {_SIGNIN_URL}", err=True)
        typer.echo(f"   Then re-run: loseit login --browser {browser.value}", err=True)
        raise typer.Exit(code=1)

    typer.secho(
        f"✅ Imported liauth from {browser.value.title()} → {token_file}",
        fg=typer.colors.GREEN,
    )
    if result.exp_iso is not None:
        typer.echo(f"   JWT exp: {result.exp_iso}")
    if result.config_file:
        typer.secho(f"✅ Wrote config → {result.config_file}", fg=typer.colors.GREEN)
        for k, v in (result.config_values or {}).items():
            typer.echo(f"   {k:14}: {v}")
    elif write_config:
        # `--write-config` requested but no values resolved — typically because
        # the username couldn't be sniffed and the user didn't fill the prompt.
        typer.secho(
            "⚠️  Skipped writing config: could not resolve user_name "
            "non-interactively. Pass --user-name or run in text mode.",
            fg=typer.colors.YELLOW,
            err=True,
        )


@app.command("check-token")
def check_token(
    ctx: typer.Context,
    token_file: Annotated[
        Path,
        typer.Option(
            "--token-file",
            help="Where the JWT lives on disk.",
            envvar="LOSEIT_TOKEN_FILE",
        ),
    ] = DEFAULT_TOKEN_FILE,
) -> None:
    """Probe the stored ``liauth`` token for local validity (no Keychain prompt).

    Decodes the JWT ``exp`` claim and reports one of:

    \b
    - ``valid``      — token exists and hasn't expired
    - ``expired``    — token exists but ``exp`` is past
    - ``missing``    — no token on disk (and no ``LOSEIT_TOKEN`` env)
    - ``unreadable`` — token present but its JWT payload won't decode

    Exits ``0`` only when status is ``valid``. Intended for scripts and
    agents that want to short-circuit a re-login dance — if this returns
    ``valid``, no need to ask the user which browser profile to source
    a fresh cookie from.
    """
    fmt = _output_format(ctx)
    logger.info("cli.check-token: token_file={tf}", tf=str(token_file))
    result = LoseIt.check_token(token_file=token_file)

    if fmt is not OutputFormat.text:
        _emit_structured(fmt, result.to_dict())
        if result.status != "valid":
            raise typer.Exit(code=1)
        return

    if result.status == "valid":
        typer.secho(
            f"✅ Token at {token_file} is valid.",
            fg=typer.colors.GREEN,
        )
        if result.exp_iso is not None:
            secs = result.seconds_until_expiry or 0
            days = secs // 86400
            typer.echo(f"   JWT exp: {result.exp_iso}  (in ~{days} day(s))")
        return

    if result.status == "missing":
        typer.secho(f"❌ No token at {token_file}.", fg=typer.colors.RED, err=True)
        typer.echo("   Run: loseit login --browser chrome", err=True)
    elif result.status == "expired":
        typer.secho(
            f"❌ Token at {token_file} is expired.",
            fg=typer.colors.RED,
            err=True,
        )
        if result.exp_iso is not None:
            typer.echo(f"   JWT exp: {result.exp_iso}", err=True)
        typer.echo("   Run: loseit login --browser chrome", err=True)
    else:  # unreadable
        typer.secho(
            f"❌ Token at {token_file} is present but won't decode.",
            fg=typer.colors.RED,
            err=True,
        )
        typer.echo("   Run: loseit login --browser chrome", err=True)
    raise typer.Exit(code=1)


@app.command("list-profiles")
def list_profiles(
    ctx: typer.Context,
    browser: Annotated[
        Browser,
        typer.Option(
            "--browser",
            "-b",
            help="Which browser's profile directory to enumerate.",
        ),
    ] = Browser.chrome,
) -> None:
    """List the browser's profile directories (no cookie decryption).

    Walks the per-OS user-data root for the chosen browser and reports
    each profile that has a ``Cookies`` file on disk. Friendly names are
    parsed from the browser's plain-JSON ``Local State`` file when
    available.

    \b
    **Does not** decrypt the cookie store, so no macOS Keychain prompt is
    triggered. Use this to show the user which profiles exist *before*
    asking them to pass ``--profile <directory>`` to ``loseit login``.
    """
    fmt = _output_format(ctx)
    logger.info("cli.list-profiles: browser={b}", b=browser.value)
    profiles = LoseIt.list_browser_profiles(browser.value)

    if fmt is not OutputFormat.text:
        _emit_structured(
            fmt,
            {
                "action": "list-profiles",
                "browser": browser.value,
                "count": len(profiles),
                "profiles": profiles,
            },
        )
        return

    if not profiles:
        typer.secho(
            f"  No {browser.value.title()} profiles with a cookie store found.",
            fg=typer.colors.YELLOW,
        )
        typer.echo(
            f"  (Is {browser.value.title()} installed and have you signed in at least once?)",
            err=True,
        )
        return

    typer.echo(f"\n{browser.value.title()} profiles (use --profile <Directory>):")
    typer.echo(f"  {'Directory':20} {'Friendly Name'}")
    typer.echo(f"  {'─' * 20} {'─' * 30}")
    for p in profiles:
        directory = (p.get("directory") or "")[:20]
        name = p.get("name") or "—"
        typer.echo(f"  {directory:20} {name}")


@app.command()
def whoami(ctx: typer.Context) -> None:
    """Print the resolved client configuration."""
    fmt = _output_format(ctx)
    logger.info("cli.whoami: output={o}", o=fmt.value)
    with _open_loseit(ctx) as li:
        cfg = li.whoami()
    if fmt is not OutputFormat.text:
        _emit_structured(
            fmt,
            {
                "user_id": cfg.user_id,
                "user_name": cfg.user_name,
                "hours_from_gmt": cfg.hours_from_gmt,
                "policy_hash": cfg.policy_hash,
                "strong_name": cfg.strong_name,
            },
        )
    else:
        typer.echo(f"user_id        : {cfg.user_id}")
        typer.echo(f"user_name      : {cfg.user_name}")
        typer.echo(f"hours_from_gmt : {cfg.hours_from_gmt}")
        typer.echo(f"policy_hash    : {cfg.policy_hash}")
        typer.echo(f"strong_name    : {cfg.strong_name}")
