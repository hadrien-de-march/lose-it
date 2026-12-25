"""Output formats and the rendering helpers the command groups share."""

from __future__ import annotations

import enum
import json
from typing import Any

import toon_format
import typer

from .core._config import MEAL_NAMES
from .core.account_db import DayEntry
from .core.food_search import AppFood
from .models import DailyGoals, FoodLogEntry, FoodSearchResult


class OutputFormat(enum.StrEnum):
    """How to render a command's result.

    Genuinely CLI-only: the SDK returns model objects, the CLI decides
    whether to render them as human-friendly text, JSON, or TOON.
    """

    text = "text"
    json = "json"
    toon = "toon"


def _output_format(ctx: typer.Context) -> OutputFormat:
    """Pull the resolved --output from the Typer context."""
    return ctx.obj.get("output", OutputFormat.text) if ctx.obj else OutputFormat.text


def _emit_json(data: Any) -> None:
    """Print ``data`` as a pretty-printed JSON document on stdout."""
    typer.echo(json.dumps(data, indent=2, default=_jsonable))


def _emit_toon(data: Any) -> None:
    """Print ``data`` as a TOON document on stdout.

    Goes through ``json.dumps`` / ``json.loads`` first so the same dataclass
    coercion (and string-keying of int dict keys) that ``--output json`` uses
    applies here too — TOON sees the same canonicalized payload, just rendered
    in fewer tokens.
    """
    canonical = json.loads(json.dumps(data, default=_jsonable))
    typer.echo(toon_format.encode(canonical))


def _emit_structured(fmt: OutputFormat, data: Any) -> None:
    """Dispatch to the right structured-output emitter for ``fmt``.

    ``fmt`` comes first so the ``data`` argument can be a large multi-line
    dict literal at the call site without the format parameter dangling on
    the end. Callers should already have gated this with
    ``fmt is not OutputFormat.text``.
    """
    if fmt is OutputFormat.toon:
        _emit_toon(data)
    else:
        _emit_json(data)


def _jsonable(obj: Any) -> Any:
    """Coerce dataclass-like objects to plain dicts for ``json.dumps``."""
    if hasattr(obj, "__dataclass_fields__"):
        return {k: getattr(obj, k) for k in obj.__dataclass_fields__}
    raise TypeError(f"Unserializable type {type(obj).__name__}")


def _emit_error(fmt: OutputFormat, code: str, message: str, **context: Any) -> None:
    """Emit a structured error envelope (json/toon) or a coloured red line (text).

    Used at the CLI boundary to turn validation failures into the
    ``{"error": code, ...}`` shape today's tests pin.
    """
    if fmt is not OutputFormat.text:
        payload: dict[str, Any] = {"error": code, "message": message}
        payload.update(context)
        _emit_structured(fmt, payload)
    else:
        typer.secho(f"❌ {message}", fg=typer.colors.RED, err=True)


def _print_search_results(results: list[FoodSearchResult] | list[AppFood]) -> None:
    """Render the search-results table for ``--output text``."""
    if not results:
        typer.echo("  No results.")
        return
    typer.echo(f"\n{'#':>3}  {'Food':50} {'Brand':20} {'Food ID'}")
    typer.echo(f"{'─' * 3}  {'─' * 50} {'─' * 20} {'─' * 11}")
    for i, f in enumerate(results[:15]):
        name = (f.name or "")[:50]
        brand = (f.brand or "")[:20]
        food_id_short = f"{f.food_id[:10]}…" if f.food_id else ""
        typer.echo(f"{i + 1:>3}  {name:50} {brand:20} {food_id_short}")


def _portion_text(e: FoodLogEntry) -> str:
    """What the user logged, in the unit they logged it in.

    ``servings`` is the canonical serving count, which reads as a portion the
    user never chose whenever their unit is smaller than the food's stored
    serving — 2 tbsp of a 4-g-per-serving powder arrives as ``servings=3.0``
    and used to print as "3 tablespoon". Prefer the wire's quantity-in-unit;
    fall back to the serving count (labelled as servings, not as the measure
    unit) only when the field is absent.
    """
    if e.qty_in_unit is not None:
        return f"{e.qty_in_unit:g} {e.food_measure_unit or 'serving'}"
    return f"{e.servings:g} serving" + ("" if e.servings == 1 else "s")


def _print_diary(entries: list[FoodLogEntry], when: Any) -> None:
    """Render the diary block (per-meal grouping) for ``--output text``."""
    if not entries:
        typer.echo(f"  (no entries for {when.isoformat()})")
        return
    by_meal: dict[int, list[FoodLogEntry]] = {0: [], 1: [], 2: [], 3: []}
    for e in entries:
        by_meal.setdefault(e.meal_ordinal, []).append(e)
    typer.echo(f"\n📅 Diary for {when.isoformat()}:")
    for m_ord in sorted(by_meal):
        items = by_meal[m_ord]
        if not items:
            continue
        typer.echo(f"\n  {MEAL_NAMES.get(m_ord, f'meal{m_ord}').capitalize()}:")
        for i, e in enumerate(items):
            brand = f" ({e.food_brand})" if e.food_brand else ""
            cal = e.calories
            cal_str = f"  [{cal:.0f} cal]" if cal is not None else ""
            typer.echo(f"    {i + 1}. {e.food_name}{brand}  × {_portion_text(e)}{cal_str}")


def _panel_text(goals: DailyGoals) -> str:
    """The day's calorie line, as the app adds it up: budget - food + exercise = left."""

    def kcal(value: float | None) -> str:
        return "unknown" if value is None else f"{value:.0f}"

    return (
        f"  Budget {kcal(goals.calorie_budget)}  Food {kcal(goals.calories_consumed)}"
        f"  Exercise {kcal(goals.exercise_calories)}  Left {kcal(goals.calories_remaining)}"
    )


def _print_day(entries: list[DayEntry], goals: DailyGoals, when: Any) -> None:
    """Render an account-database day for ``--output text``: entries by section, then the panel."""
    typer.echo(f"\n📅 Diary for {when.isoformat()}:")
    if not entries:
        typer.echo("  (no entries)")
    section = None
    for e in entries:
        if e.meal_label != section:
            section = e.meal_label
            typer.echo(f"\n  {section}:")
        brand = f" ({e.food_brand})" if e.food_brand else ""
        amount = f"{e.amount:g} {e.unit or ''}".strip() if e.amount is not None else "?"
        cal = f"  [{e.calories:.0f} cal]" if e.calories is not None and e.calories >= 0 else ""
        typer.echo(f"    - {e.food_name or '(food not named)'}{brand}  × {amount}{cal}")
    typer.echo("\n" + _panel_text(goals))


def _resolve_pick(picked: int | None, prompt: str, n: int) -> int:
    """Resolve a 1-based pick value (CLI arg or interactive prompt) to a 0-based idx."""
    if picked is None:
        choice = typer.prompt(prompt, default="", show_default=False)
        if not choice or choice.lower() in ("q", "quit"):
            raise typer.Exit(code=0)
        try:
            picked = int(choice)
        except ValueError as exc:
            typer.secho("Invalid number.", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
    idx = picked - 1
    if not 0 <= idx < n:
        typer.secho(f"--pick must be 1..{n}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    return idx
