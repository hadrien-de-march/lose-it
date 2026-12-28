| Row | Grades |
|---|---|
| `ci_running_machines_tag` | Whether the pool machines built from an older image have the release tag of the pool image in use. PASS when all do, or the image came into use at most 60 min ago. WARN past that, naming each late machine and why. UNMEASURED without a record. NA without a mirror in the pool image, or a day after a machine was left alone. Detail: `fleet_mirror.py`. |
