| Row | Grades |
|---|---|
| `merge_flow_deferred_unmerged` | Each open pull request whose review has MEDIUM findings only, all postponed for its head: its wait and what holds it, as above. WARN when one waits over `green_to_merge_minutes` with nothing holding it. UNMEASURED when that was not read. PASS otherwise. NA with none. UNKNOWN on an unreadable listing. `merge_flow_deferred.py`. |
