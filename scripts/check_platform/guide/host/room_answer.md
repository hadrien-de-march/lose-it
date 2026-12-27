| Row | Grades |
|---|---|
| `room_answer_latency` | NA when `room_listeners` declares no pair. Detail: `room_answer.py`. |
| `room_answer_latency/<room>/<member>` | Whether the member answered or passed on each question of the last 24 h within the room's `answer_deadline`. A question is an operator message or a route that names the member. FAIL when that came late or is overdue, PASS otherwise. NA without a question or with the deadline `off`. UNKNOWN when the hub does not answer. Detail: `room_answer.py`. |
