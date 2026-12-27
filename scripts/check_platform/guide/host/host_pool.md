| Row | Grades |
|---|---|
| `host_pool_reserve` | Whether the `host-compute` config keeps CPUs free for everything outside its pool. PASS when `reserve.cpu` is at least `host_pool_min_reserve_cpu` and `reserve_classes` is `[]`, FAIL otherwise. UNKNOWN when the file is absent or unreadable. NA without the setting. Detail: `host_pool.py`. |
