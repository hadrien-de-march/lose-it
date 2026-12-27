| Row | Grades |
|---|---|
| `shards_weekly_check_ran` | PASS when a scheduled or dispatched `shard_wall_workflow` run completed within 7 days (+1 day grace), FAIL otherwise. A `failure` conclusion means the check reported findings. Detail: `shards.py`. |
| `shards_real_walls` | Weekly verdict, from its issue (`wall_check.issue_label`) or page (`suite_shards.publish: page`): PASS on 0 OVER, UNMEASURED, SHARED BOX and refused attestations, or no open issue after a good check. Else FAIL, also for an overdue page. UNKNOWN without a state line. NA without `suite-shards`, but `shard_wall_mode: single-job` grades the newest run. Detail: `shards.py`. |
| `shards_committed_derivation` | PASS when `shard_bound_guard` reports no ratchet violation for the committed derivation, FAIL otherwise. Detail: `shards.py`. |
| `shards_ledger_debt` | PASS when the shard wall ledger records no shard and no file over the bound, and no lane whose durations were measured on another runner label than `bound.runner_label` (MODEL debt: its modeled walls say nothing about the ruled box), WARN otherwise. The value names each such lane and its label. Detail: `shards.py`. |
