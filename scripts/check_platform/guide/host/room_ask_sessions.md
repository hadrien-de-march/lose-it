| Row | Grades |
|---|---|
| `room_ask/sessions` | Whether each room member still points at its live session. FAIL when its `session_id` has been idle for 2 h while another session of the same project is live, or when its `typing` process is dead (local hub only). PASS otherwise. An id with no Claude transcript here is not graded. UNKNOWN when a hub does not answer. Detail: `room_ask_sessions.py`. |
