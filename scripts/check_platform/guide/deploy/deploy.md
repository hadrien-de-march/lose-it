| Row | Grades |
|---|---|
| `deploy_phase0_duration` | Duration of the newest SATISFIED evidence check in the sealed `<deploy_evidence.state_dir>/attestations.jsonl`; one that used a kept shard verdict (`shards.reused`) counts with its own, short duration. PASS at `deploy_evidence.phase0_budget_seconds` or less, FAIL above or on a broken seal. UNMEASURED until a check was SATISFIED on this host. Detail: `deploy.py`. |
| `deploy_fast_platform_window` | Stable row ID: PASS when the base rule is ON, NA when OFF. Reports the rule, never reads Actions window variables. Detail: `deploy.py`. |
| `deploy_green_quality_sha` | The newest first-parent commit whose exact-SHA quality is green by the evidence gate's own rule (`ensure_exact_quality_decide`), and its lag behind the tip. WARN when none of the newest `quality_commit_limit` commits has one: the next evidence check then dispatches the quality-only run itself and waits for it inside the budget. Detail: `deploy.py`. |
| `deploy_fleet_agree` | NA unless `fleet_command` is configured and `--live` is passed. Then the command runs: exit 0 is PASS, anything else FAIL. Detail: `deploy.py`. |
