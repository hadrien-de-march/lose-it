# Exercise log entries through the app's sync gateway

Lose It ended web tracking on 2026-12-17, so the web RPC writer no longer
works. Diary exercise entries are written and deleted the way the Android app
does it: an `ExerciseLogEntry` message in field 8 of a
`LoseItGatewayTransaction`, sent to `POST gateway.loseit.com/user/loseItTransactionBundle`
(see `lose_it/core/gateway.py`). The food entries' twin is
[gateway-food-log.md](gateway-food-log.md); both writers share the same send and
read-back rules (`lose_it/core/_gateway_write.py`).

Modules:

| Module | What it does |
|---|---|
| `lose_it.core.exercise_log` | The `ExerciseLogEntry` message (transaction field 8): encode, decode |
| `lose_it.core.exercise_log_db` | The account's known exercises, the latest weight/EER/activity level, an existing entry, read from the account database |
| `lose_it.core.exercise_log_write` | `add_exercise_entry`, `delete_exercise_entry`, each with a read-back |

## Field map

Decoded on 2026-12-18 by matching every field-8 message of a 200-day change
feed (576 entries) against the same entries in the account database
(`ExerciseLogEntries`, joined to `ActiveExercises` and
`ActiveExerciseCategories`). Each leaf below equals the named column on every
one of the 576 entries, with the one exception noted under the proof.

`ExerciseLogEntry`:

| Path | Wire | Column / meaning |
|---|---|---|
| 1 | int32 | the sending device's local row id; `-1` from non-app writers (389 of 576). The database does not keep it (`Id` reads `-1`) |
| 2 | int32 | `Date` (Lose It day number) |
| 3 | message | the exercise, an `ActiveExercises` row |
| 3.1 | int32 | device row id of the exercise, `-1` from non-app writers |
| 3.2 | string | `Name` |
| 3.3 | string | `Type` (the variant: an effort or a speed); **absent** when the column is NULL |
| 3.5 | string | `Image` |
| 3.7 | double | `Mets` |
| 3.8 | bytes(16) | `UniqueId` (= `ExerciseLogEntries.ExerciseUniqueId`) |
| 4 | message | the exercise's category, an `ActiveExerciseCategories` row |
| 4.1 | int32 | device row id of the category, `-1` from non-app writers |
| 4.2 | string | `Name` |
| 4.3 | string | `Image` |
| 4.5 | string | `TypeCaption` (what the variant is: an intensity, a speed); **absent** when empty |
| 4.6 | int32 | `DefaultExerciseId`: always `-1` |
| 4.7 | bytes(16) | `UniqueId` (= `ActiveExercises.ExerciseCategoryUniqueId`) |
| 4.9 | int64 | `LastUpdated` of the category (epoch ms) |
| 5 | message | the body the burn was computed for |
| 5.1 | double | `CurrentWeight` (pounds) |
| 5.2 | double | `CurrentEER` (estimated energy requirement, kcal/day) |
| 5.3 | int32 | `CurrentActivityLevel` |
| 6 | int32 | `Minutes` (0 is valid: calorie-only entries have it) |
| 7 | double | `CaloriesBurned` |
| 8 | bytes(16) | `UniqueId`, same byte order as the database |
| 9 | int32 | deleted: the database reads `Deleted = 1`. A delete re-sends the whole entry with 1 |
| 10, 12 | int32 | always 0 |
| 11 | int64 | `LastUpdated` (epoch ms) |
| 13 | int32 | 1 where the database reads `Deleted = 4` (with field 9 at 0); 0 otherwise. Meaning unknown: it is kept as read (`flag_13`) and new entries send 0 |

Other transaction fields that carry exercise rows (this SDK reads none and sends none):

| Field | Carries |
|---|---|
| 3 | an `ActiveExercises` usage row (`Id` 1, `LastUsed` 3, `LastMinutes` 4, `LastCalories` 5, `Visible` 6, `UniqueId` 7, `ExerciseCategoryUniqueId` 9, `LastUpdated` 10), the exercise twin of the food usage row in field 29 |
| 13 | an `ActiveExerciseCategories` row, laid out as path 4 above |

