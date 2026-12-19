---
name: fast-platform
description: Manage the base fast_platform rule through a PR; timed windows are retired.
---

# Fast platform

Timed windows are retired. Set `fast_platform: true` (or `false`) in the base
`.hstack.yaml` through a reviewed PR. `python3 scripts/fast_platform.py --status`
reports the base rule. `--on`, `--off`, `--resume`, `--time` and `--stop` refuse
without changing anything. There is no variable, owner, drain or restoration.

Under the default base `merge.gate: review_and_no_conflict` (hstack#6696) a
green exact-head Agent Review plus no conflict merges, and a red lane is fixed
after the merge. Under `merge.gate: checks`, Agent Review, exact-head quality,
managed drift and all never-waived checks remain required. Deploy proof uses per-shard TTL evidence and exact-SHA quality.
See `docs/fast-platform-rule.md`.
