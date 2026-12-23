"""Opening the :class:`LoseIt` client for a command."""

from __future__ import annotations

import typer

from .client import LoseIt
from .core._config import MissingConfigError


def _open_loseit(ctx: typer.Context | None = None) -> LoseIt:
    """Build a :class:`LoseIt` client from the layered sources.

    When called with a Typer context, any ``--user-id``/``--user-name``/…
    CLI flags stashed in ``ctx.obj["config_overrides"]`` are forwarded as
    the highest-priority config layer. Maps ``FileNotFoundError`` /
    :class:`MissingConfigError` to a coloured error + ``Exit(2)`` so the
    user gets actionable feedback instead of a Python traceback.
    """
    overrides: dict[str, object] = {}
    if ctx is not None and ctx.obj:
        overrides = ctx.obj.get("config_overrides") or {}
    try:
        return LoseIt.from_env(**overrides)
    except FileNotFoundError as e:
        typer.secho(f"❌ {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from e
    except MissingConfigError as e:
        typer.secho(f"❌ {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from e


def open_client(ctx: typer.Context) -> LoseIt:
    """Open the client through the name ``lose_it.cli._open_loseit``.

    Looked up at call time, so replacing that one name (as the tests do) reaches
    every command group and no command can open the real account instead. The
    groups import it as ``_open_loseit``.
    """
    from lose_it import cli

    return cli._open_loseit(ctx)
