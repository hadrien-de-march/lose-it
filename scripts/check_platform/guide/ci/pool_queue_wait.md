| Row | Grades |
|---|---|
| `ci_pool_queue_wait` | Per member repository, the p90 over 7 days of each run's wait for its first pool box, from the scaler's ledger. PASS up to `pool_queue_wait_warn_seconds`, WARN past it. UNMEASURED when the ledger is missing or over 30 min old. NA when the pool served nothing, or without `pool_served_ledger` or `pool_member_ledger`. Detail: `pool_queue_wait.py`. |
