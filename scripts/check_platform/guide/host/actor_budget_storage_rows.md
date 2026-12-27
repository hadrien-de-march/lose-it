| Row | Grades |
|---|---|
| `host_actor_budget_storage_target/<target>` | Free space of a storage target in `actor_budgets.storage`, from its stored reading. FAIL under the reserve or when the reading is over 24 h old. WARN past `max_age_hours` or without a reserve. UNKNOWN when the newest attempt failed. UNMEASURED without access or a reading. NA without the block. PASS otherwise. Detail: `actor_budget_storage_rows.py`. |
| `host_actor_budget_storage_writer/<target>/<repo:job>` | Whether a job's write budget fits the target's free space above its reserve. FAIL when it does not, PASS when it does. UNMEASURED without a budget or a reserve. UNKNOWN when the target has no usable reading. Before writing, a job asks `actor_budgets.py storage-check`. Detail: `actor_budget_storage_rows.py`. |
