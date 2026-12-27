| Row | Grades |
|---|---|
| `ci_pool_mirror_tag` | Whether the pool image carries the newest hstack release tag. PASS when it does. FAIL when it lags, its tag is unknown, or staging or building the newest tag failed. WARN while that build runs, for at most 50 min. UNMEASURED when the scaler's stamp is missing or over 30 min old. NA unless `linux_runners.pool_mirror.enabled` is on. Detail: `pool_mirror.py`. |
