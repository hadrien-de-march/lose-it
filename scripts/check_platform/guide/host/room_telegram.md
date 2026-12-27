| Row | Grades |
|---|---|
| `room_telegram` | NA when `room_listeners` declares no pair. Detail: `room_telegram.py`. |
| `room_telegram/<room>` | Whether a relay connects the room to Telegram, as the room's hub reports. PASS when a relay with a Telegram chat reported in the last 5 min. FAIL when none did, naming the missing link and the repair command. NA when the room declares `telegram: elsewhere` or `none`. UNKNOWN when the hub does not answer. Detail: `room_telegram.py`. |
