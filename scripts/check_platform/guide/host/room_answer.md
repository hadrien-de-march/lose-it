| Row | Grades |
|---|---|
| `room_answer_latency` | NA when `room_listeners` declares no pair. Detail: `room_answer.py`. |
| `room_answer_latency/<room>/<member>` | Whether the member answered each question of the last 24 h within the room's `answer_deadline`. A question is an operator message naming the member, or one the hub routed to it. FAIL when an answer came late or is overdue, PASS otherwise. NA without a question or with the deadline `off`. UNKNOWN when the hub does not answer. Detail: `room_answer.py`. |
