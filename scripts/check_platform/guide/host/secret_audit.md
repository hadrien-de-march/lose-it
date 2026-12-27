| Row | Grades |
|---|---|
| `secret_audit/<host>` | Where a host can hold a secret, from its stored `hstack secret audit`; names and counts only. WARN when others can read such a place, or a container or launchd job names a secret, else PASS. UNMEASURED without one of 8 days. UNKNOWN when unreadable or incomplete. `this_host` is NA with `cost_scope: repo` or `none`: the host's owner grades it. Detail: `secret_audit.py`. |
