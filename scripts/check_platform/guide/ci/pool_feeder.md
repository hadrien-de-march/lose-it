| Row | Grades |
|---|---|
| `ci_pool_feeder` | Whether the loop that hands ready pool boxes a job between scaler ticks runs. PASS when it ran in the last 15 min, FAIL when not, or never in the scaler's first 15. UNKNOWN before the first run, or on a missing, unreadable or future file. NA when `scaler_service.run_seconds` is 0, or without `pool_served_ledger` or `pool_member_ledger`. Detail: `pool_feeder.py`. |
