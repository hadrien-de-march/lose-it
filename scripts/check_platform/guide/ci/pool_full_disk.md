| Row | Grades |
|---|---|
| `ci_pool_full_disk` | Pool boxes that left in 1 h for a full disk. FAIL when buying a kind is stopped and one of its jobs waits, both for 10 min. WARN when a kind is stopped otherwise, or boxes left. Else PASS. UNMEASURED without a tick in 30 min that says so. UNKNOWN on a bad line. NA without `pool_served_ledger` or `pool_member_ledger`, or a metrics file. Detail: `pool_full_disk.py`. |
