# Changelog

## Unreleased

### Added (0.17.0)

- Log a food in plain SERVINGS through the app's sync gateway, for foods with no weight (a custom "1 calorie" food, 1 kcal per serving): `lose_it.core.food_log_servings.add_food_servings_entry(http, food_id=..., servings=..., day=..., meal=..., entry_order=..., section=None, db_bytes=None)`, or `new_food_servings_entry` + `send_food_servings_entry` for a caller that records the entry id first. A separate entry point: `food_log_write` stays grams or millilitres only. The food must be in the account's `ActiveFoods` with a plain-serving measure (sized by `food_servings_from_account_db`); a gram or millilitre food, an unknown food and a bad number of servings are refused before sending. Same send-once, acknowledgement and change-feed read-back as the gram writer, never resent. Layout proven on 83 of 83 feed entries; see `docs/gateway-food-log.md`, "Plain servings".
- `food_log.MEASURE_SERVING` (`31`, `Serving`, `Servings`).

### Added (0.16.0)

- Write and delete diary exercise entries through the app's sync gateway (transaction field 8, `ExerciseLogEntry`), with the calories burnt and the minutes given by the caller: `lose_it.core.exercise_log_write.add_exercise_entry` / `delete_exercise_entry`. Same rules as the food writes: the server's acknowledgement and a change-feed read-back are required, `ExerciseLogWriteError` names the entry otherwise, and nothing is ever resent. `lose_it.core.exercise_log` decodes and encodes the message (proven on 576 of 576 feed entries); `lose_it.core.exercise_log_db` lists the account's known exercises (`known_exercises`, `known_exercise`), the latest weight/EER/activity level (`latest_profile`) and rebuilds an existing entry. Field map and proof: `docs/gateway-exercise-log.md`.
- `gateway.encode_transaction(exercise_log_entries=...)` carries exercise entries in field 8.

### Changed (0.16.0)

- The food writer's send-once and read-back steps moved to `lose_it.core._gateway_write`, shared with the exercise writer; `food_log_write` behaves as before.

### Changed

- `loseit search` and `loseit describe-food` go through the Android app endpoint `GET gateway.loseit.com/foods/search` since Lose It ended web tracking (2026-12-17). One search returns up to 200 foods with nutrients and servings (gram and millilitre weights). `describe-food` now needs `--query` (the gateway has no lookup by id) and drops the web-only `primary_serving`, `cross_class_conversion` and `raw_nutrients_by_ord` fields. See docs/gateway-food-search.md.

### Added

- `LoseIt.search_foods(query, locale=None)` and `LoseIt.describe_app_food(food_id, query=...)` returning `AppFood` / `AppServing`; `HttpClient.get_gateway`.
- Write and delete diary food entries through the app's sync gateway (transaction field 7, `FoodLogEntry`), in grams or millilitres only, now that web tracking has ended: `lose_it.core.food_log_write.add_food_entry` / `add_food_entries` / `delete_food_entry`. Each call requires the server's acknowledgement and a change-feed read-back of the entry, raises `FoodLogWriteError` naming the entry otherwise, and never resends. `lose_it.core.food_log` decodes and encodes the message; `lose_it.core.food_log_db` rebuilds an entry, or sizes a food in g/ml, from the account database. Field map and proof: `docs/gateway-food-log.md`.
- `gateway.next_transaction_id` is strictly increasing within a process, so two writes in the same second never share an id.

### Fixed

- `loseit delete` / `LoseIt.delete_entry` returned HTTP 500 for entries whose diary response carries no `DoXxxx` food identifier code — the empty string serialized as an empty token in the `deleteFoodLogEntry` envelope. Blank codes now fall back to `"AAAAAA"` (base64 zero-long), same placeholder trick as the DayDate fallback key. ([#78](https://github.com/phitoduck/lose-it/pull/78))
- Diary parser dropped entries past the first Timestamp-bearing one — `java.sql.Timestamp` consumes 2 tokens, not 1. `loseit diary --date 2025-07-15` → 0 entries despite 14 KB of wire data. Year-mining: 17 → 1,211 entries. ([#33](https://github.com/phitoduck/lose-it/pull/33))
- `loseit delete` always returned HTTP 500 — `entry_day_key` was scraped as `'Honey'`/`'Tomato'` instead of the base64 epoch-long from `Date.raw`. ([#33](https://github.com/phitoduck/lose-it/pull/33))
- Historical-date diary fetches returned HTTP 500 — `loseit diary --date 2025-06-15` sent `day_key=""` when not in init RPC's recent-day window. Fallback placeholder unblocks all dates. ([#33](https://github.com/phitoduck/lose-it/pull/33))

### Added

- `--serving-unit` accepts `tsp`, `can`, `container` (ord 1/21/45). ([#33](https://github.com/phitoduck/lose-it/pull/33))
