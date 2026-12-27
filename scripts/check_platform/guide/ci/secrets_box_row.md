| Row | Grades |
|---|---|
| `ci_secrets_box` | Whether the runner for jobs that hold secrets (`ci_secrets_box` in `.hstack.yaml`) is kept apart. PASS when online with exactly its labels, its own label on no other runner. FAIL when not registered, offline, with other labels, or its label is elsewhere. UNKNOWN on a malformed block or runners that cannot be listed. NA without the block. Detail: `secrets_box_row.py`. |
