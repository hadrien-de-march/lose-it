| Row | Grades |
|---|---|
| `host_disk_runway` | Hours until free space reaches its floor, from the last 6 h. FAIL under the floor or `disk_runway_fail_hours`, WARN under `disk_runway_warn_hours`, PASS otherwise or when not falling in the last hour. UNMEASURED under 3 samples or when the newest is over 2 h old. UNKNOWN on a bad line. NA without `disk_runway_ledger`. Detail: `disk_runway.py`, `disk_runway_growers.py`. |
