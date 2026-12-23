"""Typer-based CLI for the Lose It! SDK.

A thin wrapper around :class:`lose_it.LoseIt`. Each subcommand:

1. Parses + CLI-validates flags (mutual exclusion, format choices).
2. Calls a single :class:`LoseIt` method that does all the orchestration
   (search → unsaved → log; diary fetch; describe-food fan-out; login flow).
3. Renders the result — either pretty text via the ``_print_*`` helpers
   or a structured envelope via ``model.to_dict()``.

Subcommands::

    loseit search "tortilla"                              List candidate foods
    loseit log "tortilla" --meal lunch --servings 1.0     Search + log
    loseit log "tortilla" --meal lunch --pick 2           Skip the interactive prompt
    loseit diary                                          Show today's diary
    loseit diary --date 2026-06-08                        Show another day's diary
    loseit describe-food <hex>                            Inspect a food's full profile
    loseit delete --meal lunch --pick 1                   Delete an entry by index
    loseit delete --meal lunch --pick 1 --yes             Skip the confirmation prompt
    loseit login                                          Import liauth from browser cookies
    loseit whoami                                         Print resolved config

Two global options are honored by every subcommand:

- ``--output text|json|toon`` (alias ``-o``) — emit either the default
  human-friendly text, a JSON document suitable for piping into ``jq``, or a
  `Token-Oriented Object Notation <https://toonformat.dev>`_ document, which
  carries the same data shape as JSON but uses ~40-60% fewer tokens — handy
  when piping results into an LLM.
- ``--dry-run`` (applies to ``log`` and ``delete`` only) — perform the read-only
  lookups, then print what *would* be logged / deleted without making the
  mutating RPC call.

All commands honor the ``LOSEIT_*`` env vars for configuration (see
``Config.from_env``) and read the JWT token from ``~/.config/loseit/token``
(or ``$LOSEIT_TOKEN`` if set).
"""

from __future__ import annotations

# Importing a command group registers its commands, so the order of these imports
# is the order of the commands in ``loseit --help``.
# isort: off
from ._cli_app import app
from ._cli_food import describe_food, diary, log, search
from ._cli_trash import delete, restore_trash
from ._cli_account import Browser, check_token, list_profiles, login, whoami
from ._cli_backup import backup
from ._cli_restore_backup import restore_backup
from ._cli_version import version
from ._cli_root import LogLevel

# isort: on
from ._cli_backup_args import DEFAULT_BACKUP_ROOT
from ._cli_output import OutputFormat
from ._cli_session import _open_loseit

__all__ = [
    "DEFAULT_BACKUP_ROOT",
    "Browser",
    "LogLevel",
    "OutputFormat",
    "_open_loseit",
    "app",
    "backup",
    "check_token",
    "delete",
    "describe_food",
    "diary",
    "list_profiles",
    "log",
    "login",
    "main",
    "restore_backup",
    "restore_trash",
    "search",
    "version",
    "whoami",
]


# ── Entrypoint ───────────────────────────────────────────────────────────────


def main() -> None:  # used by the `loseit` script entry point
    app()


if __name__ == "__main__":
    main()
