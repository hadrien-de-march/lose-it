| Row | Grades |
|---|---|
| `room_inbound` | NA when `room_listeners` declares no pair. Detail: `room_inbound.py`. |
| `room_inbound/<room>` | Whether the relay on this host still reads from Telegram; not whether the room got the message. FAIL when the last success is over `HSTACK_ROOM_INBOUND_STALE_MINUTES` (5) old. WARN after more than 10 failures in a row in the last hour, or without a health file. NA without a relay here. UNKNOWN when a file is unreadable. PASS otherwise. Detail: `room_inbound.py`. |