## Proof that the layout is right

Without sending anything (read-only database GET and change-feed reads), on 2026-12-18:

- all **576 of 576** field-8 messages of a 200-day feed (and 83 of 83 of a 30-day
  feed) decode and re-encode to the **same bytes**;
- rebuilt from the account database rows alone (`exercise_entry_from_account_db`,
  with the device row ids of paths 1, 3.1 and 4.1 taken from the feed),
  **575 of 576 are byte-identical**; the other one differs only in 4.9, because
  its category row was updated after the entry was logged;
- every entry logs an exercise of `ActiveExercises` (576 of 576), custom
  exercises included (they are in `ActiveExercises` too), and every
  `ActiveExercises` row has its category in `ActiveExerciseCategories`.

The unit tests (`tests/conformance/test_exercise_log*.py`) pin the same layout
with invented bytes: a message spelled out field by field must decode,
re-encode and be rebuilt from an invented database to the very same bytes.

## Writing

```python
from datetime import date

from lose_it.core.exercise_log_db import known_exercises, latest_profile
from lose_it.core.exercise_log_write import add_exercise_entry, delete_exercise_entry

db = http.fetch_user_database()            # ~14 MB: give the client a 180 s timeout
known = {k.exercise.name: k for k in known_exercises(db)}
pick = known["Running"]                    # an exercise the account already has
written = add_exercise_entry(
    http, exercise=pick.exercise, category=pick.category, day=date(2026, 12, 17),
    minutes=30, calories=310.0, profile=latest_profile(db),
)
written.entry_id                           # ExerciseLogEntries.UniqueId hex
delete_exercise_entry(http, written.entry_id)
```

- **The caller gives the calories burnt and the minutes.** The SDK never computes a
  burn from METs; `calories` must be finite and `>= 0`, `minutes` a whole number `>= 0`.
- **Pick a known exercise.** `known_exercises(db)` lists the account's
  exercises, most recently used first, with what was last logged for each and
  whether the app shows it (`visible`); `known_exercise(db, exercise_id)` looks
  one up and names a missing one.
- **The profile** (weight in pounds, EER, activity level) is the one of the
  account's latest live exercise entry, from `latest_profile(db)`, unless the
  caller passes its own `EntryProfile`.
- **A new entry** gets a fresh uuid4 `UniqueId`, device ids `-1` (as the 389
  non-app entries of the feed), `LastUpdated = now`, fields 9, 10, 12, 13 at 0.
- **Deleting** re-sends the entry whole with field 9 at 1, taken from the last
  day of the change feed, else from the account database.

### The checks every call makes

1. The response must echo the transaction id (the server's acknowledgement).
2. A fresh change-feed read (up to 3 reads, 2 s apart, all read-only) must carry
   the entry with the same day, exercise, minutes and calories, and the right
   deleted flag.

A failed check, or a transport error once the request has left, raises
`ExerciseLogWriteError` naming the entry id. **Nothing is ever resent
automatically**: an unacknowledged write may still have landed, so read the day
before deciding to write again.

## Risks

- **An exercise the account does not have.** Every entry in the feed logs an
  `ActiveExercises` row. A food the account had never used was acknowledged by
  the server and then dropped, and one that entered `ActiveFoods` only through
  an SDK write was stored but not shown by the iPhone app; an exercise is
  expected to behave the same, which is why the write takes its exercise and
  category from the account database. This was not tested live.
- The app also sends the `ActiveExercises` usage row (field 3) when it logs an
  exercise; this SDK does not, so the exercise's "last used" values may not move.
- Field 13 is not understood; new entries send 0, like 575 of the 576 entries read.
- The layout was proven against the feed, not against a live write from this
  SDK; the first live write should be read back from the account database as well.
