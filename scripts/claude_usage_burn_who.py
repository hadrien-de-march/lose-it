"""Which account the weekly readings are about: the login in use on this machine, by its short name, and its rate.

The name comes from ``HSTACK_CLAUDE_ACCOUNT`` when set, else from Claude Code's own login record: the ``account_names``
map of the sources config (account id -> short name), else ``acct-<8 hex digits>``, the tag the plan-limit record uses
(``hstack.claude_plan_limit.account_tag``). An e-mail address is never read, stored or printed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

from claude_usage_burn_calib import account_problem, compute_calibration, load_readings
from claude_usage_burn_model import FITTED_TOKENS_PER_PERCENT, BurnError, Weights
from claude_usage_burn_report import _n
from claude_usage_burn_sources import DEFAULT_SOURCES_FILE, load_config

ACCOUNT_ENV = "HSTACK_CLAUDE_ACCOUNT"


def _login_record() -> dict[str, object]:
    """Claude Code's record of the login in use; empty when there is none. One that cannot be read is
    named, never taken for no login."""
    folder = os.environ.get("CLAUDE_CONFIG_DIR")
    path = (Path(folder) if folder else Path.home()) / ".claude.json"
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise BurnError(f"cannot read which Claude account is logged in from {path}: {type(exc).__name__}") from exc
    login = raw.get("oauthAccount") if isinstance(raw, dict) else None
    return login if isinstance(login, dict) else {}


def login_account(sources: str = DEFAULT_SOURCES_FILE) -> str | None:
    """The short name of the login in use, or None when this machine does not say."""
    named = os.environ.get(ACCOUNT_ENV)
    if named:
        if account_problem(named):
            raise BurnError(f"${ACCOUNT_ENV}: {account_problem(named)}")
        return named
    uuid = _login_record().get("accountUuid")
    return namer(sources)(uuid) if isinstance(uuid, str) and uuid else None


def namer(sources: str = DEFAULT_SOURCES_FILE) -> Callable[[str], str]:
    """The function that gives an account id its short name; the sources config is read once."""
    names = load_config(sources).account_names
    return lambda uuid: _short_name(uuid, names, sources)


def _short_name(uuid: str, names: Mapping[str, str], sources: str) -> str:
    name = names.get(uuid) or f"acct-{hashlib.sha256(uuid.encode()).hexdigest()[:8]}"
    if account_problem(name):
        raise BurnError(f"{sources}: 'account_names' holds a bad name: {account_problem(name)}")
    return name


def reading_account(args: argparse.Namespace) -> str:
    """The account a reading being recorded is about: ``--account``, else the login in use."""
    account: str | None = args.account or login_account(args.sources)
    if account is None:
        raise BurnError("which account is this reading about? No Claude login is recorded on this machine: give its "
                        "short name with --account NAME; nothing was recorded")
    return account


def desktop_account(args: argparse.Namespace, org: str) -> str:
    """The account of the desktop samples of ``org``: ``--account``, else the login in use when it is in that org."""
    if args.account is None and not os.environ.get(ACCOUNT_ENV) and _login_record().get("organizationUuid") != org:
        raise BurnError("the login in use is not in the 'desktop_org' of the sources config, so the samples are "
                        "another account's: give its short name with --account NAME; nothing was recorded")
    return reading_account(args)


def load_rate(args: argparse.Namespace, as_of: datetime) -> tuple[Path, float | None, str]:
    """(state file, effective tokens per 1% of the login's weekly limit, which conversion that is).

    Without a pair of readings of THIS login, the fit (hstack#3327, QTP #16184) stands in and says so. It is stated at
    the DEFAULT weights and never stands in under overridden ones, whose scale it does not describe.
    """
    state = Path(args.state_file).expanduser()
    account = login_account()
    calibration = compute_calibration(load_readings(state), args.weights, as_of, account)
    rate = calibration.tokens_per_percent
    if rate is not None:
        return state, rate, f"calibration {_n(rate)} per 1% ({calibration.source})"
    if args.weights == Weights():
        return state, FITTED_TOKENS_PER_PERCENT, (
            f"calibration FITTED {_n(FITTED_TOKENS_PER_PERCENT)} per 1% (the 2026-10-23 multi-source fit at "
            f"the default weights, NOT measured on account {account or 'not known'}; two readings of that account "
            "recorded with `calibrate` replace it)"
        )
    return state, None, ""
