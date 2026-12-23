"""The Typer application every command group registers on."""

from __future__ import annotations

import typer

app = typer.Typer(
    name="loseit",
    help="Unofficial Lose It! food logger / diary CLI.",
    no_args_is_help=True,
    add_completion=False,
)
