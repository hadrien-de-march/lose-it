| Row | Grades |
|---|---|
| `ci_review_listeners` | Whether a runner with every label of `review_listener_labels` is online. With `review_failover.on_demand`, only runners its `fallback_runners` name count. PASS when one is seen online. FAIL when the full list has none. UNKNOWN when the read fails (it needs repository administration) or an incomplete list has none. NA without the labels. Detail: `review_listeners.py`. |
