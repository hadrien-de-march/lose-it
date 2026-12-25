"""Food and diary: ``search``, ``log``, ``diary`` and ``describe-food``."""

from __future__ import annotations

from typing import Annotated, Any

import typer

from ._cli_app import app
from ._cli_output import (
    OutputFormat,
    _emit_error,
    _emit_structured,
    _output_format,
    _print_day,
    _print_search_results,
    _resolve_pick,
)
from ._cli_session import open_client as _open_loseit
from ._logging import logger
from .core._dates import parse_date_arg
from .core._portion import PortionError, validate_portion_args
from .core.account_db import DayEntry
from .core.food_search import AppFood, parse_food_id
from .enums import MealType, ServingUnit


@app.command()
def search(
    ctx: typer.Context,
    query: Annotated[str, typer.Argument(help="Free-text search query")],
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help=(
                "Include the raw 16-int ``pk_bytes`` array in JSON/TOON output. "
                "Off by default because ``food_id`` (the lowercase-hex form) is "
                "the only identifier the CLI itself accepts — ``--food-id`` and "
                "``describe-food`` both take hex. ``pk_bytes`` only matters when "
                "writing Python code against the SDK."
            ),
        ),
    ] = False,
) -> None:
    """Search the LoseIt food database."""
    fmt = _output_format(ctx)
    logger.info("cli.search: query={q!r} output={o} verbose={v}", q=query, o=fmt.value, v=verbose)
    with _open_loseit(ctx) as li:
        results = li.search_foods(query)
    if fmt is not OutputFormat.text:
        _emit_structured(
            fmt,
            {
                "query": query,
                "count": len(results),
                "results": [r.to_dict(verbose=verbose) for r in results],
            },
        )
    else:
        _print_search_results(results)


@app.command()
def log(
    ctx: typer.Context,
    query: Annotated[
        str | None,
        typer.Argument(
            help=(
                "Free-text search query. Mutually exclusive with --food-id. "
                "Required unless --food-id is given."
            ),
        ),
    ] = None,
    meal: Annotated[
        str, typer.Option("--meal", "-m", help="Meal (breakfast/lunch/dinner/snacks)")
    ] = "snacks",
    servings: Annotated[
        float,
        typer.Option(
            help=(
                "Number of canonical servings (server-side multiplier on the "
                "food's per-serving nutrients). Use --serving-amount + "
                "--serving-unit for unit-based logging (e.g. 61 g, 490 mL)."
            ),
        ),
    ] = 1.0,
    serving_amount: Annotated[
        float | None,
        typer.Option(
            "--serving-amount",
            help=(
                "Quantity in the unit specified by --serving-unit (e.g. 490 "
                "paired with --serving-unit mL, or 61 with --serving-unit g). "
                "Mutually exclusive with --servings; must be passed together "
                "with --serving-unit."
            ),
        ),
    ] = None,
    serving_unit: Annotated[
        ServingUnit | None,
        typer.Option(
            "--serving-unit",
            case_sensitive=False,
            help=(
                "Unit for --serving-amount. Required whenever --serving-amount "
                "is passed (no default — a default like 'g' would silently "
                "misinterpret '--serving-amount 2' for foods natively measured "
                "in 'each' or 'serving')."
            ),
        ),
    ] = None,
    pick: Annotated[
        int | None, typer.Option(help="Auto-pick the Nth search result (1-indexed)")
    ] = None,
    food_id: Annotated[
        str | None,
        typer.Option(
            "--food-id",
            help=(
                "Stable 32-char hex food ID (from `loseit search`'s Food ID "
                "column or JSON `food_id` field). Bypasses the search step and "
                "goes straight to the unsaved-entry RPC. Mutually exclusive "
                "with the positional query and --pick."
            ),
        ),
    ] = None,
    on_date: Annotated[
        str | None, typer.Option("--date", help="Target date YYYY-MM-DD (default: today)")
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Print what would be logged without sending the updateFoodLogEntry call.",
        ),
    ] = False,
) -> None:
    """Search for a food and log it to a meal."""
    fmt = _output_format(ctx)
    logger.info(
        "cli.log: query={q!r} food_id={fi!r} meal={m} servings={s} "
        "serving_amount={sa} serving_unit={su!r} pick={p} date={d!r} dry_run={dr}",
        q=query,
        fi=food_id,
        m=meal,
        s=servings,
        sa=serving_amount,
        su=serving_unit,
        p=pick,
        d=on_date,
        dr=dry_run,
    )

    # ── Meal validation ─────────────────────────────────────────────────
    try:
        meal_type = MealType.parse(meal)
    except ValueError as exc:
        _emit_error(fmt, "invalid_meal", str(exc))
        raise typer.Exit(code=2) from exc

    # ── Food-selection validation: --food-id vs query/--pick ───────────
    if food_id is not None and (query is not None or pick is not None):
        _emit_error(
            fmt,
            "mutually_exclusive",
            "--food-id and <query>/--pick are mutually exclusive",
        )
        raise typer.Exit(code=2)
    if food_id is None and query is None:
        _emit_error(fmt, "missing_food", "must pass either --food-id or a search query")
        raise typer.Exit(code=2)

    # ── Portion-arg validation ──────────────────────────────────────────
    # Cheap arg-only check; fails before any HTTP. The full check (which
    # needs the food's native unit) runs inside li.log_food.
    try:
        validate_portion_args(servings, serving_amount, serving_unit)
    except PortionError as exc:
        _emit_error(fmt, exc.code, str(exc), **exc.context)
        raise typer.Exit(code=2) from exc

    when = parse_date_arg(on_date)

    with _open_loseit(ctx) as li:
        # ── Resolve the food ────────────────────────────────────────────
        if food_id is not None:
            try:
                selected = li.get_food(food_id)
            except ValueError as exc:
                _emit_error(fmt, "invalid_food_id", str(exc))
                raise typer.Exit(code=2) from exc
            except Exception as exc:
                _emit_error(fmt, "food_not_found", str(exc))
                raise typer.Exit(code=1) from exc
        else:
            assert query is not None  # mutex check above guarantees this
            results = li.search(query)
            if fmt is OutputFormat.text:
                _print_search_results(results)
            if not results:
                if fmt is not OutputFormat.text:
                    _emit_structured(fmt, {"error": "no_results", "query": query})
                raise typer.Exit(code=1)
            idx = _resolve_pick(pick, "Select food #", len(results))
            selected = results[idx]

        # ── Delegate everything else to LoseIt.log_food ─────────────────
        try:
            logged = li.log_food(
                selected,
                meal=meal_type,
                servings=servings,
                serving_amount=serving_amount,
                serving_unit=serving_unit,
                when=when,
                dry_run=dry_run,
            )
        except PortionError as exc:
            _emit_error(fmt, exc.code, str(exc), **exc.context)
            raise typer.Exit(code=2) from exc

    # ── Render result ──────────────────────────────────────────────────
    if fmt is not OutputFormat.text:
        _emit_structured(fmt, logged.to_dict())
    else:
        prefix = "🟡 DRY RUN — would log" if dry_run else "✅ Logged"
        cal_str = f" ({logged.calories:.0f} cal)" if logged.calories is not None else ""
        id_str = f" (id {logged.food.food_id[:4]}…)" if logged.food.food_id else ""
        portion_str = f"{logged.portion_amount:g} {logged.portion_unit}"
        typer.secho(
            f"{prefix} {logged.food.name}{id_str} → {logged.meal_name} {portion_str}{cal_str}",
            fg=typer.colors.YELLOW if dry_run else typer.colors.GREEN,
        )


