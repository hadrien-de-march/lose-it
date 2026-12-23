"""The CLI is split by command group: what its callers rely on stays in ``lose_it.cli``.

No network and no auth: the client is never opened for real here.
"""

from __future__ import annotations

import subprocess
import sys
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import typer

# Entry point first: it is what fixes the order the groups register their commands in.
from lose_it import cli
from lose_it.client import LoseIt

COMMANDS = [
    "search",
    "log",
    "diary",
    "describe-food",
    "delete",
    "restore-trash",
    "login",
    "check-token",
    "list-profiles",
    "whoami",
    "backup",
    "restore-backup",
    "version",
]
PUBLIC_NAMES = [
    "DEFAULT_BACKUP_ROOT",
    "Browser",
    "LogLevel",
    "OutputFormat",
    "_open_loseit",
    "app",
    "main",
    *(name.replace("-", "_") for name in COMMANDS),
]
MODULES = ["cli", *sorted(p.stem for p in Path(cli.__file__).parent.glob("_cli_*.py"))]


def test_commands_keep_their_order() -> None:
    """``loseit --help`` lists the commands in registration order."""
    group: Any = typer.main.get_command(cli.app)
    assert list(group.commands) == COMMANDS


@pytest.mark.parametrize("name", PUBLIC_NAMES)
def test_name_stays_importable(name: str) -> None:
    assert hasattr(cli, name)


@pytest.mark.parametrize("group", ["account", "backup", "food", "restore_backup", "trash"])
def test_group_opens_the_client_through_the_replaceable_name(group: str) -> None:
    """A direct import would ignore a replaced ``lose_it.cli._open_loseit`` and open the real account."""
    session = import_module("lose_it._cli_session")
    assert import_module(f"lose_it._cli_{group}")._open_loseit is session.open_client


def test_open_client_forwards_the_account_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """The options given before the command decide which account a command group opens."""
    opened: list[dict[str, object]] = []
    client = object()

    def from_env(**overrides: object) -> object:
        opened.append(overrides)
        return client

    monkeypatch.setattr(LoseIt, "from_env", from_env)
    context: Any = SimpleNamespace(obj={"config_overrides": {"user_id": "test"}})
    assert import_module("lose_it._cli_session").open_client(context) is client
    assert opened == [{"user_id": "test"}]


@pytest.mark.parametrize("module", MODULES)
def test_module_imports_first_in_a_fresh_interpreter(module: str) -> None:
    """No import cycle, whichever module is imported first."""
    done = subprocess.run(
        [sys.executable, "-c", f"import lose_it.{module}"], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr


def test_python_dash_m_runs_the_cli() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "lose_it.cli", "version"], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("loseit ")
