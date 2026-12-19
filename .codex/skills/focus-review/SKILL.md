---
name: focus-review
description: "Timed focus-review windows are retired; manage the base-owned fast_platform rule through a PR."
---

# Focus Review — Base Configuration Rule

Timed focus-review and deploy-focus-quality windows are retired. The only signal
is the base branch’s `.hstack.yaml` boolean `fast_platform` (default `true`; an omitted key is on).
Stale window and mutex variables are ignored.

To turn fast platform on, change the base configuration through a reviewed PR:

```yaml
fast_platform: true
```

To turn it off, submit a PR setting `fast_platform: false`. The enabling PR
uses the existing base rule; it cannot authorize itself. Subsequent runs and
merges use the new base rule. There is no duration, variable, drain, restoration,
renewal, foreground owner or launchd owner.

For read-only status:

```bash
python3 scripts/focus_review.py status
python3 scripts/fast_platform.py --status
```

Old start/stop/renew/resume commands exit non-zero and explain this migration.
Do not call them to change the rule. Use Codex’s execution tool for the read-only status command. Preserve the repository’s Codex-specific instructions.

Under the rule, PR test lanes are not owed. Under the default base `merge.gate:
review_and_no_conflict` (hstack#6696) a green exact-head Agent Review plus no
conflict merges, and a red lane is fixed after the merge. Under `merge.gate:
checks`, Agent Review, successful exact-head `quality`, managed drift and every
configured never-waived check remain mandatory.
Continue using `pr-merge-preflight.sh` and `guarded-gh-pr-merge.sh`; the
focus-aware wrapper delegates to that same guarded rule path. Deploy evidence
uses the per-shard TTL policy while retaining exact-SHA quality and partition
proof. See `docs/fast-platform-rule.md`.

Never manufacture PR events, bypass review or change repository variables to
simulate the rule. Existing consumers continue running their pinned scripts
until they sync.
