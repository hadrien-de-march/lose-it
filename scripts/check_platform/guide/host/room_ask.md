| Row | Grades |
|---|---|
| `room_ask` | NA when `room_listeners` declares no pair. Detail: `room_ask.py`. |
| `room_ask/questions` | Whether each question an agent asked the operator in the last 24 h reached Telegram. FAIL when one was not posted, was not sent within 5 min, or is still held open past the hook's own timeout. PASS otherwise. A question older than the send log is not graded. UNKNOWN when the audit or a send log is unreadable. Detail: `room_ask.py`. |
