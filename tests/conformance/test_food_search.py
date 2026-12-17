"""Food search through the app's gateway: decoding, the GET, describe-by-id and the CLI.

Every response here is invented (see ``_food_search_wire``); none was captured.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from lose_it.cli import app
from lose_it.core import food_search
from lose_it.core._http import GATEWAY_USER_AGENT, HttpClient, LoseItAuthError
from lose_it.core.food_search import (
    MEASURE_GRAM,
    MEASURE_MILLILITER,
    decode_search_response,
    parse_food_id,
)
from lose_it.core.gateway import GatewayError, _bytes_field, _int_field

from . import _food_search_wire as wire

SEARCH_RE = re.compile(r"https://gateway\.loseit\.com/foods/search\?.*")


@pytest.fixture
def http(test_config) -> HttpClient:
    return HttpClient(test_config, token="fake-jwt-token")


# ── decoding ────────────────────────────────────────────────────────────────


def test_decodes_identity_nutrients_and_servings():
    apple, juice, tart = decode_search_response(wire.RESPONSE)
    assert apple.unique_id == wire.APPLE_ID
    assert apple.food_id == bytes(reversed(wire.APPLE_ID)).hex()
    assert (apple.name, apple.brand, apple.category, apple.locale) == (
        "Invented Apple",
        "",
        "Fruit",
        "en-US",
    )
    assert apple.usda_num is None
    assert (juice.brand, juice.product_type) == ("Acme", 1)
    assert apple.nutrients["calories"] == 100.0
    assert apple.nutrients["protein_g"] == 0.6
    assert apple.nutrients["potassium"] == 210.0
    assert "energy" not in apple.nutrients and "weight" not in apple.nutrients
    assert [s.description for s in apple.servings] == ["1 Each", "200 Grams"]
    assert apple.default_serving is not None and apple.default_serving.measure == "Each"
    assert tart.base_units == 2.0


def test_gram_and_millilitre_weights():
    apple, juice, tart = decode_search_response(wire.RESPONSE)
    assert apple.grams_per_base_unit == 200.0 and apple.ml_per_base_unit is None
    assert juice.grams_per_base_unit is None and juice.ml_per_base_unit == 250.0
    assert tart.grams_per_base_unit == 50.0


def test_nutrients_scale_by_base_units():
    _, juice, tart = decode_search_response(wire.RESPONSE)
    # 300 kcal for 2 base units of 50 g: 100 g is exactly those 2 base units.
    per_100g = tart.nutrients_per_100(MEASURE_GRAM)
    assert per_100g is not None and per_100g["calories"] == pytest.approx(300.0)
    # 1 piece is 1.5 base units.
    assert tart.nutrients_for(1.5)["calories"] == pytest.approx(225.0)
    per_100ml = juice.nutrients_per_100(MEASURE_MILLILITER)
    assert per_100ml is not None and per_100ml["calories"] == pytest.approx(48.0)
    assert juice.nutrients_per_100(MEASURE_GRAM) is None


def test_to_dict_keeps_the_old_search_row_and_adds_servings():
    apple, juice, tart = decode_search_response(wire.RESPONSE)
    row = tart.to_dict()
    assert list(row)[:4] == ["name", "brand", "category", "food_id"]
    assert row["unique_id"] == wire.TART_ID.hex()
    assert row["loggable_in_grams"] is True and row["loggable_in_ml"] is False
    assert row["default_serving"]["grams"] == pytest.approx(75.0)
    assert row["nutrients_per_serving"]["calories"] == pytest.approx(225.0)
    assert juice.to_dict()["loggable_in_grams"] is False
    verbose = apple.to_dict(verbose=True)
    assert bytes(b & 0xFF for b in verbose["pk_bytes"]).hex() == apple.food_id
    json.dumps(verbose)


def test_empty_response_is_no_food():
    assert decode_search_response(b"") == []


def test_unknown_top_level_field_is_refused():
    with pytest.raises(GatewayError, match="unexpected top-level fields"):
        decode_search_response(wire.APPLE + _int_field(2, 7))


def test_truncated_double_is_refused():
    bad = _bytes_field(1, _bytes_field(2, b"\x09\x00\x00"))
    with pytest.raises(GatewayError):
        decode_search_response(bad)


def test_short_unique_id_is_refused():
    ident = _bytes_field(1, _bytes_field(8, b"\x01\x02"))
    with pytest.raises(GatewayError, match="uniqueId is 2 bytes"):
        decode_search_response(_bytes_field(1, ident))


def test_parse_food_id():
    assert parse_food_id(wire.APPLE_ID.hex().upper()) == wire.APPLE_ID
    for bad in ("zz", "abcd", ""):
        with pytest.raises(ValueError, match="32 hex chars"):
            parse_food_id(bad)


# ── the GET ─────────────────────────────────────────────────────────────────


def test_search_is_an_app_shaped_get(http, httpx_mock):
    httpx_mock.add_response(url=SEARCH_RE, method="GET", content=wire.RESPONSE)
    foods = food_search.search_foods(http, "invented apple", locale="fr-FR")
    assert [f.name for f in foods] == ["Invented Apple", "Invented Juice", "Invented Tart"]
    request = httpx_mock.get_requests()[0]
    assert request.method == "GET"
    assert dict(request.url.params) == {"q": "invented apple", "locale": "fr-FR"}
    assert request.headers["authorization"] == "Bearer fake-jwt-token"
    assert request.headers["user-agent"] == GATEWAY_USER_AGENT


def test_search_auth_failure(http, httpx_mock):
    httpx_mock.add_response(url=SEARCH_RE, status_code=401)
    with pytest.raises(LoseItAuthError):
        food_search.search_foods(http, "apple")


def test_empty_query_is_refused(http):
    with pytest.raises(ValueError, match="empty"):
        food_search.search_foods(http, "  ")


def test_describe_finds_by_web_or_database_id(http, httpx_mock):
    httpx_mock.add_response(url=SEARCH_RE, content=wire.RESPONSE, is_reusable=True)
    web_id = bytes(reversed(wire.TART_ID)).hex()
    assert food_search.describe_food(http, web_id, query="tart").name == "Invented Tart"
    assert food_search.describe_food(http, wire.TART_ID.hex(), query="tart").name == "Invented Tart"
    with pytest.raises(LookupError, match="not among the results"):
        food_search.describe_food(http, "00" * 16, query="tart")


# ── CLI ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOSEIT_USER_ID", "12345678")
    monkeypatch.setenv("LOSEIT_USER_NAME", "test.user")
    monkeypatch.setenv("LOSEIT_HOURS_FROM_GMT", "-6")
    monkeypatch.setenv("LOSEIT_POLICY_HASH", "8F87EC8969F17AE77B6283D3A83F6D4C")
    monkeypatch.setenv("LOSEIT_STRONG_NAME", "351AE5DC0CA36AD3BA9C7CBA7B0E07B8")
    monkeypatch.setenv("LOSEIT_TOKEN", "fake-jwt-token")
    monkeypatch.setenv("HOME", str(tmp_path))


def test_cli_describe_food_json(env, httpx_mock):
    httpx_mock.add_response(url=SEARCH_RE, content=wire.RESPONSE)
    web_id = bytes(reversed(wire.APPLE_ID)).hex()
    args = ["-o", "json", "describe-food", web_id, "nothex", "00" * 16, "--query", "apple"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)["foods"]
    assert rows[0]["food_id"] == web_id and rows[0]["grams_per_base_unit"] == 200.0
    assert rows[1]["error"] == "invalid_food_id"
    assert rows[2]["error"] == "not_found"
    assert len(httpx_mock.get_requests()) == 1


def test_cli_describe_food_text(env, httpx_mock):
    httpx_mock.add_response(url=SEARCH_RE, content=wire.RESPONSE)
    result = CliRunner().invoke(app, ["describe-food", wire.JUICE_ID.hex(), "-q", "juice"])
    assert result.exit_code == 0, result.output
    assert "Invented Juice" in result.output and "ml=250" in result.output


def test_cli_describe_food_needs_a_query(env):
    result = CliRunner().invoke(app, ["describe-food", wire.JUICE_ID.hex()])
    assert result.exit_code != 0
