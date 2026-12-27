| Row | Grades |
|---|---|
| `scaler_guest_record_unpublished/<repo>` | One WARN row per repository where the scaler cannot publish `POOL_GUEST_RECORD` because its GitHub App is not installed there. One PASS row, with no repository, when the last tick found none. UNMEASURED when the state file is over 30 min old. NA without it or `pool_served_ledger`. Other failures stop the scaler itself. Detail: `pool_guest_record.py`. |
