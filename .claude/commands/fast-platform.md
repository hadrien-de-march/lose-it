---
description: "Use the fast_platform config rule for persistent operation; optionally open bounded focus windows when the rule is off."
argument-hint: "[--time <duration> | <duration>] [--status | --resume | --stop]"
---

# Fast platform

Timed windows are retired. Set `fast_platform: true` or `fast_platform: false`
in the base `.hstack.yaml` through a reviewed PR. No owner, renewal, variable,
drain or restoration exists. Read status with
`python3 scripts/fast_platform.py --status`. All former mutation flags refuse
and explain the migration. Review, quality and drift checks remain mandatory;
deploy proof uses the per-shard TTL rule. See `docs/fast-platform-rule.md`.
