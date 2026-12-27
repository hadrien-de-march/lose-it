| Row | Grades |
|---|---|
| `room_delivery` | NA when `room_listeners` declares no pair. Detail: `room_delivery.py`. |
| `room_delivery/<room>` | Whether the relay logged each message, sent or not. FAIL when one over 5 min old, above the log's first cursor, has no line. WARN when a send of the last hour took over 3 attempts, or the log is empty. NA without a relay report. UNKNOWN when the hub is silent, the report over 5 min old, or the log unreadable or without cursor. Else PASS. Detail: `room_delivery.py`. |
