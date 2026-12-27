| Row | Grades |
|---|---|
| `issue_flow_registry` | NA when `.hstack.yaml` has no `issue_flow` block: nothing is read. UNKNOWN when the block cannot be read or is malformed, naming the key. No such row otherwise. Detail: `issue_flow_rows.py`. |
| `issues_source_<id>` | One per declared source, dashes as underscores: its open issues, its cap, the age of the oldest and its owner. FAIL over its cap, or when a dedup key is open twice, naming the issues. A sealed theme tracker is no duplicate of its successor. PASS otherwise. Detail: `issue_flow_rows.py`. |
| `issues_unregistered` | FAIL naming each open issue no declared source claims (at most 15). PASS on none. Detail: `issue_flow_rows.py`. |
| `issues_remaining_scope` | FAIL naming each task or finding open over `remaining_scope_days` whose comments state neither its remaining scope nor its resolution evidence. PASS on none. Detail: `issue_flow_rows.py`. |
