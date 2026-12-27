| Row | Grades |
|---|---|
| `ci_fixed_runner_idle` | FAIL names a permanent runner idle for over 15 min beside a queued job it can take. It hangs only if no `JobState: Online` follows the last `Worker finished` in the log it holds open; else `max-parallel` holds the job, or short jobs ran between two readings. UNMEASURED: no reading in 30 min. NA: no pool ledger or metrics file. Else PASS. Detail: `fixed_runner_idle.py`. |
