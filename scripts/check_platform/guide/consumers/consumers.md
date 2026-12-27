| Row | Grades |
|---|---|
| `consumer_up_to_date/<name>` | The `hstack_version` pin against the newest release tag. PASS when equal. WARN when behind, or on retired hstack files still there or a stale `kept_retired` entry. No `checkout`: only the pin is graded. With `adopted: false`: UNMEASURED, or WARN once it has a pin. UNKNOWN when a read fails, or the pin is missing or newer than every tag. Detail: `consumers.py`. |
