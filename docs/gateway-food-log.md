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
| `lose_it.core.food_log_servings` | `add_food_servings_entry`, `send_food_servings_entry`: plain servings, for foods with no weight (see [Plain servings](#plain-servings)) |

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
| 2 | ActiveFood (`ActiveFoods`), see [A food new to the account](#a-food-new-to-the-account) |
| 3 | ActiveExercises usage row (see [gateway-exercise-log.md](gateway-exercise-log.md)) |
| 7 | **FoodLogEntry** (repeated) |
| 8 | **ExerciseLogEntry** (repeated), mapped in [gateway-exercise-log.md](gateway-exercise-log.md). Not a companion of field 7 |
| 13 | ActiveExerciseCategories row |
| 16 | version = 2 |
| 18 | CustomGoal values |
| 23 | EntityValue (snack sections and other per-entity rows) |
| 29 | ActiveFoodServing (`ActiveFoodServings`), see [A food new to the account](#a-food-new-to-the-account) |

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

### What the server keeps (build of 2026-12-24)

Read from the change feed and the account database after the first writes on that build:

- **`lastUpdated` to the whole second.** An entry, an `ActiveFoods` row and an
  `ActiveFoodServings` row sent with `lastUpdated = ...828276` come back as `...828000`;
  `created` keeps its milliseconds. The new-food check compares `lastUpdated` at the second
  (`food_rows.stored_second`).
- **Quantity and base units to 6 significant digits.** 179.349032 ml is stored as 179.349 and
  base units 0.7580648 as 0.758065 (older rows read 21.3636 and 0.0527518 the same way); the
  calories keep full precision. `new_food_entry` sends both at that precision
  (`food_log_write.stored_precision`) and the read-back compares them at it.

A failed check, or a transport error once the request has left, raises `FoodLogWriteError` naming the entry ids. **Nothing is ever
resent automatically**: an unacknowledged write may still have landed, so read the
day before deciding to write again.

## Plain servings

`food_log_write` is grams or millilitres only, on purpose. A food with no weight,
such as a custom "1 calorie" food (1 kcal per serving) logged N times to move a
day's budget by N calories, goes through `lose_it.core.food_log_servings`, a
separate entry point, so a gram caller can never fall into servings by accident.

### Layout

The same `FoodLogEntry` message, with the plain-serving measure:

| Path | Value for a plain-serving entry |
|---|---|
| 4.1.1 | label by the same rule: `"1  Serving"`, `"85  Servings"` |
| 4.1.2 | `BaseUnits` = servings x the food's base units per serving (1 for the "1 calorie" food) |
| 4.1.3 | `Quantity` = the number of servings |
| 4.1.4 | measure `31`, `"Serving"`, `"Servings"` |
| 4.2 | the food's last-serving nutrients per base unit, times `BaseUnits`; for the "1 calorie" food only the energy is known: `Calories` = servings, the other fixed fields `-1`, and the map holds `energy` alone |

The food is sized from the account database the way the app sizes it: base
units per serving from its `ActiveFoods` last serving when that was in plain
servings, else from its live `ActiveFoodServings` row for measure 31.

### Proof

Without sending anything (read-only database GET and change-feed read), on
2026-12-19, over a 200-day change feed:

- every "1 calorie" entry in the feed (83) uses measure 31 with
  `BaseUnits = Quantity`, calories equal to the servings, the energy as the only
  known nutrient, and the label rule above; all 83 decode and re-encode to the
  **same bytes**;
- rebuilt from the account database alone (`entry_from_account_db`), **83 of 83 are byte-identical**;
- built as a new entry by `food_servings_from_account_db` + `new_food_servings_entry`
  (with the feed entry's context), **56 of 83 are byte-identical**; the other 27
  differ only in the calories, by at most 1.2e-12 kcal (the app's own float
  rounding), and are identical once that last bit is taken from the feed;
- `food_servings_from_account_db` gives the `BaseUnits` and calories of all 313
  "1 calorie" entries of the account database from their servings alone;
- informative, other plain-serving foods: 672 feed entries all round-trip to the
  same bytes, and 612 are rebuilt byte-identical from the database sizing (the
  rest differ by float-level nutrient digits, or by a food renamed since).

The unit tests (`tests/conformance/test_food_log_servings.py`) pin the layout
with an invented message spelled out field by field.

### Writing

```python
from lose_it.core.food_log_servings import add_food_servings_entry

written = add_food_servings_entry(
    http, food_id=food_id_hex, servings=85, day=date(2026, 12, 17), meal=3,
    entry_order=9, section=3, db_bytes=db,
)
```

- **Refused before sending:** a food not in the account's `ActiveFoods` (the
  gateway acknowledges, then drops, an entry for a food the account never used);
  a food sized in grams or millilitres (use `food_log_write`); a food with no
  plain-serving measure; servings that are not a finite number above 0.
- **A caller that records the id first** builds the entry with
  `food_servings_from_account_db` and `new_food_servings_entry`, stores
  `entry.context.unique_id.hex()` (or sets its own id with `dataclasses.replace`),
  then sends it with `send_food_servings_entry(http, entry, section=...)`.
- **The checks** are the gram writer's own: one transaction, sent once; the
  acknowledgement, a change-feed read-back of the entry (day, meal, food,
  measure, quantity, calories) and of the snack-section row are required;
  `FoodLogWriteError` otherwise; nothing is ever resent.
- **Deleting** a plain-serving entry is `delete_food_entry`, as for any entry.

## A food new to the account

The gateway acknowledges, then drops, an entry whose food the account has never
logged, and the app does not show an entry whose food has no `ActiveFoods` row
it received. When the app logs a search result for the first time, the same
transaction carries the food rows too:

| Field | Message | Leaves |
|---|---|---|
| 2 | `ActiveFood` (`ActiveFoods`) | id 1 (-1), foodIdentifier 2 (the entry's), lastServing 3 (the entry's foodServing with servingSize field 5 = 1), Visible 4 (1), LastUsed 5 (whole hours since 2001-01-01, local time), TotalUsages 6, VisibleInMyFoods 7 (1), 8 (0), LastUpdated 9 (the entry's) |
| 29 | `ActiveFoodServing` (`ActiveFoodServings`) | FoodUniqueId 1, MeasureId 2, Quantity 3 (double), BaseMultiplier 4 (double), Created 5 (the entry's), LastUpdated 6, Deleted 7 |

There is one field-29 row for the measure logged (the entry's quantity and base
units), plus one for the food's default serving when its measure differs, per
one base unit. Read without sending anything from a 120-day change feed and the
account database on 2026-12-20: 75 of 75 first logs by the app carry exactly
these rows, and their lastServing re-encodes byte for byte from the entry.

```python
from lose_it.core.food_log_write import add_food_entries, new_search_food_entry
from lose_it.core.food_search import search_foods

food = search_foods(http, "invented query")[0]
entry = new_search_food_entry(food=food, day=date(2026, 12, 20), meal=2, amount=60, unit="g", entry_order=5)
written = add_food_entries(http, [entry], new_foods=[food])
```

- `new_foods` takes the search results of foods the account has never logged
  (not in its `ActiveFoods`). Their rows go in the entry's transaction, sent
  once; the read-back checks the entry, then that the change feed carries each
  food's `ActiveFoods` row (at least as recent as sent) and every serving row,
  and raises `FoodLogWriteError` otherwise. Nothing is resent.
- A food already in `ActiveFoods` is never passed: its entry goes alone, as before.
- A new food that no entry logs, or one given twice, is refused before sending.
- `new_search_food_entry` sizes the entry from the search result's own gram or
  millilitre serving and maps its nutrients to entry names (unknown values and
  `weight` left out).

## Risks

- For a food already in the account, the app also re-sends its `ActiveFoods` row
  (field 2) with the usage moved; this SDK sends the entry alone, so the food's
  "recently used" state may not move.
- The new-food rows were proven against the feed, not by a live write from this
  SDK; the first live write should be read back in the app as well.
- The label (4.1.1) is rebuilt by rule; a label that differs from the app's is
  cosmetic (the numbers decide totals), but it is what the app shows.
- `context.id` is `-1` for SDK writes, as for every non-app writer in the feed.
- The layout was proven against the feed, not against a live write from this SDK;
  the first live write should be read back from the account database as well.
- The plain-serving writer was proven against the feed and the database, not by a
  live write; its first live write should be read back from the account database as well.
- Entry ids written through the old web API are web keys: the gateway id is the
  same 16 bytes reversed (`gateway_entity_id`).
