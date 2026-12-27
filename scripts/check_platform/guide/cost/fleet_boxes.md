| Row | Grades |
|---|---|
| `fleet_unused_boxes` | Paid boxes without use, from what the last complete `hstack compute-pool fleet status` left in `cost_snapshot_dir` (`fleet-status.json`). WARN names each `UNUSED`, `DECLARED-IDLE` or `UNDECLARED` box with its cost. PASS without one. UNMEASURED when the file is absent or over 24 h old. NA without a provider project. UNKNOWN when malformed. Detail: `fleet_boxes.py`. |
