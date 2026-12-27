| Row | Grades |
|---|---|
| `ci_pool_idle_cause` | Idle pool runner-hours by cause (waiting for a config, no job, other) and fatal scaler ticks, over 1 hour and 24 hours. WARN on a fatal tick in the last hour, else PASS: idle time is reported, not graded. UNMEASURED when the newest tick is over 30 min old. NA without `pool_served_ledger` or the scaler's metrics file. Detail: `pool_idle_cause.py`. |
