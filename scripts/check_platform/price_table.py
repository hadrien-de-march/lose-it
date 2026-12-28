"""``cost_pool_price_table`` (section ``cost``): does the CI scaler count at least what the provider bills for a box?

The scaler's hourly spend ceiling holds only on the prices it counts (``linux_runners.price_table_eur_per_hour``): a
server type counted too low lets the real spend pass the ceiling unseen.

THIS ROW NEVER MEASURES. The provider's price of each rented box stands in the newest platform-cost snapshot
(``cloud/throwaway/<scaler>/servers/<type>@<location>``), so a price the provider raises shows with the next one.

* PASS: every declared type that the snapshot priced is counted at no less than its dearest location;
* FAIL: one is counted lower; the value gives both prices of each;
* NA: the snapshot priced no box of a declared type;
* UNMEASURED: no snapshot. UNKNOWN: a price line that is no gross price in EUR for a billed hour.

Only a repository that declares the table has the row.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from decimal import Decimal

from check_platform.rows import MeasureError, Row, Status

ROW = "cost_pool_price_table"
TARGET = "each server type counted at no less than the provider's dearest gross hourly price"
ACTION = ("set at least the billed price in `linux_runners.price_table_eur_per_hour` of .hstack.yaml, then give the "
          "running scaler the new table (docs/hcloud-ci-scaler.md): until then its spend ceiling lets through more than "
          "it says")
LINE = re.compile(r"cloud/throwaway/[^/]+/servers/(?P<type>[^/@]+)@.+")
PRICED = ("EUR", "billed hour", "gross")


def billed(lines: Iterable[Mapping[str, object]]) -> dict[str, Decimal]:
    """Server type -> the dearest hourly price among the locations a scaler, any scaler of the fleet, rented it in."""
    found: dict[str, Decimal] = {}
    for line in lines:
        match = LINE.fullmatch(str(line.get("id", "")))
        if match is None:
            continue
        price = line.get("unit_price")
        stated = (line.get("currency"), line.get("unit"), line.get("basis")) == PRICED
        if not stated or isinstance(price, bool) or not isinstance(price, (int, float)) or not 0 < price < math.inf:
            seen = ", ".join(f"{key} {line.get(key)!r}" for key in ("currency", "unit", "basis", "unit_price"))
            raise MeasureError("read the snapshot's prices",
                               f"cost line {line['id']!r}: want a gross price in EUR for a billed hour, got {seen}")
        found[match["type"]] = max(found.get(match["type"], Decimal(0)), Decimal(str(price)))
    return found


def row(section: str, counted: Mapping[str, Decimal], lines: Iterable[Mapping[str, object]], when: str) -> Row:
    real = billed(lines)
    said = "; ".join(f"{kind} counted {price:f}, " + (f"billed up to {real[kind]:f}" if kind in real else "none billed")
                     for kind, price in sorted(counted.items()))
    low = [kind for kind, price in counted.items() if price < real.get(kind, price)]
    status = Status.FAIL if low else Status.PASS if real.keys() & counted.keys() else Status.NA
    return Row(ROW, section, status, f"EUR an hour, snapshot of {when}: {said}", TARGET, (), ACTION if low else "")
