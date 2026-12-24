"""The command line's value types of ``claude_usage_burn.py``: each refuses a bad value by naming it."""

from __future__ import annotations

import argparse
import math
from datetime import UTC, datetime

from claude_usage_burn_calib import account_problem
from claude_usage_burn_model import PARIS


def account_name(text: str) -> str:
    problem = account_problem(text)
    if problem:
        raise argparse.ArgumentTypeError(problem)
    return text


def _parse_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from exc
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"must be finite, got {text!r}")
    return value


def positive_number(text: str) -> float:
    value = _parse_float(text)
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be > 0, got {text!r}")
    return value


def positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an integer: {text!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be > 0, got {text!r}")
    return value


def percent(text: str) -> float:
    value = _parse_float(text)
    if not 0 <= value <= 100:
        raise argparse.ArgumentTypeError(f"must be between 0 and 100, got {text!r}")
    return value


def budget_percent(text: str) -> float:
    value = percent(text)
    if value <= 0:
        raise argparse.ArgumentTypeError(f"budget must be > 0 %/h, got {text!r}")
    return value


def fraction(text: str) -> float:
    value = _parse_float(text)
    if not 0 < value <= 1:
        raise argparse.ArgumentTypeError(f"must be in (0, 1], got {text!r}")
    return value


def parse_instant(text: str) -> datetime:
    """An ISO instant as UTC; a naive value is read as Paris time (the operator's clock)."""
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an ISO instant: {text!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=PARIS)
    return parsed.astimezone(UTC)
