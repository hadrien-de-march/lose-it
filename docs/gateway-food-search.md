# Food search through the app gateway

Lose It ended web tracking on 2026-12-17. The GWT RPCs `searchFoods`,
`getFood` and `getUnsavedFoodLogEntry` went with it. The Android app searches
foods through its own gateway, and so does this SDK now
(`lose_it.core.food_search`, `LoseIt.search_foods`, `LoseIt.describe_app_food`,
`loseit search`, `loseit describe-food`).

## Endpoint

```
GET https://gateway.loseit.com/foods/search?q=<text>[&locale=<xx-YY>]
```

Read-only. The SDK sends it on the same session as the sync gateway
(`HttpClient.get_gateway`):

| Header | Value |
|---|---|
| `authorization` | `Bearer <liauth JWT>` |
| `user-agent` | `GATEWAY_USER_AGENT` (`LoseIt!/18.4.600 (Android 15; lose-it-sdk)`) |
| `x-loseit-version` | `18.4.600` |
| `x-loseit-device`, `x-loseit-device-type` | a stable per-account device id, `Android` |

A browser user agent gets a Cloudflare 403. An expired token is a 401/403
(`LoseItAuthError`).

## Limits

- At most **200 foods** per search. `limit`, `max` and `count` parameters are
  ignored; there is no paging.
- `locale` is honoured (results differ); the default is the account locale.
- A query that matches nothing returns HTTP 200 with an empty body.
- **No single-food lookup.** `/foods/<id>`, `/foods/<id>/details`,
  `/food/<id>`, `/foods?id=`, `/foods?uniqueId=` and similar shapes answer
  404 (or 400 for `/foods/search?id=`), in both byte orders. A food is
  described by searching for it (best by its name) and picking its id out of
  the results; `describe_food` does exactly that and raises `LookupError` when
  the search does not bring it back.

## Field map

The body is protobuf (proto2 wire format), decoded with the helpers of
`lose_it.core.gateway`. Field numbers as observed on 2026-12-17:

| Message | Field | Meaning |
|---|---|---|
| response | 1 (repeated) | `Food` |
| `Food` | 1 | `Identifier` |
| | 2 | `Nutrients` |
| | 3 | last updated, epoch ms |
| | 8 (repeated) | `Serving` |
| | 4, 5, 6, 7, 9 | scalars not used (seen: 1, 0, -1, -1, 0) |
| `Identifier` | 2 | name |
| | 3 | USDA number, -1 when none |
| | 4 | product type (0 generic, 1 brand, 2 restaurant, as observed) |
| | 5 | brand (empty for generic foods) |
| | 6, 7 | category and image name (equal in every food seen) |
| | 8 | **uniqueId**, 16 bytes |
| | 9 | locale |
| `Nutrients` | 1 | base units the values below are for (double) |
| | 2 to 10 | calories, fat g, saturated fat g, cholesterol mg, sodium mg, carbohydrate g, fiber g, sugar g, protein g (doubles) |
| | 13 (repeated) | `{name=1, value=2}`: the same nutrients under the app's names, the rest (`trans_fat`, `potassium`, `vitamin_c`, `caffeine`...), and `weight` / `volume` (grams / millilitres per base unit) |
| `Serving` | 1 | description ("1 Each", "182 Grams") |
| | 2 | base units this serving is (double) |
| | 3 | quantity in the measure (double) |
| | 4 | measure `{id=1, name=2, plural=3}` |
| | 5 | 1 for the default serving |

Measure ids are the gateway's own enum. They agree with the web
`FoodMeasurement` only for **Gram = 8** and **Milliliter = 11** (Serving is 31,
Slice 30, Package 650 here), so the SDK keys on those two only.

A food can be logged in grams when it has a `Gram` serving, in millilitres when
it has a `Milliliter` serving: `grams_per_base_unit` = quantity / base units of
that serving. In the 200 results for "apple", 123 foods have a gram serving,
53 a millilitre one, and 51 neither (piece or serving only).

## Identifiers

- `unique_id` (field 8) is byte for byte the account database's
  `ActiveFoods.UniqueId` and `FoodLogEntries.FoodUniqueId`.
- `food_id`, the hex id the web search printed and `log --food-id` takes, is
  the same 16 bytes **reversed**, as for diary entries
  (`gateway.gateway_entity_id`). Ids stored from the web era stay valid:
  reverse them to find the food in the database.
- `describe-food` and `describe_food` accept either form.

## What changed for JSON consumers

`loseit -o json search` rows keep `name`, `brand`, `category`, `food_id` (and
`pk_bytes` with `-v`). `describe-food` loses the web-only fields
`primary_serving` (its `ordinal` was the web enum), `cross_class_conversion` and
`raw_nutrients_by_ord`; `default_serving`, `grams_per_base_unit`,
`ml_per_base_unit`, `servings` and the per-100 g / per-100 mL nutrients replace
them. Nutrient labels for the nine core nutrients are the web ones
(`calories`, `total_fat_g`, `saturated_fat_g`, `cholesterol_mg`, `sodium_mg`,
`carb_g`, `fiber_g`, `sugar_g`, `protein_g`); others keep the app's names
(units as the app stores them, not suffixed).

`LoseIt.search`, `get_food`, `get_food_template` and `describe_food` (the web
RPCs) are left in place for now; they fail since web tracking ended.
