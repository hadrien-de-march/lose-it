| Row | Grades |
|---|---|
| `ci_pool_mac_share/<member>` | One row per pool member: the jobs of one recent run, a pull request's if there is one, that ran on a Mac. WARN when one did, never FAIL; PASS when none did. UNMEASURED when no run or job ran. UNKNOWN when a call fails or the job list is incomplete. Read once a day. NA, in one row, without `linux_runners.pool`. Detail: `pool_mac_share.py`. |
