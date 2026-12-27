| Row | Grades |
|---|---|
| `ci_pool_idle_beside_queue` | Runner-hours idle over 24 hours while a job of the same kind waited. WARN past `pool_idle_beside_queue_warn_hours`, also when a part is unread (`at least`). PASS at or under it with every listing resolved and half the day covered by ticks, else UNMEASURED. UNKNOWN when a tick cannot be read. NA as `ci_pool_idle_cause`. Detail: `idle_beside_queue.py`. |
