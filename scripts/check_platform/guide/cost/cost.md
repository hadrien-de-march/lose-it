| Row | Grades |
|---|---|
| `cost_snapshot_cadence` | PASS while the newest snapshot is at most 7 days (+1 day grace) old, FAIL after; UNMEASURED with no snapshot. The value says whether the weekly timer has ever published (`weekly-issue-state.json`) or the snapshot is a manual run. The 1 day of grace is this board's allowance, not a ruling. Detail: `cost.py`. |
| `cost_snapshot_fail`, `_unknown`, `_warn`, `_unmeasured` | Each mirrors the count of that status in the newest snapshot and takes that status when the count is not zero. The first three findings are named (recommendations first) with every monthly amount their detail states. Detail: `cost.py`. |
| `cost_monthly_spend` | NA (informational): the sum of the snapshot's EUR cost lines and of its `ai` lines. Hosted-CI scenario lines are excluded. Detail: `cost.py`. |
