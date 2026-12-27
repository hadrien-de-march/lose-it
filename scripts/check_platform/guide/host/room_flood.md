| Row | Grades |
|---|---|
| `room_flood` | NA when `room_listeners` declares no pair. Detail: `room_flood.py`. |
| `room_flood/<room>` | Whether the room setting `flood_limit` folded one sender's posts into a digest in the last 24 h. WARN when it did, naming each sender and the number of posts. PASS otherwise. NA when this host runs no relay for the room. UNKNOWN when the relay's state file is unreadable. Detail: `room_flood.py`. |
