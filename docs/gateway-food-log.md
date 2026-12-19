# Food log entries through the app's sync gateway

Lose It ended web tracking on 2026-12-17: the GWT web service now answers every
call with `IncompatibleRemoteServiceException` ("The loseit.com web app has moved
to my.loseit.com"), so `LoseIt.log_food` and `LoseIt.delete_entry` no longer
work. The Android app's sync channel (`POST gateway.loseit.com/user/loseItTransactionBundle`,
see `lose_it/core/gateway.py`) still does, and it is how this SDK now writes
and deletes diary food entries.

Modules:

| Module | What it does |
|---|---|
| `lose_it.core.food_log` | The `FoodLogEntry` message (transaction field 7): encode, decode, the serving label |
| `lose_it.core.food_log_db` | An existing entry, or a food sized in g/ml, read from the account database |
| `lose_it.core.food_log_write` | `add_food_entry`, `add_food_entries`, `delete_food_entry`, each with a read-back |

## Field map

Decoded on 2026-12-17 by matching every field-7 message of a 4-day change feed
(148 entries) against the same entries in the account database
(`FoodLogEntries`, joined to `ActiveFoods` and `CustomFoods`). Each leaf below
equals the named column on every one of the 148 entries. The APK class names
were not in the SDK notes; the names here are the database columns.

`LoseItGatewayTransaction`:

| Field | Carries |
|---|---|
| 1 | transactionId (int32) |
| 3 | ActiveExercises usage row (see [gateway-exercise-log.md](gateway-exercise-log.md)) |
| 7 | **FoodLogEntry** (repeated) |
| 8 | **ExerciseLogEntry** (repeated), mapped in [gateway-exercise-log.md](gateway-exercise-log.md). Not a companion of field 7 |
| 13 | ActiveExerciseCategories row |
| 16 | version = 2 |
| 18 | CustomGoal values |
| 23 | EntityValue (snack sections and other per-entity rows) |
| 29 | ActiveFood usage (`ActiveFoods`: uniqueId 1, measure 2, quantity 3, ...) |

`FoodLogEntry`:

| Path | Wire | Column / meaning |
|---|---|---|
| 2 | message | context |
| 2.1 | int32 | the sending device's local row id; `-1` from non-app writers. The account database does not keep it (it reads `-1`) |
| 2.2 | int32 | `Date` (Lose It day number) |
| 2.3 | int32 | `MealType` (0 breakfast, 1 lunch, 2 dinner, 3 snacks) |
| 2.4 | int32 | `EntryOrder` |
| 2.5 | bytes(16) | `UniqueId`, same byte order as the database (the web entry key reversed) |
| 2.6 | int32 | `Deleted` (a delete re-sends the whole entry with 1) |
| 2.7, 2.9 | int32 | always 0 |
| 2.8 | int64 | `LastUpdated` (epoch ms) |
| 2.12 | int64 | `Created` (epoch ms); absent when the database has none |
| 3 | message | foodIdentifier |
| 3.1, 3.3 | int32 | `FoodId`, `UsdaNum`: always -1 |
| 3.2 | string | food `Name` |
| 3.4 | int32 | `ProductType` (0) |
| 3.5 | string | `ProductName` (brand, may be empty) |
| 3.6, 3.7 | string | `Image`, the same text twice |
| 3.8 | bytes(16) | `FoodUniqueId` |
| 4 | message | foodServing |
| 4.1 | message | servingSize |
| 4.1.1 | string | the label the app shows: `"45  Grams"` (whole amounts: two spaces), `"12 1/2 Grams"`, `"1/3 Gram"` (fractions rounded to 1/8, 1/4, 1/3, 1/2, 2/3, 3/4) |
| 4.1.2 | double | `BaseUnits` |
| 4.1.3 | double | `Quantity` |
| 4.1.4 | message | measure: 1 `MeasureId`, 2 `MeasureName`, 3 `MeasureNamePlural` (Gram is 8, Milliliter 11) |
| 4.1.5 | int32 | always 0 |
| 4.2 | message | nutrients, the entry's TOTALS |
| 4.2.1 | double | `BaseUnits` again |
| 4.2.2 to 4.2.10 | double | `Calories`, `Fat`, `SaturatedFat`, `Cholesterol`, `Sodium`, `Carbohydrates`, `Fiber`, `Sugars`, `Protein`; `-1` = unknown |
| 4.2.13 | map<string, double> | every KNOWN nutrient by name (`energy`, `fat`, `saturated_fat`, `monounsaturated_fat`, ..., `carbohydrate`, `sugar`, `protein`, vitamins and minerals); unknown ones are absent. The server sometimes adds `weight`, which has no column |

