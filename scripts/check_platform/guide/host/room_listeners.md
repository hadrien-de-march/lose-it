| Row | Grades |
|---|---|
| `room_listener` | NA when `room_listeners` declares no pair. Detail: `room_listeners.py`. |
| `room_listener/<room>/<member>` | Whether a room member listens and answers. FAIL: no process, no heartbeat for 2 min, failed request, one queued over 2 h, operator message past `answer_deadline`, or pair unknown to the hub. WARN: restart due (first 5 min), request queued over 10 min, typing failed, inbox unread. UNKNOWN: hub silent. PASS otherwise. Detail: `room_listeners.py`. |
