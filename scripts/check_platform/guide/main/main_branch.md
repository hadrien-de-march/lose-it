| Row | Grades |
|---|---|
| `main_quality_on_tip` | The newest commit with a green `quality_job` run among the last `quality_commit_limit`. PASS on the tip. NA while the tip's run in flight, or a runless tip, is at most 20 min old and none ended red. WARN behind the tip, FAIL when none. If a WARN lasts, inspect the tip's quality run. The default `quality_job` is `Main CI quality`. Detail: `main_branch.py`, `quality.py`. |
| `main_pytest_proof_window` | PASS when the last pytest verdict of `freshness_workflow` is GREEN, at most `proof_ttl_hours` old, else FAIL; no verdict: UNKNOWN. Key `null`: the newest decided `branch_verdict_context` status is graded so; a finished walk without one is FAIL, one stopped at `proof_commit_ceiling` is UNKNOWN. Detail: `main_branch.py`, `proof_walk.py`, `watchdog_runs.py`. |
| `main_watchdog_cadence` | Age of the newest `freshness_workflow` run that reached a verdict. PASS up to `freshness_max_age_hours`, WARN past it. NA when `freshness_workflow` is `null`. Detail: `main_branch.py`. |
| `main_verdict_issue` | PASS with no open `freshness_issue_label` issue, FAIL with one open. Detail: `main_branch.py`. |