@app.command()
def diary(
    ctx: typer.Context,
    on_date: Annotated[
        str | None, typer.Option("--date", help="Target date YYYY-MM-DD (default: today)")
    ] = None,
) -> None:
    """List the diary for a given date (default: today), with its calorie budget.

    Read from the account database (one download, read-only): the web service
    the diary came from is gone since 2026-12-17.
    """
    fmt = _output_format(ctx)
    when = parse_date_arg(on_date)
    logger.info("cli.diary: date={d}", d=when.isoformat())
    with _open_loseit(ctx) as li:
        es, goals = li.diary_with_goals(when)
    if fmt is not OutputFormat.text:
        _emit_structured(
            fmt,
            {
                "date": when.isoformat(),
                "count": len(es),
                "entries": [_diary_row(e) for e in es],
                "goals": goals.to_dict(),
            },
        )
    else:
        _print_day(es, goals, when)


def _diary_row(entry: DayEntry) -> dict[str, object]:
    """An entry as ``loseit diary`` has always printed it: lower-case meal, no entry key."""
    row = {key: value for key, value in entry.to_dict().items() if key != "entry_id"}
    row["meal"] = str(row["meal"]).lower()
    return row


@app.command(name="describe-food")
def describe_food(
    ctx: typer.Context,
    food_ids: Annotated[
        list[str],
        typer.Argument(
            help=(
                "One or more 32-char hex food IDs (from `loseit search` output). "
                "Each ID's full nutrient + serving data is emitted in JSON."
            ),
        ),
    ],
    query: Annotated[
        str,
        typer.Option(
            "--query",
            "-q",
            help=(
                "A search that brings the foods back, best their name. The app's "
                "gateway has no lookup by id, so the foods are found among the "
                "results of this search (one search for all the IDs)."
            ),
        ),
    ],
) -> None:
    """Inspect one or more foods by ID, through the app's food search.

    IDs the search does not return, or that are not hex, surface as
    ``{"food_id", "error", "message"}`` rows rather than killing the batch.
    """
    fmt = _output_format(ctx)
    logger.info("cli.describe_food: n={n} query={q!r}", n=len(food_ids), q=query)
    with _open_loseit(ctx) as li:
        foods = li.search_foods(query)
    results = [_describe_row(fid, foods, query) for fid in food_ids]
    if fmt is not OutputFormat.text:
        _emit_structured(fmt, {"count": len(results), "foods": results})
        return
    for r in results:
        _print_described(r)


def _describe_row(food_id: str, foods: list[AppFood], query: str) -> dict[str, Any]:
    """The JSON row for one requested ID, matched in web form or database form."""
    try:
        wanted = parse_food_id(food_id)
    except ValueError as exc:
        return {"food_id": food_id, "error": "invalid_food_id", "message": str(exc)}
    for food in foods:
        if food.has_id(wanted):
            return food.to_dict()
    return {
        "food_id": food_id,
        "error": "not_found",
        "message": f"not among the results of searching {query!r}",
    }


def _print_described(r: dict[str, Any]) -> None:
    """Text rendering of one ``describe-food`` row."""
    if r.get("error"):
        typer.secho(
            f"❌ {r['food_id']}: {r['error']} — {r.get('message', '')}",
            fg=typer.colors.RED,
            err=True,
        )
        return
    typer.secho(f"\n📋 {r['name']}", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"   brand={r['brand']!r} category={r['category']!r}")
    typer.echo(f"   food_id={r['food_id']} unique_id={r['unique_id']}")
    for s in r["servings"]:
        mark = " (default)" if s["is_default"] else ""
        typer.echo(f"   serving {s['description']}: grams={s['grams']} ml={s['ml']}{mark}")
    typer.echo("   nutrients per default serving:")
    for label, val in r["nutrients_per_serving"].items():
        typer.echo(f"     {label:<24} {val:g}")
