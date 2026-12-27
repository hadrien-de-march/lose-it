| Row | Grades |
|---|---|
| `disk_salvage_needs_owner` | Worktrees the hourly disk job could not clear and left to a person, from its record. WARN names each with its age, else PASS. UNMEASURED without a record of the last 24 h: the job sweeps only while the disk is short. UNKNOWN on a bad record. NA on CI, or unless `host_disk.salvage_remove` and `self_heal` are on. Detail: `salvage_owner.py`. |
