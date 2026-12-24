"""Guards for `.gitleaks.toml`: the one exemption it holds stays exactly as narrow as it was written.

`hstack sync` writes `.hstack-rendered-hashes.json`, a map of rendered file to SHA-256. gitleaks' default
`generic-api-key` rule flagged four of those hashes after the 0.15.98 sync (their keys name files such as
`gh_app_token.py`), so main went red on a file that holds no secret. The config exempts a finding only when it
is in that file AND its value is a lowercase 64-hex hash; these tests keep it from widening.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / ".gitleaks.toml"
HASHES = ROOT / ".hstack-rendered-hashes.json"
FIXTURES_ONLY = ["tests/conformance/fixtures/.*\\.txt"]


def _config() -> dict[str, Any]:
    return tomllib.loads(CONFIG.read_text(encoding="utf-8"))


def _rule(rule_id: str) -> dict[str, Any]:
    matches = [rule for rule in _config()["rules"] if rule["id"] == rule_id]
    assert len(matches) == 1, f"{CONFIG}: expected one rule {rule_id!r}, found {len(matches)}"
    return matches[0]


def _exemption() -> dict[str, Any]:
    allowlists = _rule("generic-api-key")["allowlists"]
    assert len(allowlists) == 1, (
        f"{CONFIG}: generic-api-key must hold exactly one allowlist, found {len(allowlists)}"
    )
    exemption = allowlists[0]
    for field in ("paths", "regexes"):
        count = len(exemption[field])
        assert count == 1, (
            f"{CONFIG}: the exemption must hold exactly one {field} entry, found {count}"
        )
    return exemption


def test_every_rendered_hash_is_covered_by_the_exemption() -> None:
    """The failure after the 0.15.98 sync: each value of the hashes file must be one the exemption skips."""
    hashes = json.loads(HASHES.read_text(encoding="utf-8"))
    value = re.compile(_exemption()["regexes"][0])
    path = re.compile(_exemption()["paths"][0])
    assert path.search(HASHES.name), f"the exemption path does not match {HASHES.name}"
    uncovered = sorted(name for name, digest in hashes.items() if not value.search(digest))
    assert not uncovered, f"{HASHES.name}: values the exemption does not cover: {uncovered}"


def test_the_exemption_needs_both_the_file_and_a_sha256_value() -> None:
    exemption = _exemption()
    assert exemption["condition"] == "AND"
    assert exemption.get("regexTarget", "secret") == "secret"
    assert set(exemption) <= {"description", "condition", "paths", "regexes", "regexTarget"}


def test_the_exemption_path_names_only_the_hashes_file() -> None:
    path = re.compile(_exemption()["paths"][0])
    assert path.search(".hstack-rendered-hashes.json")
    for other in (
        "src/.hstack-rendered-hashes.json",
        "src/lose_it/config.json",
        "hstack-rendered-hashes.json",
        ".hstack-rendered-hashes.json.bak",
    ):
        assert not path.search(other), f"the exemption path also matches {other!r}"


def test_the_exemption_value_is_only_a_lowercase_sha256() -> None:
    value = re.compile(_exemption()["regexes"][0])
    assert value.search("fc55e188f84ce9e77b3a6eb800dfb282875e3ee748ac84a6e09c44d7b1a596b3")
    # A dotted, token-shaped value; never a real JWT literal here, which the default `jwt` rule would flag.
    dotted = ".".join(["a" * 20, "b" * 20, "c" * 22])
    for other in ("a" * 63, "a" * 65, "A" * 64, "g" * 64, dotted, "ghp_" + "a" * 36):
        assert not value.search(other), f"the exemption value also matches {other!r}"


def test_the_lose_it_jwt_rules_and_the_global_allowlist_are_not_widened() -> None:
    for rule_id in ("loseit-jwt", "loseit-cookie-jwt"):
        rule = _rule(rule_id)
        assert "allowlists" not in rule and "allowlist" not in rule, (
            f"{rule_id} must stay without an allowlist"
        )
    allowlist = _config()["allowlist"]
    assert allowlist["paths"] == FIXTURES_ONLY
    assert set(allowlist) == {"description", "paths"}
