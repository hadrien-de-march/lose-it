| Row | Grades |
|---|---|
| `fleet_claude_gate/<name>` | PASS when the repository is ready for gated Claude reviews, with or without Claude in its rotation. FAIL when Claude is in the rotation and it is not ready: remove the Claude rungs now. WARN when it is not ready and has no Claude, naming each missing part. UNMEASURED with `adopted: false`. UNKNOWN when a read fails. Detail: `fleet_claude_gate.py`. |
