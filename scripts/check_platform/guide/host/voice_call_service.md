| Row | Grades |
|---|---|
| `voice_call_service` | FAIL when not loaded, without a process, on another pid than its heartbeat names, without a heartbeat of the last 5 min, `refused`, `stopped`, on drifted versions or another commit than its pin. WARN when reconnecting over 10 min, unpinned, or after a failed deploy. UNKNOWN if a check cannot run. NA if not set up or not macOS. Else PASS. Detail: `voice_call_service.py`. |
