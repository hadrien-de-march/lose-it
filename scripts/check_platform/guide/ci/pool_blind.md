| Row | Grades |
|---|---|
| `ci_pool_blind` | Whether the pool scaler's GitHub login is out of quota, so that it starts no box. FAIL when that lasts longer than `linux_runners.quota_blind_fail_minutes`. WARN when shorter, or over within the last hour. Else PASS. UNMEASURED when its file is over 30 min old. NA without the file, or without `pool_served_ledger` or `pool_member_ledger`. Detail: `pool_blind.py`. |
