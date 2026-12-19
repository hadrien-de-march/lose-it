# `_daemon_gh_user_map.json` — org → gh-account map for daemon isolation

`setup-daemon-gh-config.sh` (hstack#870) reads this file to decide which
GitHub account each repo's own-PR daemon must pin inside its isolated
`GH_CONFIG_DIR`. A top-of-file comment is not valid JSON, so the schema
lives here in this sibling file.

## Schema

A flat JSON object. Each **key** is the GitHub **org segment** (the part
before the `/`) of a repo's `repo.github` field in its `.hstack.yaml`.
Each **value** is the `gh` account login that repo's daemon must pin.

```json
{
  "hadrien-de-march": "hadrien-de-march",
  "Datasight-Platform": "product-engineer-datasight"
}
```

- `hadrien-de-march/hstack`, `hadrien-de-march/lose-it` → org
  segment `hadrien-de-march` → account `hadrien-de-march`.
- `Datasight-Platform/lose-it` → org segment `Datasight-Platform` →
  account `product-engineer-datasight`.

The key is the **org**, not the full slug, so one entry covers every
repo under that org.

## Adding a consumer

When a repo's org is not in the map, the helper refuses to start
(exit 6) and names the missing org. Add an entry mapping that org to the
`gh` account login, then open an hstack PR — the map is canonical and
synced to consumers, so one edit propagates everywhere.

If the same `gh` account needs to serve repos under **several** orgs,
add one key per org pointing at the same account value (the schema is
org→user, intentionally flat; no globbing).

## Operator precondition

The mapped account must already be logged in
(`gh auth login`, then `gh auth switch --user <account>`) in the operator's default
`~/.config/gh` **before** first daemon start — the helper seeds each
daemon's isolated config from there. Absent that, the helper exits 7
with a `gh auth login`, then `gh auth switch --user <account>` hint.