`BaseUnits` is the amount in the food's base serving: 150 g of a food described
per 100 g is 1.5. The nutrient totals are the food's per-base-unit values times
`BaseUnits`, as `FoodLogEntries` stores them.

## Proof that the layout is right

Without sending anything (read-only database GET and change-feed read), on 2026-12-17:

- all 148 feed messages decode and re-encode to the **same bytes**;
- rebuilt from the account database rows alone (`entry_from_account_db`, with
  the device row id of 2.1 taken from the feed), **129 of 148 are byte-identical**;
  the other 19 differ only by the server's extra `weight` map key, and are
  identical once it is added;
- `food_serving_from_account_db`, asked for the amount of 300 recent gram or
  millilitre entries, gives their `BaseUnits` exactly for 298 and their calories
  within 1% for all 300.

The unit tests (`tests/conformance/test_food_log*.py`) pin the same layout with
invented bytes: a message spelled out field by field must decode, re-encode and
be rebuilt from an invented database to the very same bytes.

## Writing

```python
from datetime import date

from lose_it.core.food_log_db import food_serving_from_account_db
from lose_it.core.food_log_write import add_food_entry, delete_food_entry

db = http.fetch_user_database()            # ~14 MB: give the client a 180 s timeout
food, serving = food_serving_from_account_db(db, food_id_hex, 150.0, "g")
written = add_food_entry(
    http, food=food, day=date(2026, 12, 17), meal=2, amount=serving.quantity, unit="g",
    base_units=serving.base_units, nutrients=serving.nutrients, entry_order=5,
)
written.entry_id                           # account-database UniqueId hex
delete_food_entry(http, written.entry_id)
```

- **Grams or millilitres only.** `unit` is `"g"` or `"ml"`; anything else is refused before sending.
- **A new entry** gets a fresh uuid4 `UniqueId`, `context.id = -1`, `Created = LastUpdated = now`.
- **Snack sections:** `section=1` (morning) or `2` (afternoon) with `meal=3` adds the
  `FoodLogTypeExtra` row to the same transaction.
- **Several items:** `add_food_entries(http, [new_food_entry(...), ...])` sends them in one transaction.
- **Deleting** re-sends the entry whole with `deleted = 1`, taken from the last day of the
  change feed, else from the account database.

### The checks every call makes

1. The response must echo the transaction id (the server's acknowledgement).
2. A fresh change-feed read (up to 3 reads, 2 s apart, all read-only) must carry
   the entry with the same day, meal, food, measure, quantity and calories, and
   the right deleted flag.
3. A snack-section row sent with the entry must be in the change feed with its value.

A failed check, or a transport error once the request has left, raises `FoodLogWriteError` naming the entry ids. **Nothing is ever
resent automatically**: an unacknowledged write may still have landed, so read the
day before deciding to write again.

## Risks

- The app also sends an `ActiveFoods` usage row (field 29) when it logs a food;
  this SDK does not. The entry carries the food's name and id, so the diary shows
  it; the food's "recently used" state may not move.
- The label (4.1.1) is rebuilt by rule; a label that differs from the app's is
  cosmetic (the numbers decide totals), but it is what the app shows.
- `context.id` is `-1` for SDK writes, as for every non-app writer in the feed.
- The layout was proven against the feed, not against a live write from this SDK;
  the first live write should be read back from the account database as well.
- Entry ids written through the old web API are web keys: the gateway id is the
  same 16 bytes reversed (`gateway_entity_id`).
