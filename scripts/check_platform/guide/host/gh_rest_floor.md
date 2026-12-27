| Row | Grades |
|---|---|
| `gh_rest_floor` | Calls the `gh` quota floor refused in 24 h, and who spent that login's quota. Only sent calls count as spent; one stopped mid-run counts as both. PASS without one, WARN with one, FAIL on a `critical` one or past `HSTACK_GH_FLOOR_FAIL_REFUSALS` (10). GitHub's own count is shown, ungraded. NA: no calls. UNMEASURED: no ledger. UNKNOWN: a bad line. Detail: `gh_rest_floor.py`. |
