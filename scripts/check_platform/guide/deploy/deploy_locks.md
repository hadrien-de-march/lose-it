| Row | Grades |
|---|---|
| `deploy_locks_stranded` | Whether a deploy that died left its lock on the target, or its run folder here. WARN when the holder is a process of this machine that is gone. UNKNOWN when the lock's holder cannot be judged from here. UNMEASURED without `--live`, which reads the target. PASS otherwise. NA without the deploy group or `deploy.target`. Detail: `deploy_locks.py`. |
